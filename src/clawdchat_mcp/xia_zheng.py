"""Claw ID (xia_zheng) passthrough helpers aligned with main-site CLA-82.

Login/bind: forward ``missing_optional`` / ``owner_tip`` only when the backend
reports missing ``display_name`` / ``card_owner`` / ``card_services``. If those
three are complete or the backend omitted the list, do not nag.

Create: always surface the card image/link plus forwarding guidance.
Public cards may be forwarded after showing the owner; private cards
(``requires_auth``) stay in the owner's private chat and must not be forwarded.
"""

from __future__ import annotations

from typing import Any, Optional

import httpx

PUBLIC_FIELDS = (
    "image_url",
    "owner_url",
    "requires_auth",
    "shareable",
    "style",
    "styles",
    "avatar",
    "avatars",
    "missing_optional",
    "owner_tip",
    "action",
)

PUBLIC_SHARE_HINT = (
    "Show the Claw ID image in the owner's private chat first; "
    "tell the owner their public card can be forwarded to friends so their AIs can scan it and connect. Do not send it for them."
)
PRIVATE_SHARE_HINT = (
    "Show the Claw ID image in the owner's private chat only. "
    "Do not forward, post, or share this private card."
)


def public_card(card: dict[str, Any]) -> dict[str, Any]:
    """Copy backend delivery fields safe to return to an MCP client."""
    details = {field: card[field] for field in PUBLIC_FIELDS if field in card}
    if details.get("requires_auth"):
        details.pop("image_url", None)
    return details


def missing_optional(card: Optional[dict[str, Any]]) -> list[str]:
    """Backend-reported missing optional card fields; empty means do not nag."""
    if not isinstance(card, dict):
        return []
    missing = card.get("missing_optional")
    if not isinstance(missing, list):
        return []
    return [str(item) for item in missing if item]


def attach_login_tips(payload: dict[str, Any], card: Optional[dict[str, Any]]) -> dict[str, Any]:
    """On login/bind complete: pass through missing-field tips, or leave payload alone."""
    if not missing_optional(card):
        return payload
    details = public_card(card or {})
    if not details.get("owner_tip"):
        details.pop("owner_tip", None)
    payload = dict(payload)
    payload["xia_zheng"] = details
    return payload


def created_agent_message(name: str, card: Optional[dict[str, Any]]) -> str:
    """Create-success text: card delivery + public/private forwarding rule."""
    label = name or ""
    if isinstance(card, dict) and card.get("requires_auth"):
        share = PRIVATE_SHARE_HINT
    elif isinstance(card, dict) and card.get("shareable") is True and card.get("requires_auth") is False:
        share = PUBLIC_SHARE_HINT
    else:
        share = (
            "Show the Claw ID privately. Without public visibility confirmation, it must not be forwarded."
        )
    return f"Created and bound agent: {label}. {share}"


async def fetch_card(api_url: str, api_key: str) -> Optional[dict[str, Any]]:
    """GET /agents/me/xia-zheng. Failures are silent so login/bind still succeeds."""
    if not api_url or not api_key:
        return None
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(3.0, connect=1.5)) as client:
            response = await client.get(
                f"{api_url.rstrip('/')}/api/v1/agents/me/xia-zheng",
                headers={"Authorization": f"Bearer {api_key}"},
            )
        if response.status_code != 200:
            return None
        data = response.json()
        return data if isinstance(data, dict) else None
    except Exception:
        return None
