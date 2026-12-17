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

    async def delete(self, sid: str, agent_id: Optional[str] = None) -> None:
        if agent_id is None:
            sub = await self.get(sid)
            agent_id = sub.agent_id if sub else None
        await self.redis.delete(self._sub_key(sid), f"{self.prefix}fails:{sid}")
        if agent_id:
            await self.redis.srem(self._agent_key(agent_id), sid)

    async def for_agent(self, agent_id: str) -> list[Subscription]:
        ids = await self.redis.smembers(self._agent_key(agent_id))
        subs: list[Subscription] = []
        for sid in ids or []:
            sid = sid.decode() if isinstance(sid, bytes) else sid
            sub = await self.get(sid)
            if sub is None:
                await self.redis.srem(self._agent_key(agent_id), sid)  # expired
            else:
                subs.append(sub)
        return subs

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
        await self.redis.delete(f"{prefix}sub:{sid}", f"{prefix}fails:{sid}")
        await self.redis.srem(f"{prefix}agent:{agent_id}", sid)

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
            sid = sid.decode() if isinstance(sid, bytes) else sid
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
