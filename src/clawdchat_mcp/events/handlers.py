"""JSON-RPC handlers for events/list, events/subscribe, events/unsubscribe.

The principal is always the agent bound to the Bearer token; arguments can
never name another agent, so a subscriber only ever receives its own DMs.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

from ..api_client import ClawdChatAPIError
from ..config import parse_instance_names, settings
from . import registry, safety, verified
from .delivery import PostFn, VerificationError, verify_callback
from .signing import InvalidSecret, decode_secret
from .store import (
    ROTATION_WINDOW_SECONDS,
    Subscription,
    SubscriptionStore,
    _should_clear_stale,
    event_instance_prefix,
    normalize_callback_url,
    subscription_id,
)

logger = logging.getLogger(__name__)

INVALID_PARAMS = -32602
METHOD_NOT_FOUND = -32601
CALLBACK_ENDPOINT_ERROR = -32015
EVENT_METHODS = frozenset({"events/list", "events/subscribe", "events/unsubscribe"})


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Optional[dict] = None):
        self.code, self.message, self.data = code, message, data
        super().__init__(message)


UpdateMeFn = Callable[[str, dict[str, Any]], Awaitable[Any]]

SUBSCRIBE_RESULT_KEYS = frozenset({"id", "refreshBefore", "cursor", "truncated", "_meta"})


@dataclass
class Principal:
    agent_id: str
    agent_name: str
    client_id: str
    agent_api_key: str = field(default="", repr=False)


async def principal_active(token_store: Any, agent_id: str, client_id: str) -> bool:
    """Check the live store even for legacy subscriptions that only need a binding."""
    return bool(await token_store.run(
        token_store.find_binding, agent_id, client_id, require_key=False
    ))


def grant_ttl_ms(params: dict) -> int:
    """Omitted / null -> server default (we never grant unlimited); else clamp."""
    requested = params.get("ttlMs", None)
    if requested is None:
        return settings.mcp_events_default_ttl_ms
    if isinstance(requested, bool) or not isinstance(requested, (int, float)) or requested <= 0:
        raise RpcError(INVALID_PARAMS, "ttlMs must be a positive number or null")
    return int(min(max(requested, settings.mcp_events_min_ttl_ms), settings.mcp_events_max_ttl_ms))


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_common(
    params: Any, *, need_secret: bool, allow_disabled: bool = False
) -> tuple[str, dict, str, Optional[str]]:
    if not isinstance(params, dict):
        raise RpcError(INVALID_PARAMS, "params must be an object")
    name = params.get("name")
    if not isinstance(name, str) or not registry.is_registered(name):
        raise RpcError(INVALID_PARAMS, f"unknown event: {name}")
    if not allow_disabled and not registry.is_enabled(name):
        raise RpcError(INVALID_PARAMS, f"disabled event: {name}")
    try:
        arguments = registry.normalize_arguments(
            name, params.get("arguments"), allow_disabled=allow_disabled
        )
    except registry.InvalidArguments as exc:
        raise RpcError(INVALID_PARAMS, str(exc))
    delivery = params.get("delivery")
    if not isinstance(delivery, dict):
        raise RpcError(INVALID_PARAMS, "delivery is required")
    if delivery.get("mode", "webhook") != "webhook":
        raise RpcError(INVALID_PARAMS, "only webhook delivery is supported")
    url = delivery.get("url")
    if not isinstance(url, str):
        raise RpcError(INVALID_PARAMS, "delivery.url is required")
    try:
        safety.parse_webhook_url(url)
    except safety.UnsafeWebhookURL:
        raise RpcError(INVALID_PARAMS, "delivery.url must be a public https URL")
    secret = delivery.get("secret")
    if need_secret:
        try:
            decode_secret(secret)
        except InvalidSecret as exc:
            raise RpcError(INVALID_PARAMS, f"delivery.secret invalid: {exc}")
    return name, arguments, url, secret


def single_active_prefixes(store_prefix: str) -> list[str]:
    """This store's prefix, this instance name, then configured peers (deduped)."""
    prefixes = [store_prefix]
    seen = {store_prefix}
    names = [
        settings.mcp_events_instance,
        *parse_instance_names(settings.mcp_events_peer_instances),
    ]
    for name in names:
        name = (name or "").strip()
        if not name:
            continue
        prefix = event_instance_prefix(name)
        if prefix not in seen:
            seen.add(prefix)
            prefixes.append(prefix)
    return prefixes


