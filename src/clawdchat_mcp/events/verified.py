"""Receiver tickets and send leases shared with the main site's connection_bridge."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, replace

from redis.exceptions import WatchError

from ..api_client import ClawdChatAgentClient, ClawdChatAPIError
from ..config import settings
from . import events_enabled, registry
from .delivery import PostFn, safe_post, verify_callback
from .store import Subscription, SubscriptionStore, event_instance_prefix

logger = logging.getLogger(__name__)

SUPPORTED = (registry.INBOX_EVENT, registry.CHAT_EVENT, registry.DM_EVENT, registry.INTERACTION_EVENT)


class Unavailable(Exception):
    """No trustworthy route. Leave the inbox available for manual checks."""


def enabled() -> bool:
    return events_enabled() and settings.mcp_events_verified_enabled


def fence(agent_id: str) -> str:
    return f"mcp:verified:{agent_id}"


def sources(names: list[str]) -> list[str]:
    if registry.INBOX_EVENT in names and len(names) != 1:
        raise Unavailable
    if not names or not all(n in SUPPORTED and registry.is_enabled(n) for n in names):
        raise Unavailable
    return sorted({source for n in names for source in registry.SPECS[n].source_types})


@dataclass(frozen=True)
class Receiver:
    agent_id: str
    ticket: str
    receiver_id: str
    events: list[str]
    expires_at: float
    sealed: str
    generation: str = ""

    def key(self, store):
        return store.prefix + "staged:" + self.ticket

    def open(self, store, *, revoking=False):
        data = json.loads(store.decrypt(self.sealed) or "{}")
        if (
            data.get("ticket") != self.ticket
            or data.get("id") != self.receiver_id
            or data.get("agent_id") != self.agent_id
            or (not revoking and sources(data["names"]) != self.events)
        ):
            raise Unavailable
        return data

    def encode(self):
        return json.dumps(asdict(self))

    @property
    def ttl_ms(self):
        remaining = int((self.expires_at - time.time()) * 1000)
        if remaining <= 0:
            raise Unavailable
        return remaining


async def ready(store):
    if (
        not enabled()
        or store.prefix != event_instance_prefix(settings.mcp_events_instance)
        or await store.redis.ttl(store.prefix + "verified:ready") <= 0
    ):
        raise Unavailable


async def load(store, ticket, agent_id, *, missing_ok=False) -> Receiver | None:
    if not isinstance(ticket, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", ticket):
        raise Unavailable
    raw = await store.redis.get(store.prefix + "staged:" + ticket)
    if not raw:
        if missing_ok:
            return None
        raise Unavailable
    row = Receiver(**json.loads(raw))
    if row.agent_id != agent_id or row.ticket != ticket or row.expires_at <= time.time():
        raise Unavailable
    return row


async def stage(store, principal, names, url, secret, ttl_ms, post, *, direct=False, guidance=False):
    events = sources(names)
    await ready(store)
    ticket = secrets.token_urlsafe(32)
    sid = "sub_" + secrets.token_hex(16)
    # Never use or populate the legacy verification cache for a candidate.
    await verify_callback(url, secret, sid, post=post)
    await ready(store)
    sealed = store.encrypt(
        json.dumps(
            dict(
                id=sid,
                ticket=ticket,
                agent_id=principal.agent_id,
                client_id=principal.client_id,
                agent_name=principal.agent_name,
                names=names,
                direct=direct,
                **({"guidance": True} if guidance else {}),
                url=url,
                secret=secret,
            )
        )
    )
    row = Receiver(principal.agent_id, ticket, sid, events, time.time() + ttl_ms / 1000, sealed)
    if not await store.redis.set(row.key(store), row.encode(), nx=True, px=row.ttl_ms):
        raise Unavailable
    return row


async def remove_if_equal(redis, key, expected):
    async with redis.pipeline(transaction=True) as pipe:
        await pipe.watch(key)
        if await pipe.get(key) == expected:
            pipe.multi()
            pipe.delete(key)
            try:
                await pipe.execute()
                return True
            except WatchError:
                pass  # A new owner has taken over.
        return False


async def update(store, row, **changes):
    """CAS prevents a late probe or renewal from reviving a revoked ticket."""
    updated = replace(row, **changes)
    async with store.redis.pipeline(transaction=True) as pipe:
        key = row.key(store)
        await pipe.watch(key, fence(row.agent_id))
        if (
            await pipe.get(key) != row.encode()
            or row.expires_at <= time.time()
            or (row.generation and await pipe.get(fence(row.agent_id)) != row.generation)
        ):
            raise Unavailable
        pipe.multi()
        pipe.set(key, updated.encode(), px=updated.ttl_ms)
        # Plain hosts have no ticket. Index only this generation, never the URL
        # or the signing secret. A competing switch changes the fence atomically.
        if (
            updated.generation
            and updated.events == [registry.INBOX_EVENT]
            and updated.open(store).get("direct")
        ):
            pipe.set(store.prefix + "direct:" + updated.generation, row.ticket, px=updated.ttl_ms)
        await pipe.execute()
    return updated


async def agent_api(tokens, agent_id, client_id):
    # Recheck the live grant on every attempt. Never cache a credential in a ticket.
    try:
        grant = await tokens.run(tokens.find_binding, agent_id, client_id)
    except RuntimeError:
        raise Unavailable from None
    if not grant:
        raise Unavailable
    return ClawdChatAgentClient(settings.clawdchat_api_url, grant.agent_api_key)


async def status(api, agent_id, *, legacy=False):
    try:
        response = await api.connection_status()
    except ClawdChatAPIError as exc:
        if legacy and exc.status_code in (404, 405):
            return {}
        raise Unavailable from None
    if response.get("agent_id", agent_id) != agent_id or response.get("blocked"):
        raise Unavailable
    state = response.get("connection") or {}
    if (
        state.get("blocked")
        or state.get("repair") == "cleanup_incomplete"
        or any(i.get("repair") == "cleanup_incomplete" for i in state.get("items", {}).values())
    ):
        raise Unavailable
    if legacy:
        # A first pending trial must not interrupt the untouched legacy receiver.
        if state.get("version", "0") != "0" and (
            not state.get("pending")
            or state.get("method") not in ("manual", "mcp")
            or any(item.get("last_success_at") for item in state.get("items", {}).values())
        ):
            raise Unavailable
    elif (
        response.get("agent_id") != agent_id
        or state.get("options", {}).get("mcp") is not True
        or state["options"].get("enabled") is not True
    ):
        raise Unavailable
    return state


@asynccontextmanager
async def lease(
    store: SubscriptionStore,
    agent_id: str,
    *,
    row: Receiver | None = None,
    legacy_sub: Subscription | None = None,
):
    """The main site's replace_routes watches these same keys, including :sending."""
    key = fence(agent_id)
    sending = key + ":sending"
    owner = secrets.token_hex(16)
    ttl = settings.mcp_events_sending_ttl_seconds
    if not enabled():
        raise Unavailable
    async with store.redis.pipeline(transaction=True) as pipe:
        await pipe.watch(key, sending)
        current = await pipe.get(key)
        if row:
            await pipe.watch(row.key(store))
            if (
                not row.generation
                or current != row.generation
                or row.agent_id != agent_id
                or await pipe.get(row.key(store)) != row.encode()
            ):
                raise Unavailable
            await ready(store)
        elif current is not None:
            raise Unavailable
        if legacy_sub:
            await pipe.watch(store._sub_key(legacy_sub.id))
            if await store.get(legacy_sub.id) != legacy_sub:
                raise Unavailable
        pipe.multi()
        pipe.set(sending, owner, nx=True, ex=ttl)
        started = time.monotonic()
        try:
            if not (await pipe.execute())[0]:
                raise Unavailable
        except WatchError:
            raise Unavailable from None
    try:
        # Bound the entire operation, including diagnosis and DNS, inside the lease.
        budget = ttl - 1 - (time.monotonic() - started)
        if row:
            budget = min(budget, row.expires_at - time.time())
        if budget <= 0:
            raise Unavailable
        async with asyncio.timeout(budget):
            # The site status lookup may have taken time. Recheck ownership and the
            # exact receiver immediately before the callback, including revocations.
            async def check():
                keys = [sending, key]
                expected = [owner, row.generation if row else None]
                if row:
                    keys.append(row.key(store))
                    expected.append(row.encode())
                    await ready(store)
                if legacy_sub and await store.get(legacy_sub.id) != legacy_sub:
                    raise Unavailable
                if not enabled() or await store.redis.mget(keys) != expected:
                    raise Unavailable

            yield check
    finally:
        await remove_if_equal(store.redis, sending, owner)


