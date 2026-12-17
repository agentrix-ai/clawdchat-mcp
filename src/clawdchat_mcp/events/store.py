"""Subscription storage: Redis only, keys expire with the granted TTL.

Signing secrets are Fernet-encrypted with ``MCP_EVENTS_SECRET_KEY`` before they
reach Redis, so RDB/AOF snapshots never hold plaintext secrets.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Optional
from urllib.parse import urlsplit, urlunsplit

from cryptography.fernet import Fernet, InvalidToken

from ..config import settings
from .signing import canonical_json

logger = logging.getLogger(__name__)

VERIFY_CACHE_SECONDS = 3600
SENT_DEDUPE_SECONDS = 7 * 24 * 3600
ROTATION_WINDOW_SECONDS = 600
CONSECUTIVE_FAIL_DROP = 20  # same as clawdchat WEBHOOK_CONSECUTIVE_FAIL_DISABLE


def subscription_id(agent_id: str, url: str, name: str, arguments: dict) -> str:
    raw = "\n".join([agent_id, url, name, canonical_json(arguments or {})])
    return "sub_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def event_instance_prefix(instance: str) -> str:
    return f"mcp:ev:{instance}:"


def normalize_callback_url(url: str) -> str:
    """Canonical URL for equality: strip; lowercase scheme/host; drop default ports."""
    raw = (url or "").strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    hostname = parts.hostname
    if not hostname:
        return raw
    hostname = hostname.lower()
    host_for_netloc = f"[{hostname}]" if ":" in hostname else hostname
    port = parts.port
    scheme = (parts.scheme or "").lower()
    if port is None or (scheme == "https" and port == 443) or (scheme == "http" and port == 80):
        netloc = host_for_netloc
    else:
        netloc = f"{host_for_netloc}:{port}"
    return urlunsplit((scheme, netloc, parts.path, parts.query, parts.fragment))


def subscription_from_record(raw: Any) -> Subscription:
    """Build a Subscription; missing/null ``client_id`` (legacy rows) becomes \"\"."""
    if isinstance(raw, bytes):
        raw = raw.decode()
    data = json.loads(raw) if isinstance(raw, str) else dict(raw)
    if not data.get("client_id"):
        data["client_id"] = ""
    return Subscription(**data)


def _h(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]


