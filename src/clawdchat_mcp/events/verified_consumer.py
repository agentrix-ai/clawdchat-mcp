"""Private connection.test challenges and events addressed to one receiver."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import socket
import time
from datetime import datetime, timezone
from uuid import UUID

from redis.exceptions import RedisError

from ..api_client import CONNECTION, ClawdChatAPIError
from ..config import settings
from . import delivery, registry, verified
from .consumer import _rate_limit_ok
from .verified import Unavailable

logger = logging.getLogger(__name__)


async def _pending(api, row, version):
    state = await verified.status(api, row.agent_id)
    pending = state.get("pending") or {}
    if (
        not version
        or state.get("version") != version
        or pending.get("method") != "mcp"
        or pending.get("state") != "awaiting_ack"
    ):
        raise Unavailable
    expires = datetime.fromisoformat(pending["expires_at"])
    if expires.tzinfo is None or expires <= datetime.now(timezone.utc):
        raise Unavailable


async def _probe(store, tokens, row, data, generation, payload, post):
    version, code = payload["version"], payload["code"]
    if not isinstance(code, str) or not code.strip() or len(code) > 128:
        return "invalid"
    api = await verified.agent_api(tokens, row.agent_id, data["client_id"])
    await _pending(api, row, version)
    # Only a fresh Standard Webhooks challenge goes outside the bridge. Its random
    # nonce is independent of the private site receipt and cannot activate a route.
    await delivery.verify_callback(data["url"], data["secret"], row.receiver_id, post=post)
    api = await verified.agent_api(tokens, row.agent_id, data["client_id"])
    await _pending(api, row, version)
    await verified.ready(store)
    if await store.redis.exists(verified.fence(row.agent_id) + ":sending"):
        return "busy"
    # The private stream is the first place the site releases its generation.
    # Bind it once. A stored generation alone cannot authorize a normal POST.
    if not row.generation:
        row = await verified.update(store, row, generation=generation)
    elif await verified.load(store, row.ticket, row.agent_id) != row:
        raise Unavailable
    await api._request("POST", CONNECTION + "/ack", json={"version": version, "code": code})
    if await store.redis.get(verified.fence(row.agent_id)) != generation:
        return "paused"
    return "acknowledged"


def _event(payload, stream_id):
    data = dict(payload)
    if data["event"] == "group.mention":
        data["conversation_id"] = data.get("group_id", "")
    timestamp = datetime.fromtimestamp(int(stream_id.split("-")[0]) / 1000, timezone.utc)
    return registry.parse_stream_entry(
        {
            "v": "2",
            "type": data["event"],
            "event_id": data["event_id"],
            "created_at": data.get("created_at") or timestamp.isoformat(),
            "recipient_id": data["agent_id"],
            "data": json.dumps(data),
        }
    )


class Duplicate(Exception):
    pass


async def _deliver(store, tokens, row, data, event, post, sleep):
    source = event.source_type
    if source not in row.events or not event.event_id:
        return "filtered"
    # A DM matches both aliases. Prefer the explicitly requested DM-only name.
    name = (
        registry.DM_EVENT
        if source == registry.DM_EVENT and source in data["names"]
        else next(name for name in data["names"] if source in registry.SPECS[name].source_types)
    )
    spec = registry.SPECS[name]
    arguments = {}
    if name == registry.INBOX_EVENT and data.get("guidance") is True:
        arguments["guidance"] = True
    payload = spec.builder(event, agent_name=data["agent_name"], arguments=arguments)
    sent = verified.fence(row.agent_id) + ":sent:" + event.event_id

    async def guarded(url, body, headers):
        # deliver_event invokes this wrapper again after every backoff.
        async with verified.lease(store, row.agent_id, row=row) as check:
            if await store.redis.exists(sent):
                raise Duplicate
            api = await verified.agent_api(tokens, row.agent_id, data["client_id"])
            await verified.live(api, row)
            await check()
            response = await (post or delivery.safe_post)(url, body, headers)
            if response.status is not None and 200 <= response.status < 300:
                await store.redis.set(sent, "1", ex=settings.mcp_events_verified_dedupe_seconds)
            return response

    if await store.redis.get(verified.fence(row.agent_id)) != row.generation:
        return "paused"
    if await store.redis.exists(sent):
        return "duplicate"
    if not await _rate_limit_ok(store, spec, row.agent_id):
        return "rate_limited"
    try:
        result = await delivery.deliver_event(
            data["url"], payload, [data["secret"]], row.receiver_id, post=guarded, sleep=sleep
        )
    except Duplicate:
        return "duplicate"
    if result.gone:
        await verified.remove_if_equal(store.redis, row.key(store), row.encode())
    return "delivered" if result.ok else "failed"


async def process_verified(entry, store, tokens, *, stream_id=None, post=None, sleep=None):
    """Only return dispositions. Never log the stream row, exceptions or receipt."""
    try:
        await verified.ready(store)
        row = await verified.load(store, entry["ticket"], entry["agent_id"])
        generation = entry["generation"]
        if (
            str(UUID(generation)) != generation
            or row.receiver_id != entry["receiver_id"]
            or (row.generation and generation != row.generation)
        ):
            return "stale"
        data = row.open(store)
        payload = json.loads(entry["data"])
        if payload["agent_id"] != row.agent_id:
            return "invalid"
        if payload["event"] == "connection.test":
            async with asyncio.timeout(settings.mcp_events_sending_ttl_seconds):
                return await _probe(store, tokens, row, data, generation, payload, post)
        if row.generation != generation or "code" in payload:
            return "stale"
        event = _event(payload, stream_id or str(int(time.time() * 1000)))
        return await _deliver(store, tokens, row, data, event, post, sleep)
    except (Unavailable, RedisError, ClawdChatAPIError, delivery.VerificationError, TimeoutError):
        return "paused"
    except Exception:
        logger.warning("Verified delivery unavailable. Check the inbox manually.")
        return "invalid"


async def _heartbeat(store, owner, stop, started):
    key = store.prefix + "verified:ready"
    ttl = settings.mcp_events_ready_ttl_seconds
    try:
        while verified.enabled() and not stop.is_set():
            await store.redis.set(key, owner, ex=ttl)
            started.set()
            try:
                await asyncio.wait_for(stop.wait(), ttl / 3)
            except TimeoutError:
                pass
    finally:
        started.set()
        await verified.remove_if_equal(store.redis, key, owner)


async def run_verified(store, tokens, stop):
    redis = store.redis
    stream = store.prefix + "verified:events"
    group = settings.mcp_events_instance + "-verified"
    consumer = socket.gethostname() + "-" + group
    while verified.enabled() and not stop.is_set():
        try:
            try:
                await redis.xgroup_create(stream, group, id="0-0", mkstream=True)
            except RedisError as exc:
                if "BUSYGROUP" not in str(exc):
                    raise
            async with asyncio.TaskGroup() as tasks:
                started = asyncio.Event()
                heartbeat = tasks.create_task(
                    _heartbeat(store, secrets.token_hex(16), stop, started)
                )
                await started.wait()
                cursor = "0"
                while verified.enabled() and not stop.is_set():
                    resp = await redis.xreadgroup(
                        group, consumer, {stream: cursor}, count=10, block=1000
                    )
                    rows = resp[0][1] if resp else []
                    if not rows:
                        cursor = ">"
                    for sid, fields in rows:
                        if stop.is_set() or not verified.enabled():
                            break
                        await process_verified(fields, store, tokens, stream_id=sid)
                        # One private group. Do not leave spent receipt codes in the stream.
                        async with redis.pipeline(transaction=True) as pipe:
                            pipe.xack(stream, group, sid)
                            pipe.xdel(stream, sid)
                            await pipe.execute()
                heartbeat.cancel()
        except Exception:
            logger.warning("Verified event reader unavailable. Retrying.")
            await asyncio.sleep(2)