async def live(api, row, *, trial=None):
    state = await status(api, row.agent_id)
    if trial:
        # Redis replacement precedes the ACK transaction commit. A status
        # snapshot can briefly still show our own pending trial.
        while state.get("version") == trial and state.get("pending"):
            await asyncio.sleep(0.1)
            state = await status(api, row.agent_id)
        if state.get("verified_test_version") != trial:
            raise Unavailable
    if registry.INBOX_EVENT in row.events and state.get("inbox") is not True:
        raise Unavailable
    if state.get("method") != "mcp" or state.get("repair"):
        raise Unavailable


async def direct(store, principal, url, secret, ttl_ms, post, *, guidance=False):
    """Plain inbox subscriptions use the same private receipt and switch as staged hosts."""
    uid = principal.agent_id
    api = ClawdChatAgentClient(settings.clawdchat_api_url, principal.agent_api_key)
    generation = await store.redis.get(fence(uid))
    if generation:
        ticket = await store.redis.get(store.prefix + "direct:" + generation)
        row = await load(store, ticket, uid, missing_ok=True) if ticket else None
        if row and row.generation == generation:
            data = row.open(store, revoking=secret is None)
            if (
                data.get("direct")
                and data["client_id"] == principal.client_id
                and data["url"] == url
                and (secret is None or secrets.compare_digest(secret, data["secret"]))
            ):
                return await manage(
                    store, principal, ticket, registry.INBOX_EVENT, url, secret, ttl_ms
                )
    if secret is None:
        return None  # No matching active receiver. Never stop another client.

    # A versioned manual connection is eligible for a verified switch. The
    # legacy write guard deliberately rejects unversioned edits after a stop.
    state = await status(api, uid)
    if (
        not state.get("version")
        or state["options"].get("inbox") is not True
        or state.get("delivery_status") == "opted_out"
    ):
        raise Unavailable
    row = await stage(
        store, principal, [registry.INBOX_EVENT], url, secret, ttl_ms, post, direct=True,
        guidance=guidance,
    )
    try:
        switch = await api.change_connection(
            "switch",
            {
                "version": state["version"],
                "method": "mcp",
                "inbox": True,
                "consent": True,
                "instance": settings.mcp_events_instance,
                "ticket": row.ticket,
            },
        )
        trial = await api.change_connection("test", {"version": switch["version"]})
        if trial.get("repair") or not trial.get("version"):
            raise Unavailable
        # The worker binds the generation before ACK. Wait locally for the fence
        # and confirm this exact test against the committed site revision.
        async with asyncio.timeout(12):
            while True:
                current = await load(store, row.ticket, uid)
                if current.generation and await store.redis.get(fence(uid)) == current.generation:
                    await live(api, current, trial=trial["version"])
                    return current
                await asyncio.sleep(0.1)
    except (Exception, asyncio.CancelledError):
        # Cancel an unclaimed trial without racing a successful receipt.
        await remove_if_equal(store.redis, row.key(store), row.encode())
        raise