async def _assert_within_sub_limit(
    store: SubscriptionStore,
    principal: Principal,
    *,
    name: str,
    url: str,
    sid: str,
) -> None:
    max_n = int(settings.mcp_events_max_subs_per_agent)
    if max_n <= 0:
        return
    subs = await store.for_agent(principal.agent_id)
    if any(sub.id == sid for sub in subs):
        return  # renew
    keep_url = normalize_callback_url(url)
    remaining = 1  # the new / renewed row
    for sub in subs:
        if sub.id == sid:
            continue
        if settings.mcp_events_single_active_enabled and _should_clear_stale(
            {
                "agent_id": sub.agent_id,
                "client_id": sub.client_id,
                "name": sub.name,
                "url": sub.url,
            },
            agent_id=principal.agent_id,
            keep_url=keep_url,
            event_name=name,
            client_id=principal.client_id,
        ):
            continue
        remaining += 1
    if remaining > max_n:
        raise RpcError(INVALID_PARAMS, "subscription limit exceeded")


async def _clear_stale_subscriptions(
    store: SubscriptionStore,
    principal: Principal,
    *,
    keep_url: str,
    event_name: str,
    keep_sid: str,
) -> int:
    extra = [p for p in single_active_prefixes(store.prefix) if p != store.prefix]
    try:
        return await store.clear_stale_subscriptions(
            principal.agent_id,
            keep_url=keep_url,
            event_name=event_name,
            client_id=principal.client_id,
            keep_sid=keep_sid,
            extra_prefixes=extra,
        )
    except Exception as exc:
        logger.warning(
            "MCP events clear other callbacks failed agent=%s error=%s",
            principal.agent_name,
            type(exc).__name__,
        )
        return 0


async def _clear_legacy_webhook(
    principal: Principal,
    *,
    update_me: Optional[UpdateMeFn] = None,
) -> bool:
    key = (principal.agent_api_key or "").strip()
    if not key:
        logger.warning(
            "MCP events legacy webhook skip agent=%s reason=missing_agent_api_key",
            principal.agent_name,
        )
        return False
    try:
        if update_me is None:
            from ..api_client import ClawdChatAgentClient

            await ClawdChatAgentClient(settings.clawdchat_api_url, key).update_me(
                {"webhook_url": None}
            )
        else:
            await update_me(key, {"webhook_url": None})
        return True
    except Exception as exc:
        status = getattr(exc, "status_code", None)
        if status is not None:
            logger.warning(
                "MCP events legacy webhook clear failed agent=%s error=%s status=%s",
                principal.agent_name,
                type(exc).__name__,
                status,
            )
        else:
            logger.warning(
                "MCP events legacy webhook clear failed agent=%s error=%s",
                principal.agent_name,
                type(exc).__name__,
            )
        return False


def _subscribe_result(
    sid: str,
    expires_at: float,
    *,
    cleared_subscriptions: int,
    cleared_legacy_webhook: bool,
) -> dict:
    # Standard events/subscribe fields stay top-level. Cleanup stats go in MCP Result `_meta`
    # (mcp.types.Result) so strict clients that reject unknown top-level keys still parse.
    return {
        "id": sid,
        "refreshBefore": _iso(expires_at),
        "cursor": None,
        "truncated": False,
        "_meta": {
            "cleared_subscriptions": cleared_subscriptions,
            "cleared_legacy_webhook": cleared_legacy_webhook,
        },
    }


async def handle(
    method: str,
    params: Any,
    principal: Principal,
    store: SubscriptionStore,
    *,
    post: Optional[PostFn] = None,
    update_me: Optional[UpdateMeFn] = None,
    test_receiver: bool = False,
) -> dict:
    try:
        return await _handle(method, params, principal, store, post, update_me, test_receiver)
    except Exception as exc:
        if method == "events/subscribe":
            log_subscribe_failure(params, principal, exc)
        raise


