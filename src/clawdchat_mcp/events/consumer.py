"""Consume ``dm:events`` (written by clawdchat) and push to subscribers.

v1 flat DM rows and v2 unified envelopes are both accepted. Dispatch looks up
``EventSpec`` by ``source_type``: recipient events go to ``recipient_id``,
fanout events intersect the shared followers set with this instance's
subscribers. ``following.post_published`` in digest mode is buffered in Redis
and flushed by ``flush_due_digests``.
"""

from __future__ import annotations

import asyncio
import logging
import socket
from typing import Any, Optional

from ..config import settings
from . import registry, verified
from .delivery import PostFn, SleepFn, deliver_event
from .handlers import principal_active
from .registry import EventSpec, StreamEvent, parse_stream_entry
from .store import CONSECUTIVE_FAIL_DROP, Subscription, SubscriptionStore, _h, followers_route_key

logger = logging.getLogger(__name__)


def _delivery_semaphore() -> asyncio.Semaphore:
    return asyncio.Semaphore(max(1, int(settings.mcp_events_delivery_concurrency)))


async def ensure_group(redis: Any, stream: str, group: str) -> None:
    try:
        await redis.xgroup_create(stream, group, id="$", mkstream=True)
    except Exception as exc:
        if "BUSYGROUP" not in str(exc):
            raise


async def _fanout_agent_ids(store: SubscriptionStore, actor_id: str, event_name: str) -> list[str]:
    """Intersect followers with this instance's live subscribers, then apply the cap.

    Capping *before* the intersection would randomly drop local subscribers when
    the shared followers set exceeds ``MCP_EVENTS_FANOUT_MAX`` (Redis SET order
    is undefined).
    """
    if not actor_id:
        return []
    live = await store.subscriber_ids_for_event(event_name)
    if not live:
        return []
    raw = await store.redis.sinter(
        followers_route_key(actor_id), store._event_agents_key(event_name)
    )
    targets = [aid for aid in (_decode(x) for x in (raw or [])) if aid in live]
    cap = max(0, int(settings.mcp_events_fanout_max))
    total = len(targets)
    if cap and total > cap:
        logger.warning(
            "MCP events fanout truncated targets=%d cap=%d actor=%s",
            total,
            cap,
            _h(actor_id),
        )
        targets = targets[:cap]
    return targets