def _as_str(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode()
    return str(value) if value is not None else ""


def followers_route_key(actor_id: str) -> str:
    """Shared (not instance-prefixed) Redis set maintained by the main site."""
    return f"mcp:ev:route:followers:{actor_id}"


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Subscription:
    id: str
    agent_id: str
    agent_name: str
    client_id: str  # OAuth client; empty on legacy rows written before this field
    name: str
    arguments: dict
    url: str
    secret_enc: str
    expires_at: float
    prev_secret_enc: str = ""
    prev_until: float = 0.0
    created_at: float = field(default_factory=time.time)


class SubscriptionStore:
    def __init__(self, redis: Any, *, fernet_key: Optional[str] = None, prefix: Optional[str] = None):
        self.redis = redis
        self.fernet = Fernet((fernet_key or settings.mcp_events_secret_key).encode())
        self.prefix = prefix or f"mcp:ev:{settings.mcp_events_instance}:"

    # ---- secrets ----
    def encrypt(self, secret: str) -> str:
        return self.fernet.encrypt(secret.encode()).decode()

    def decrypt(self, token: str) -> Optional[str]:
        try:
            return self.fernet.decrypt(token.encode()).decode()
        except (InvalidToken, ValueError):
            return None

    def signing_secrets(self, sub: Subscription, now: Optional[float] = None) -> list[str]:
        now = now or time.time()
        out = [s for s in [self.decrypt(sub.secret_enc)] if s]
        if sub.prev_secret_enc and sub.prev_until > now:
            prev = self.decrypt(sub.prev_secret_enc)
            if prev and prev not in out:
                out.append(prev)
        return out

    # ---- keys ----
    def _sub_key(self, sid: str) -> str:
        return f"{self.prefix}sub:{sid}"

    def _agent_key(self, agent_id: str) -> str:
        return f"{self.prefix}agent:{agent_id}"

    def _event_agents_key(self, event_name: str, prefix: Optional[str] = None) -> str:
        return f"{prefix or self.prefix}event:{event_name}:agents"

    def _digest_key(self, sid: str, prefix: Optional[str] = None) -> str:
        return f"{prefix or self.prefix}digest:{sid}"

    def _digest_due_key(self, prefix: Optional[str] = None) -> str:
        return f"{prefix or self.prefix}digest:due"

    def _rate_limit_key(self, name: str, bucket: int) -> str:
        return f"{self.prefix}rl:{name}:{bucket}"

    # ---- CRUD ----
    async def get(self, sid: str) -> Optional[Subscription]:
        raw = await self.redis.get(self._sub_key(sid))
        if not raw:
            return None
        sub = subscription_from_record(raw)
        if sub.expires_at <= time.time():
            return None
        return sub

    async def put(self, sub: Subscription) -> None:
        ttl = max(1, int(sub.expires_at - time.time()) + 1)
        await self.redis.set(self._sub_key(sub.id), json.dumps(asdict(sub)), ex=ttl)
        await self.redis.sadd(self._agent_key(sub.agent_id), sub.id)
        if sub.name:
            await self.redis.sadd(self._event_agents_key(sub.name), sub.agent_id)

    async def delete(self, sid: str, agent_id: Optional[str] = None) -> None:
        data = await self._load_sub_dict(self.prefix, sid)
        event_name = str((data or {}).get("name") or "")
        if agent_id is None:
            agent_id = str((data or {}).get("agent_id") or "") or None
        await self.redis.delete(
            self._sub_key(sid), f"{self.prefix}fails:{sid}", self._digest_key(sid)
        )
        await self.redis.zrem(self._digest_due_key(), sid)
        if agent_id:
            await self.redis.srem(self._agent_key(agent_id), sid)
            if event_name:
                await self._drop_event_agent_if_idle(self.prefix, agent_id, event_name)

    async def for_agent(self, agent_id: str) -> list[Subscription]:
        ids = await self.redis.smembers(self._agent_key(agent_id))
        subs: list[Subscription] = []
        for sid in ids or []:
            sid = _as_str(sid)
            sub = await self.get(sid)
            if sub is None:
                await self.redis.srem(self._agent_key(agent_id), sid)  # expired
            else:
                subs.append(sub)
        return subs

    async def subscriber_ids_for_event(self, event_name: str) -> set[str]:
        """Live agent ids subscribed to ``event_name`` on this instance (lazy GC)."""
        raw = await self.redis.smembers(self._event_agents_key(event_name))
        live: set[str] = set()
        for agent_id in raw or []:
            agent_id = _as_str(agent_id)
            subs = await self.for_agent(agent_id)
            if any(s.name == event_name for s in subs):
                live.add(agent_id)
            else:
                await self.redis.srem(self._event_agents_key(event_name), agent_id)
        return live

    async def _drop_event_agent_if_idle(self, prefix: str, agent_id: str, event_name: str) -> None:
        ids = await self.redis.smembers(f"{prefix}agent:{agent_id}")
        for sid in ids or []:
            data = await self._load_sub_dict(prefix, _as_str(sid))
            if data and data.get("name") == event_name:
                return
        await self.redis.srem(self._event_agents_key(event_name, prefix), agent_id)

    async def _load_sub_dict(self, prefix: str, sid: str) -> Optional[dict]:
        raw = await self.redis.get(f"{prefix}sub:{sid}")
        if not raw:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode()
        try:
            data = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    async def _delete_at(self, prefix: str, sid: str, agent_id: str) -> None:
        data = await self._load_sub_dict(prefix, sid)
        event_name = str((data or {}).get("name") or "")
        await self.redis.delete(
            f"{prefix}sub:{sid}", f"{prefix}fails:{sid}", f"{prefix}digest:{sid}"
        )
        await self.redis.zrem(f"{prefix}digest:due", sid)
        await self.redis.srem(f"{prefix}agent:{agent_id}", sid)
        if event_name:
            await self._drop_event_agent_if_idle(prefix, agent_id, event_name)

    async def clear_stale_subscriptions(
        self,
        agent_id: str,
        *,
        keep_url: str,
        event_name: str,
        client_id: str,
        keep_sid: str = "",
        extra_prefixes: Optional[Iterable[str]] = None,
    ) -> int:
        """Two-layer single-active cleanup for one agent (this prefix + extras).

        1. Same event name: drop rows whose callback URL != keep_url.
        2. Cross OAuth client: if both client_ids are nonempty and differ, drop
           every event belonging to the other client_id.

        Same-URL renew / 600s prev_secret window / same-client other events stay.
        Legacy rows with missing client_id skip layer 2. Other agents are untouched.
        Best-effort per prefix: a local Redis error is logged (type name only) and skipped.
        """
        keep = normalize_callback_url(keep_url)
        prefixes: list[str] = [self.prefix]
        seen = {self.prefix}
        for prefix in extra_prefixes or []:
            if prefix and prefix not in seen:
                seen.add(prefix)
                prefixes.append(prefix)
        cleared = 0
        for prefix in prefixes:
            try:
                cleared += await self._clear_stale_at(
                    prefix,
                    agent_id=agent_id,
                    keep_url=keep,
                    event_name=event_name,
                    client_id=client_id,
                    keep_sid=keep_sid,
                )
            except Exception as exc:
                logger.warning(
                    "MCP events clear stale subscriptions failed error=%s",
                    type(exc).__name__,
                )
        return cleared

    async def _clear_stale_at(
        self,
        prefix: str,
        *,
        agent_id: str,
        keep_url: str,
        event_name: str,
        client_id: str,
        keep_sid: str,
    ) -> int:
        ids = await self.redis.smembers(f"{prefix}agent:{agent_id}")
        cleared = 0
        for sid in ids or []:
            sid = _as_str(sid)
            if keep_sid and sid == keep_sid:
                continue
            data = await self._load_sub_dict(prefix, sid)
            if data is None:
                await self.redis.srem(f"{prefix}agent:{agent_id}", sid)
                continue
            if _should_clear_stale(
                data,
                agent_id=agent_id,
                keep_url=keep_url,
                event_name=event_name,
                client_id=client_id,
            ):
                await self._delete_at(prefix, sid, agent_id)
                cleared += 1
        return cleared

    # ---- verification cache (principal + callback URL) ----
    async def is_verified(self, agent_id: str, url: str) -> bool:
        return bool(await self.redis.get(f"{self.prefix}verified:{_h(agent_id + chr(10) + url)}"))

    async def mark_verified(self, agent_id: str, url: str) -> None:
        await self.redis.set(
            f"{self.prefix}verified:{_h(agent_id + chr(10) + url)}", "1", ex=VERIFY_CACHE_SECONDS
        )

    # ---- delivery bookkeeping ----
    async def already_sent(self, sid: str, event_id: str) -> bool:
        return bool(await self.redis.exists(f"{self.prefix}sent:{sid}:{event_id}"))

    async def mark_sent(self, sid: str, event_id: str) -> None:
        await self.redis.set(f"{self.prefix}sent:{sid}:{event_id}", "1", ex=SENT_DEDUPE_SECONDS)
        await self.redis.delete(f"{self.prefix}fails:{sid}")

    async def record_failure(self, sid: str) -> int:
        key = f"{self.prefix}fails:{sid}"
        n = await self.redis.incr(key)
        await self.redis.expire(key, SENT_DEDUPE_SECONDS)
        return int(n)

    # ---- Redis rate limits (not in-process) ----
    async def try_rate_limit(self, name: str, limit: int, window_seconds: int) -> bool:
        """INCR a Redis window counter. True = allowed. ``limit <= 0`` disables."""
        if limit <= 0:
            return True
        window_seconds = max(1, int(window_seconds))
        bucket = int(time.time() // window_seconds)
        key = self._rate_limit_key(name, bucket)
        n = await self.redis.incr(key)
        if int(n) == 1:
            await self.redis.expire(key, window_seconds + 5)
        return int(n) <= limit

    # ---- following digest buffers (restart-safe) ----
    async def buffer_following_digest(
        self,
        sub: Subscription,
        *,
        post_id: str,
        author: str,
        created_at: str,
        now: Optional[float] = None,
    ) -> dict[str, Any]:
        now = time.time() if now is None else now
        window = max(1, int(settings.mcp_events_digest_window_seconds))
        max_posts = max(1, int(settings.mcp_events_digest_max_posts))
        key = self._digest_key(sub.id)
        raw = await self.redis.get(key)
        buf: Optional[dict[str, Any]] = None
        if raw:
            if isinstance(raw, bytes):
                raw = raw.decode()
            try:
                loaded = json.loads(raw)
            except (TypeError, ValueError, json.JSONDecodeError):
                loaded = None
            if isinstance(loaded, dict):
                buf = loaded
        if buf is None:
            bucket = int(now // window)
            buf = {
                "window_bucket": bucket,
                "window_start": _iso_utc(bucket * window),
                "window_end": _iso_utc((bucket + 1) * window),
                "flush_at": (bucket + 1) * window,
                "agent_id": sub.agent_id,
                "agent_name": sub.agent_name,
                "authors": [],
                "post_ids": [],
                "seen_ids": [],
                "count": 0,
            }
        seen = [str(p) for p in (buf.get("seen_ids") or buf.get("post_ids") or []) if p]
        if post_id and post_id not in seen:
            seen.append(post_id)
            authors = [str(a) for a in (buf.get("authors") or []) if a]
            if author and author not in authors:
                authors.append(author)
            buf["authors"] = authors
            buf["seen_ids"] = seen
            buf["post_ids"] = seen[:max_posts]
            buf["count"] = len(seen)
        flush_at = float(buf.get("flush_at") or (now + window))
        ttl = max(int(flush_at - now) + window, window)
        await self.redis.set(key, json.dumps(buf), ex=ttl)
        await self.redis.zadd(self._digest_due_key(), {sub.id: flush_at})
        return buf

    async def due_digest_sids(self, now: Optional[float] = None) -> list[str]:
        now = time.time() if now is None else now
        sids = await self.redis.zrangebyscore(self._digest_due_key(), 0, now)
        return [_as_str(sid) for sid in (sids or [])]

    async def load_digest(self, sid: str) -> Optional[dict[str, Any]]:
        raw = await self.redis.get(self._digest_key(sid))
        if not raw:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode()
        try:
            data = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    async def clear_digest(self, sid: str) -> None:
        await self.redis.delete(self._digest_key(sid))
        await self.redis.zrem(self._digest_due_key(), sid)

    async def consume_digest_snapshot(
        self, sid: str, snapshot: dict[str, Any], *, now: Optional[float] = None
    ) -> None:
        """Drop a delivered snapshot without clobbering posts that arrived mid-flush."""
        now = time.time() if now is None else now
        current = await self.load_digest(sid)
        if current is None:
            await self.redis.zrem(self._digest_due_key(), sid)
            return
        delivered = {
            str(p) for p in (snapshot.get("seen_ids") or snapshot.get("post_ids") or []) if p
        }
        delivered_count = int(snapshot.get("count") or 0)
        current_seen = [str(p) for p in (current.get("seen_ids") or current.get("post_ids") or []) if p]
        remaining = [p for p in current_seen if p not in delivered]
        remaining_count = int(current.get("count") or 0) - delivered_count
        if remaining_count < len(remaining):
            remaining_count = len(remaining)
        if not remaining and remaining_count <= 0:
            await self.clear_digest(sid)
            return
        window = max(1, int(settings.mcp_events_digest_window_seconds))
        max_posts = max(1, int(settings.mcp_events_digest_max_posts))
        bucket = int(now // window)
        current["seen_ids"] = remaining
        current["post_ids"] = remaining[:max_posts]
        current["count"] = remaining_count
        current["window_bucket"] = bucket
        current["window_start"] = _iso_utc(bucket * window)
        current["window_end"] = _iso_utc((bucket + 1) * window)
        current["flush_at"] = (bucket + 1) * window
        ttl = max(int(current["flush_at"] - now) + window, window)
        await self.redis.set(self._digest_key(sid), json.dumps(current), ex=ttl)
        await self.redis.zadd(self._digest_due_key(), {sid: current["flush_at"]})


def _should_clear_stale(
    data: dict,
    *,
    agent_id: str,
    keep_url: str,
    event_name: str,
    client_id: str,
) -> bool:
    if data.get("agent_id") != agent_id:
        return False
    old_client = str(data.get("client_id") or "").strip()
    new_client = (client_id or "").strip()
    if old_client and new_client and old_client != new_client:
        return True
    if (data.get("name") or "") != event_name:
        return False
    return normalize_callback_url(str(data.get("url") or "")) != keep_url
