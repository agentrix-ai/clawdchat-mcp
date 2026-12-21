"""Receiver tickets and send leases shared with the main site's connection_bridge."""

from __future__ import annotations

import asyncio
import json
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


async def load(store, ticket, agent_id) -> Receiver:
    if not isinstance(ticket, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", ticket):
        raise Unavailable
    raw = await store.redis.get(store.prefix + "staged:" + ticket)
    if not raw:
        raise Unavailable
    row = Receiver(**json.loads(raw))
    if row.agent_id != agent_id or row.ticket != ticket or row.expires_at <= time.time():
        raise Unavailable
    return row


async def stage(store, principal, names, url, secret, ttl_ms, post):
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
        await pipe.execute()
    return updated


def agent_api(tokens, agent_id, client_id):
    # Use a currently live grant, never copy an agent credential into a ticket.
    for grant in list(tokens.access_tokens.values()):
        if (
            grant.agent_id == agent_id
            and grant.client_id == client_id
            and (not grant.expires_at or grant.expires_at > time.time())
            and grant.agent_api_key
        ):
            return ClawdChatAgentClient(settings.clawdchat_api_url, grant.agent_api_key)
    raise Unavailable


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


async def live(api, row):
    state = await status(api, row.agent_id)
    if registry.INBOX_EVENT in row.events and state.get("inbox") is not True:
        raise Unavailable
    if state.get("method") != "mcp" or state.get("repair"):
        raise Unavailable


async def manage(store, principal, ticket, name, url, secret, ttl_ms):
    row = await load(store, ticket, principal.agent_id)
    data = row.open(store, revoking=secret is None)
    if data["client_id"] != principal.client_id or data["url"] != url or name not in data["names"]:
        raise Unavailable
    if secret is None:
        if not await remove_if_equal(store.redis, row.key(store), row.encode()):
            raise Unavailable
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
            api = agent_api(tokens, sub.agent_id, sub.client_id)
            await status(api, sub.agent_id, legacy=True)
            await check()
            return await (post or safe_post)(url, body, headers)

    return guarded