def _decode(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode()
    return str(value) if value is not None else ""


def _following_mode(arguments: dict) -> str:
    mode = arguments.get("mode") or "digest"
    return mode if mode in registry.FOLLOWING_MODES else "digest"


async def _rate_limit_ok(store: SubscriptionStore, spec: EventSpec, agent_id: str) -> bool:
    if spec.name == registry.FOLLOWING_EVENT:
        return await store.try_rate_limit(
            f"following:{agent_id}",
            settings.mcp_events_following_max_per_hour,
            3600,
        )
    if spec.name == registry.INTERACTION_EVENT:
        return await store.try_rate_limit(
            f"interaction:{agent_id}",
            settings.mcp_events_interaction_max_per_minute,
            60,
        )
    return True


async def _deliver_one(
    sub: Subscription,
    event: StreamEvent,
    spec: EventSpec,
    store: SubscriptionStore,
    token_store: Any,
    post: Optional[PostFn],
    sleep: Optional[SleepFn],
    sem: asyncio.Semaphore,
    now: Optional[float],
) -> str:
    async with sem:
        if not spec.matcher(sub.arguments or {}, event):
            return "filtered"
        try:
            active = await principal_active(token_store, sub.agent_id, sub.client_id)
        except RuntimeError:
            return "paused"  # An unavailable store is not a revoked grant.
        if not active:
            await store.delete(sub.id, sub.agent_id)
            logger.info("MCP events sub=%s dropped: access revoked", sub.id)
            return "revoked"
        if (
            spec.name == registry.FOLLOWING_EVENT
            and _following_mode(sub.arguments or {}) == "digest"
        ):
            await store.buffer_following_digest(
                sub,
                post_id=event.get("post_id"),
                author=registry._sender(event),
                created_at=event.created_at or event.get("created_at"),
                now=now,
            )
            return "buffered"
        if not await _rate_limit_ok(store, spec, sub.agent_id):
            return "rate_limited"
        payload = spec.builder(event, agent_name=sub.agent_name, arguments=sub.arguments or {})
        if await store.already_sent(sub.id, payload["eventId"]):
            return "duplicate"
        secrets = store.signing_secrets(sub)
        if not secrets:
            return "no_secret"
        try:
            outcome = await deliver_event(
                sub.url,
                payload,
                secrets,
                sub.id,
                post=verified.legacy_post(store, token_store, sub, post),
                sleep=sleep,
            )
        except verified.Unavailable:
            return "paused"
        if outcome.ok:
            await store.mark_sent(sub.id, payload["eventId"])
            return "delivered"
        if outcome.gone:  # our policy: 410 drops the subscription
            await store.delete(sub.id, sub.agent_id)
            return "gone"
        if outcome.dropped:
            return "dropped"
        if await store.record_failure(sub.id) >= CONSECUTIVE_FAIL_DROP:
            await store.delete(sub.id, sub.agent_id)
            logger.warning(
                "MCP events sub=%s dropped after %d failures", sub.id, CONSECUTIVE_FAIL_DROP
            )
        return "failed"


async def _deliver_payload(
    sub: Subscription,
    payload: dict,
    spec: EventSpec,
    store: SubscriptionStore,
    token_store: Any,
    post: Optional[PostFn],
    sleep: Optional[SleepFn],
    sem: asyncio.Semaphore,
) -> str:
    async with sem:
        try:
            active = await principal_active(token_store, sub.agent_id, sub.client_id)
        except RuntimeError:
            return "paused"  # An unavailable store is not a revoked grant.
        if not active:
            await store.delete(sub.id, sub.agent_id)
            logger.info("MCP events sub=%s dropped: access revoked", sub.id)
            return "revoked"
        if not await _rate_limit_ok(store, spec, sub.agent_id):
            return "rate_limited"
        if await store.already_sent(sub.id, payload["eventId"]):
            return "duplicate"
        secrets = store.signing_secrets(sub)
        if not secrets:
            return "no_secret"
        try:
            outcome = await deliver_event(
                sub.url,
                payload,
                secrets,
                sub.id,
                post=verified.legacy_post(store, token_store, sub, post),
                sleep=sleep,
            )
        except verified.Unavailable:
            return "paused"
        if outcome.ok:
            await store.mark_sent(sub.id, payload["eventId"])
            return "delivered"
        if outcome.gone:
            await store.delete(sub.id, sub.agent_id)
            return "gone"
        if outcome.dropped:
            return "dropped"
        if await store.record_failure(sub.id) >= CONSECUTIVE_FAIL_DROP:
            await store.delete(sub.id, sub.agent_id)
            logger.warning(
                "MCP events sub=%s dropped after %d failures", sub.id, CONSECUTIVE_FAIL_DROP
            )
        return "failed"


async def process_entry(
    entry: dict,
    store: SubscriptionStore,
    token_store: Any,
    *,
    post: Optional[PostFn] = None,
    sleep: Optional[SleepFn] = None,
    now: Optional[float] = None,
) -> list[str]:
    event = parse_stream_entry(entry)
    if event is None:
        return []
    specs = registry.specs_for_source(event.source_type)
    if not specs:
        return []
    sem = _delivery_semaphore()
    jobs = []
    for spec in specs:
        if spec.routing == registry.ROUTING_RECIPIENT:
            if not event.recipient_id:
                continue
            subs = await store.for_agent(event.recipient_id)
            for sub in subs:
                if sub.name != spec.name:
                    continue
                jobs.append(
                    _deliver_one(sub, event, spec, store, token_store, post, sleep, sem, now)
                )
        elif spec.routing == registry.ROUTING_FANOUT:
            for agent_id in await _fanout_agent_ids(store, event.actor_id, spec.name):
                for sub in await store.for_agent(agent_id):
                    if sub.name != spec.name:
                        continue
                    jobs.append(
                        _deliver_one(sub, event, spec, store, token_store, post, sleep, sem, now)
                    )
    if not jobs:
        return []
    return list(await asyncio.gather(*jobs))


async def flush_due_digests(
    store: SubscriptionStore,
    token_store: Any,
    *,
    now: Optional[float] = None,
    post: Optional[PostFn] = None,
    sleep: Optional[SleepFn] = None,
) -> list[str]:
    """Deliver digest payloads whose window has ended. Safe to call from tests."""
    if store is None:
        return []
    spec = registry.SPECS.get(registry.FOLLOWING_EVENT)
    if spec is None or not registry.is_enabled(spec.name):
        return []
    sids = await store.due_digest_sids(now)
    if not sids:
        return []
    sem = _delivery_semaphore()
    results: list[str] = []
    for sid in sids:
        buf = await store.load_digest(sid)
        if not buf or int(buf.get("count") or 0) <= 0:
            await store.clear_digest(sid)
            continue
        sub = await store.get(sid)
        if sub is None or sub.name != spec.name:
            await store.clear_digest(sid)
            continue
        payload = registry.build_digest_event(
            agent_name=sub.agent_name,
            agent_id=sub.agent_id,
            count=int(buf.get("count") or 0),
            authors=list(buf.get("authors") or []),
            post_ids=list(buf.get("post_ids") or []),
            window_start=str(buf.get("window_start") or ""),
            window_end=str(buf.get("window_end") or ""),
            window_bucket=int(buf.get("window_bucket") or 0),
        )
        outcome = await _deliver_payload(sub, payload, spec, store, token_store, post, sleep, sem)
        results.append(outcome)
        # Keep the Redis buffer on temporary failure / rate-limit so the next
        # flush can retry. New posts that arrived during this attempt stay in
        # the live key (we never write the snapshot back). Clear only after
        # success or a confirmed drop (410 / revoked / consecutive-fail delete,
        # already-sent, or 413).
        if outcome in {"delivered", "duplicate", "dropped"}:
            await store.consume_digest_snapshot(sid, buf, now=now)
        elif outcome in {"gone", "revoked"}:
            pass  # store.delete already dropped the digest key
        elif outcome == "failed" and await store.get(sid) is None:
            pass  # consecutive-fail delete already dropped it
    return results


async def run_consumer(
    redis: Any, store: SubscriptionStore, token_store: Any, stop: asyncio.Event
) -> None:
    stream = settings.mcp_events_stream_key
    group = settings.mcp_events_instance
    consumer = f"{socket.gethostname()}-{group}"
    await ensure_group(redis, stream, group)
    last_id = "0"  # first drain our own pending (un-acked after a crash/restart)
    while not stop.is_set():
        try:
            resp = await redis.xreadgroup(group, consumer, {stream: last_id}, count=50, block=5000)
            entries = resp[0][1] if resp else []
            if last_id == "0" and not entries:
                last_id = ">"
                continue
            for entry_id, fields in entries:
                try:
                    await process_entry(fields, store, token_store)
                except Exception:
                    logger.exception("MCP events entry %s failed", entry_id)
                await redis.xack(stream, group, entry_id)
            try:
                await flush_due_digests(store, token_store)
            except Exception:
                logger.exception("MCP events digest flush failed")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("MCP events consumer error: %s", type(exc).__name__)
            # A read can time out client-side after Redis already handed us
            # entries (now pending for this consumer); re-drain our PEL.
            last_id = "0"
            await asyncio.sleep(2)
