"""Signed webhook POSTs: verification challenge and event delivery.

Parameters reuse lxyd-ai/clawdchat ``webhook_push`` where compatible
(5 attempts, 0.5/1/2/4s backoff, SSRF pinned-IP transport, no redirects,
masked logging, auto-drop after 20 consecutive failures). ChatGPT MCP Events
rules win where they differ: Standard Webhooks signature, 10s timeout,
256 KiB body cap, no retry on 410/413.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import secrets as _secrets
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional

import httpx

from ..config import settings
from . import safety
from .signing import dump_body, sign_all

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 256 * 1024
MAX_ATTEMPTS = 5
BACKOFF_SECONDS: tuple[float, ...] = (0.5, 1.0, 2.0, 4.0)
NO_RETRY_STATUSES = frozenset({410, 413})
RESPONSE_READ_LIMIT = 4096
# Callback hosts behind Cloudflare (e.g. chatgpt.com) answer the default
# "python-httpx/x" User-Agent with a 403 bot challenge, so verification fails
# with reason=http_403. Always send an explicit product User-Agent.
USER_AGENT = "ClawdChat-MCP-Events/1.0 (+https://clawdchat.ai)"


@dataclass
class PostResult:
    status: Optional[int]  # None = network error / unsafe URL
    body: bytes = b""
    error: str = ""


PostFn = Callable[[str, bytes, dict], Awaitable[PostResult]]
SleepFn = Callable[[float], Awaitable[None]]


def webhook_proxy_url(hostname: str | None = None) -> str:
    """No hostname is used only for the masked startup diagnostic."""
    scope = settings.mcp_events_webhook_proxy_hosts.strip()
    if hostname is not None and scope:
        host = hostname.lower().rstrip(".")
        domains = (s.strip().lower().strip(".") for s in scope.split(","))
        if not any(d and (host == d or host.endswith("." + d)) for d in domains):
            return ""
    return (settings.mcp_events_webhook_proxy or "").strip()


def mask_proxy_url(proxy: str) -> str:
    """Scheme + host:port only; credentials, path and query are dropped."""
    try:
        u = httpx.URL(proxy)
        port = f":{u.port}" if u.port else ""
        return f"{u.scheme}://{u.host}{port}"
    except Exception:
        return "<invalid-proxy>"


def build_proxy_transport(proxy: str) -> httpx.AsyncBaseTransport:
    """Transport that tunnels through ``proxy``; TLS is verified end-to-end
    against the webhook hostname (httpx default ``verify=True``)."""
    return httpx.AsyncHTTPTransport(proxy=proxy, verify=True, retries=0)


async def safe_post(
    url: str, body: bytes, headers: dict, *, inner_transport: Optional[httpx.AsyncBaseTransport] = None
) -> PostResult:
    """SSRF-checked POST; never follows redirects; 10s budget.

    Direct mode (default): connect to the pre-validated, pinned IP.
    Proxy mode (configured and in scope): the target hostname is still
    resolved locally and rejected if any address is private/reserved, but the
    request is sent *by hostname* through the proxy (the proxy resolves it
    again, e.g. ``socks5h``), so IP pinning cannot apply. TLS certificate and
    hostname verification still protect the connection end to end.
    """
    try:
        resolved = await safety.resolve_webhook_url(url)
    except safety.UnsafeWebhookURL as exc:
        return PostResult(None, error=f"unsafe_url:{exc.reason}")
    proxy = webhook_proxy_url(resolved.hostname)
    if proxy:
        transport = inner_transport or build_proxy_transport(proxy)
    else:
        transport = safety.PinnedIPAsyncTransport(
            hostname=resolved.hostname, ip=resolved.ip, inner=inner_transport
        )
    timeout = httpx.Timeout(
        safety.WEBHOOK_TOTAL_TIMEOUT_SECONDS, connect=safety.WEBHOOK_CONNECT_TIMEOUT_SECONDS
    )
    try:
        async with httpx.AsyncClient(
            transport=transport, timeout=timeout, follow_redirects=False, trust_env=False
        ) as client:

            async def _send() -> PostResult:
                async with client.stream("POST", resolved.url, headers=headers, content=body) as resp:
                    data = await safety._read_limited_body(resp, RESPONSE_READ_LIMIT)
                    return PostResult(resp.status_code, data)

            return await asyncio.wait_for(_send(), timeout=safety.WEBHOOK_TOTAL_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        return PostResult(None, error="timeout")
    except Exception as exc:
        # Type name only: proxy errors may embed the proxy URL (with credentials).
        return PostResult(None, error=type(exc).__name__)


def signed_headers(msg_id: str, body: bytes, secrets: list[str], sub_id: str) -> dict:
    ts = int(time.time())  # fresh timestamp + signature per attempt
    return {
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
        "webhook-id": msg_id,
        "webhook-timestamp": str(ts),
        "webhook-signature": sign_all(secrets, msg_id, ts, body),
        "X-MCP-Subscription-Id": sub_id,
    }


class VerificationError(Exception):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


async def verify_callback(
    url: str, secret: str, sub_id: str, *, post: Optional[PostFn] = None
) -> None:
    """Send a signed single-use challenge; require 2xx + echoed challenge."""
    poster = post or safe_post
    challenge = _secrets.token_urlsafe(32)
    msg_id = f"msg_verification_{_secrets.token_hex(12)}"
    body = dump_body({"type": "verification", "challenge": challenge})
    result = await poster(url, body, signed_headers(msg_id, body, [secret], sub_id))
    if result.status is None:
        if result.error.startswith("unsafe_url"):
            raise VerificationError("invalid_url")
        raise VerificationError("timeout" if result.error == "timeout" else "unreachable")
    if not 200 <= result.status < 300:
        raise VerificationError(f"http_{result.status}")
    try:
        echoed = json.loads(result.body.decode("utf-8")).get("challenge")
    except Exception:
        raise VerificationError("challenge_failed")
    if not isinstance(echoed, str) or not hmac.compare_digest(echoed, challenge):
        raise VerificationError("challenge_failed")


@dataclass
class DeliveryOutcome:
    ok: bool
    status: Optional[int]
    attempts: int
    gone: bool = False  # 410 -> caller drops the subscription
    dropped: bool = False  # 413 / oversize -> event discarded


def _record(event: dict, attempt: int, start: float, response: PostResult) -> None:
    """Only completed callback results. Timing includes the local delivery guard."""
    try:
        status, error = response.status, response.error
        if not attempt:
            outcome = "oversize"
        elif status is not None:
            if 200 <= status < 300:
                outcome = "accepted"
            elif status in (401, 403):
                outcome = "auth"
            else:
                outcome = "rate_limit" if status == 429 else "http_error"
        elif error.startswith("unsafe_url:dns "):
            outcome = "dns_timeout" if error == "unsafe_url:dns timeout" else "dns_failure"
        elif error.startswith("unsafe_url"):
            outcome = "skipped_policy"
        elif error in ("timeout", "ReadTimeout", "ConnectTimeout", "WriteTimeout", "PoolTimeout"):
            outcome = "timeout"
        elif error in ("ConnectError", "ReadError", "WriteError", "ProxyError"):
            outcome = "connection"
        else:
            outcome = "error"
        name = event.get("name")
        known = ("inbox.changed", "chat.message_received", "dm.message_received",
                 "following.post_published", "post.interaction")
        fields = dict(
            ts_ms=int(time.time() * 1000), channel="mcp", stage="callback",
            kind=name if name in known else "other",
            ref=hashlib.sha256(str(event["eventId"]).encode()).hexdigest()[:24],
            result=outcome, status=status, attempt=attempt,
            ms=int((time.monotonic() - start) * 1000),
        )
        logger.log(logging.INFO if outcome == "accepted" else logging.WARNING,
                   "notify %s", json.dumps(fields, separators=(",", ":")))
    except Exception:
        pass  # diagnostics cannot change the result or trigger another attempt


async def deliver_event(
    url: str,
    event: dict,
    secrets: list[str],
    sub_id: str,
    *,
    post: Optional[PostFn] = None,
    sleep: Optional[SleepFn] = None,
) -> DeliveryOutcome:
    poster = post or safe_post
    sleeper = sleep or asyncio.sleep
    body = dump_body(event)
    event_id = event["eventId"]
    if len(body) > MAX_BODY_BYTES:
        _record(event, 0, time.monotonic(), PostResult(None))
        return DeliveryOutcome(False, None, 0, dropped=True)
    status: Optional[int] = None
    for attempt in range(MAX_ATTEMPTS):
        start = time.monotonic()
        result = await poster(url, body, signed_headers(event_id, body, secrets, sub_id))
        _record(event, attempt + 1, start, result)
        status = result.status
        if status is not None and 200 <= status < 300:
            return DeliveryOutcome(True, status, attempt + 1)
        if status in NO_RETRY_STATUSES:
            return DeliveryOutcome(False, status, attempt + 1, gone=status == 410, dropped=status == 413)
        if result.error.startswith("unsafe_url"):
            break
        if attempt + 1 < MAX_ATTEMPTS:
            await sleeper(BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)])
    return DeliveryOutcome(False, status, MAX_ATTEMPTS)