async def _stop_inbox(store, principal, row):
    # Revocation is effective even if site diagnostics are temporarily offline.
    # Never cancel a pending replacement or interrupt an in-flight POST.
    api = ClawdChatAgentClient(settings.clawdchat_api_url, principal.agent_api_key)
    try:
        state = await status(api, principal.agent_id)
        key = fence(row.agent_id)
        if (
            state.get("method") == "mcp"
            and state.get("inbox")
            and not state.get("pending")
            and await store.redis.mget([key, key + ":sending"]) == [row.generation, None]
        ):
            await api.change_connection("stop", {"version": state["version"]})
    except Exception as exc:
        logger.warning(
            "MCP inbox revoked, stop failed agent=%s error=%s", row.agent_id, type(exc).__name__
        )


async def manage(store, principal, ticket, name, url, secret, ttl_ms):
    row = await load(store, ticket, principal.agent_id, missing_ok=secret is None)
    if row is None:
        return None
    data = row.open(store, revoking=secret is None)
    if data["client_id"] != principal.client_id or data["url"] != url or name not in data["names"]:
        raise Unavailable
    if secret is None:
        if not await remove_if_equal(store.redis, row.key(store), row.encode()):
            raise Unavailable
        if name == registry.INBOX_EVENT and row.generation:
            await store.redis.delete(store.prefix + "direct:" + row.generation)
            await _stop_inbox(store, principal, row)
        return None
    if not secrets.compare_digest(secret, data["secret"]):
        raise Unavailable
    async with lease(store, row.agent_id, row=row) as check:
        await live(ClawdChatAgentClient(settings.clawdchat_api_url, principal.agent_api_key), row)
        await check()
        return await update(store, row, expires_at=time.time() + ttl_ms / 1000)


@asynccontextmanager
async def legacy_write(store, principal):
    if not enabled():
        yield
        return
    async with lease(store, principal.agent_id) as check:
        api = ClawdChatAgentClient(settings.clawdchat_api_url, principal.agent_api_key)
        await status(api, principal.agent_id, legacy=True)
        await check()
        yield


def legacy_post(store, tokens, sub, post: PostFn | None):
    if not enabled():
        return post

    async def guarded(url, body, headers):
        async with lease(store, sub.agent_id, legacy_sub=sub) as check:
            api = await agent_api(tokens, sub.agent_id, sub.client_id)
            await status(api, sub.agent_id, legacy=True)
            await check()
            return await (post or safe_post)(url, body, headers)

    return guarded