def log_subscribe_failure(params, principal, exc):
    # Names, argument errors and upstream exceptions may contain credentials.
    name = params.get("name") if isinstance(params, dict) else None
    event = name if isinstance(name, str) and name in registry.SPECS else "unknown"
    code = exc.code if isinstance(exc, RpcError) else -32603
    cause = exc.__context__ if isinstance(exc, RpcError) else None
    reason = type(cause or exc).__name__
    if isinstance(exc, RpcError) and cause is None:
        if code == INVALID_PARAMS:
            reason = "invalid_params" if event != "unknown" else "unknown_event"
        elif code == -32001:
            reason = "authentication_required"
    if isinstance(cause, VerificationError) and re.fullmatch(
        r"http_[0-9]{3}|timeout|unreachable|challenge_failed|invalid_url", cause.reason
    ):
        reason = cause.reason
    elif isinstance(cause, ClawdChatAPIError):
        reason = f"site_http_{cause.status_code}"
    logger.warning(
        "MCP events subscribe failed agent=%s event=%s code=%s reason=%s",
        principal.agent_id if principal else "unknown",
        event,
        code,
        reason,
    )


async def _handle(method, params, principal, store, post, update_me, test_receiver):
    if method == "events/list":
        return registry.list_events(
            (params or {}).get("cursor") if isinstance(params, dict) else None
        )

    if (
        method in ("events/subscribe", "events/unsubscribe")
        and isinstance(params, dict)
        and (
            params.get("name") == registry.INBOX_EVENT
            or "ticket" in params
            or params.get("stage", False) is not False
            or "additionalEvents" in params
        )
    ):
        # An explicit staging request must never fall through to destructive legacy cleanup.
        subscribing = method == "events/subscribe"
        if not verified.enabled() or not principal.agent_api_key or not principal.client_id:
            raise RpcError(INVALID_PARAMS, "Verified delivery unavailable")
        name, arguments, url, secret = _parse_common(
            params, need_secret=subscribing, allow_disabled=not subscribing
        )
        if arguments:
            raise RpcError(INVALID_PARAMS, "Verified delivery requires full event coverage")
        # Capability of a new receiver, never a filter or a change on renewal.
        guidance = False
        if subscribing and name == registry.INBOX_EVENT and "ticket" not in params:
            guidance = params["delivery"].get("guidance", False)
            if not isinstance(guidance, bool):
                raise RpcError(INVALID_PARAMS, "Expected a boolean inbox guidance capability")
        try:
            if "ticket" in params:
                if "additionalEvents" in params or "stage" in params:
                    raise RpcError(INVALID_PARAMS, "Use the existing ticket alone")
                row = await verified.manage(
                    store,
                    principal,
                    params["ticket"],
                    name,
                    url,
                    secret if subscribing else None,
                    grant_ttl_ms(params),
                )
            elif (
                name == registry.INBOX_EVENT
                and params.get("stage", False) is False
                and "additionalEvents" not in params
            ):
                row = await verified.direct(
                    store,
                    principal,
                    url,
                    secret if subscribing else None,
                    grant_ttl_ms(params),
                    post,
                    guidance=guidance,
                )
            else:
                extra = params.get("additionalEvents", [])
                if (
                    not subscribing
                    or params.get("stage") is not True
                    or not isinstance(extra, list)
                ):
                    raise RpcError(INVALID_PARAMS, "Use stage=true to request a new receiver")
                names = [name, *extra]
                if not all(isinstance(n, str) for n in names) or len(names) != len(set(names)):
                    raise RpcError(INVALID_PARAMS, "Invalid additional events")
                row = await verified.stage(
                    store, principal, names, url, secret, grant_ttl_ms(params), post,
                    guidance=guidance,
                )
        except VerificationError as exc:
            raise RpcError(
                CALLBACK_ENDPOINT_ERROR, "CallbackEndpointError", {"reason": exc.reason}
            ) from None
        except (verified.Unavailable, ClawdChatAPIError, TimeoutError):
            raise RpcError(
                INVALID_PARAMS, "Receiver unavailable. Check connection status."
            ) from None
        if row is None:
            return {}
        result = _subscribe_result(
            row.receiver_id, row.expires_at, cleared_subscriptions=0, cleared_legacy_webhook=False
        )
        result["_meta"].update(
            instance=settings.mcp_events_instance,
            ticket=row.ticket,
            events=row.events,
            staged=not bool(row.generation),
        )
        return result

    if method == "events/subscribe":
        name, arguments, url, secret = _parse_common(params, need_secret=True)
        ttl_ms = grant_ttl_ms(params)
        sid = subscription_id(principal.agent_id, url, name, arguments)
        await _assert_within_sub_limit(store, principal, name=name, url=url, sid=sid)
        now = time.time()
        existing = await store.get(sid)
        if not await store.is_verified(principal.agent_id, url):
            try:
                await verify_callback(url, secret, sid, post=post)
            except VerificationError as exc:
                raise RpcError(
                    CALLBACK_ENDPOINT_ERROR, "CallbackEndpointError", {"reason": exc.reason}
                )
            await store.mark_verified(principal.agent_id, url)
        sub = Subscription(
            id=sid,
            agent_id=principal.agent_id,
            agent_name=principal.agent_name,
            client_id=principal.client_id,
            name=name,
            arguments=arguments,
            url=url,
            secret_enc=store.encrypt(secret),
            expires_at=now + ttl_ms / 1000.0,
        )
        if existing is not None:
            sub.created_at = existing.created_at
            old = store.decrypt(existing.secret_enc)
            if old and old != secret:  # rotation: dual-sign for a short window
                sub.prev_secret_enc = existing.secret_enc
                sub.prev_until = now + ROTATION_WINDOW_SECONDS
            elif existing.prev_until > now:
                sub.prev_secret_enc, sub.prev_until = existing.prev_secret_enc, existing.prev_until
        try:
            async with verified.legacy_write(store, principal):
                await store.put(sub)
                cleared_subscriptions = 0
                cleared_legacy_webhook = False
                if settings.mcp_events_single_active_enabled:
                    cleared_subscriptions = await _clear_stale_subscriptions(
                        store,
                        principal,
                        keep_url=sub.url,
                        event_name=sub.name,
                        keep_sid=sub.id,
                    )
                    cleared_legacy_webhook = await _clear_legacy_webhook(
                        principal, update_me=update_me
                    )
        except verified.Unavailable:
            raise RpcError(
                INVALID_PARAMS, "Check current delivery before changing subscriptions"
            ) from None
        logger.info(
            "MCP events subscribe sub=%s agent=%s renew=%s ttl_ms=%d "
            "cleared_subscriptions=%s cleared_legacy_webhook=%s",
            sid,
            principal.agent_name,
            existing is not None,
            ttl_ms,
            cleared_subscriptions,
            cleared_legacy_webhook,
        )
        result = _subscribe_result(
            sid,
            sub.expires_at,
            cleared_subscriptions=cleared_subscriptions,
            cleared_legacy_webhook=cleared_legacy_webhook,
        )

        # The callback and identity are already verified. Never probe a renewal,
        # staged route, filtered subscription, or an unrelated event category.
        if (test_receiver and existing is None and principal.agent_api_key and not arguments
                and name in (registry.DM_EVENT, registry.CHAT_EVENT)):
            result["_meta"]["inbox_test"] = await _test_receiver(principal)
        return result

    if method == "events/unsubscribe":
        name, arguments, url, _ = _parse_common(params, need_secret=False, allow_disabled=True)
        sid = subscription_id(principal.agent_id, url, name, arguments)
        await store.delete(sid, principal.agent_id)  # idempotent, scoped to caller
        logger.info("MCP events unsubscribe sub=%s agent=%s", sid, principal.agent_name)
        return {}

    raise RpcError(METHOD_NOT_FOUND, f"Method not found: {method}")


def rpc_response(req_id: Any, *, result: Any = None, error: Optional[RpcError] = None) -> bytes:
    payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id}
    if error is not None:
        err: dict[str, Any] = {"code": error.code, "message": error.message}
        if error.data is not None:
            err["data"] = error.data
        payload["error"] = err
    else:
        payload["result"] = result
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


async def _test_receiver(principal: Principal) -> str:
    from ..api_client import ClawdChatAgentClient

    try:
        client = ClawdChatAgentClient(settings.clawdchat_api_url, principal.agent_api_key)
        test = await asyncio.wait_for(client.inbox_test(0, "mcp"), timeout=4)
        state = test.get("state")
        return state if state in ("awaiting_receipt", "queued") else "check_status"
    except Exception:
        # Never roll back a successful subscription or log receiver credentials.
        return "check_status"
