"""Opt-in account device review. Only the site can approve a registration."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import hashlib
import json
import re
import time

import httpx

from .user_jwt import jwt_subject


@dataclass(frozen=True)
class Review:
    binding: tuple
    code: str = field(repr=False)
    url: str = field(repr=False)
    expires: float


# Ephemeral, like the OAuth confirmation tickets. No user JWT, card or API key.
ORIGINS = {"https://clawdchat.ai", "https://clawdchat.cn"}
_pending: dict[bytes, Review] = {}
_active: set[bytes] = set()
_RECOVER = ("Check list_my_agents(action='list') before doing anything else. "
            "Do not retry creation automatically. / 先查看已有账号，不要自动重建。")


def _expire(key, review):
    if _pending.get(key) is review:
        del _pending[key]


def _ask(review):
    return {
        "success": False, "needs_owner_confirmation": True, "confirm_url": review.url,
        "message": (
            "Privately show the owner this identity authorization link. Use an existing account if available. "
            "Only after they authorize a new Agent repeat the same create. Deliver the finished PNG privately "
            "with its owner link. No further approval is needed for access. "
            "仅私发身份授权链接。优先用已有账号。获准新建后用相同参数继续，建好私发实际虾证和管理链接，无需等回复。"
        ),
    }


def _stop(message):
    return None, {"success": False, "message": message}


def _matches(token, owner):
    # Only a consistency check on the direct HTTPS response. The API verifies
    # signature, expiry, one-use jti and the exact registration digest on POST.
    if not owner or jwt_subject(token) != owner:
        return False
    raw = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    return (claims.get("agent_defaults") is True and claims.get("typ") == "agent_setup" and claims.get("ch") == "new"
            and bool(re.fullmatch("[0-9a-f]{64}", claims.get("registration_digest", ""))))


async def reviewed_create(*, origin, token, owner, agent_id, suggestions, still_current):
    """Return (backend result for local binding only, safe reply to show)."""
    origin = origin.rstrip("/")
    if origin not in ORIGINS or not owner:
        return _stop("Device authorization unavailable. / 无法启动身份授权。")
    key = hashlib.sha256(token.encode()).digest()
    if key in _active:
        return _stop("Review in progress. / 正在处理。")
    _active.add(key)
    try:
        # Never apply stale defaults after a change of audience, skills or style.
        proposal = json.dumps(suggestions, sort_keys=True, separators=(",", ":")).encode()
        binding = (origin, owner, agent_id, hashlib.sha256(proposal).digest())
        review = _pending.get(key)
        if review and (review.binding != binding or time.monotonic() >= review.expires):
            _expire(key, review)
            return _stop(_RECOVER)
        async with httpx.AsyncClient(base_url=origin, follow_redirects=False,
                                     trust_env=False, timeout=12) as client:
            if not review:
                if len(_pending) + len(_active) > 256:
                    return _stop("Review busy. / 请稍后再试。")
                start = await client.post("/api/v1/auth/device/code", json={
                    "mode": "account", "onboarding_version": 2, "suggestions": suggestions,
                })
                start.raise_for_status()
                data = start.json()
                code = data["user_code"]
                url = origin + "/api/v1/auth/device/verify?code=" + code
                ttl = min(int(data["expires_in"]), 900)
                if (data.get("mode") != "account"
                        or (data.get("guidance") or {}).get("onboarding_version") != 2
                        or not re.fullmatch("[A-Z]+-[0-9]{4}", code)
                        or data["verification_uri_complete"] != url or not data["device_code"]
                        or ttl <= 0):
                    return _stop(_RECOVER)
                review = Review(binding, data["device_code"], url, time.monotonic() + ttl)
                _pending[key] = review
                asyncio.get_running_loop().call_later(ttl, _expire, key, review)
                return None, _ask(review)
            # Consume locally before polling. A lost reply must not replay a create.
            _expire(key, review)
            response = await client.post("/api/v1/auth/device/token",
                                         json={"device_code": review.code})
            if response.status_code == 428 and time.monotonic() < review.expires:
                _pending[key] = review
                return None, _ask(review)
            response.raise_for_status()
            grant = response.json()
            choice = grant.get("choice") or {}
            body = choice.get("registration")
            setup = grant.get("access_token", "")
            if (grant.get("scope") != "agent_setup" or choice.get("type") != "new"
                    or not _matches(setup, owner) or not isinstance(body, dict)
                    or body.get("name") != suggestions["name"].lower() or not body.get("client_brand")
                    or body.get("owner_choice") != suggestions["owner_choice"]
                    or body.get("card_owner") != suggestions.get("card_owner_display_name")
                    or "card_owner_display_name" in body
                    or body.get("card_style") != suggestions["card_style"]
                    or body.get("card_avatar") != suggestions["card_avatar"]
                    or body.get("card_services") != [v.strip() for v in suggestions.get("card_services", [])]
                    or (suggestions.get("visibility") and body.get("visibility") != suggestions["visibility"])
                    or body.get("bio_choice") != suggestions["bio_choice"]
                    or body.get("description") != suggestions.get("agent_bio")
                    or "agent_bio" in body
                    or not body.get("card_style") or not body.get("card_avatar")
                    or body.get("visibility") not in ("private", "public", "unlisted")
                    or not isinstance(body.get("card_services"), list)
                    or time.monotonic() >= review.expires or not await still_current()):
                return _stop(_RECOVER)
            result = await client.post("/api/v1/users/me/agents", json=body,
                                       headers={"Authorization": "Bearer " + setup})
            result.raise_for_status()
            created = result.json()
            if (not created.get("api_key") or not (created.get("agent") or {}).get("id")
                    or not await still_current()):
                return _stop(_RECOVER)
            return created, None
    except Exception:
        # Never return provider error details, response bodies or credentials.
        return _stop(_RECOVER)
    finally:
        _active.discard(key)
