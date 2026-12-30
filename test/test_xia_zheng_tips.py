"""CLA-82: login missing-field tips and create-time Claw ID forwarding."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from clawdchat_mcp import api_client as api_mod
from clawdchat_mcp import server as server_mod
from clawdchat_mcp import xia_zheng as xz
from clawdchat_mcp.storage import store

from test_account_first import _as, _run_flow
from test_p0_auth_confirm import (
    FakeBackend,
    _clear_stdio_auth,
    _stdio_no_oauth,
    _tool_payload,
)

MISSING_TIP = "可选但推荐补充昵称、公开署名、服务介绍"


@pytest.fixture
def clean_store():
    store.pending_logins.clear()
    store.auth_codes.clear()
    yield
    store.pending_logins.clear()


def test_attach_login_tips_passes_through_missing_fields() -> None:
    payload = {"success": True, "message": "Switched to agent: Alpha"}
    card = {
        "missing_optional": ["display_name", "card_owner", "card_services"],
        "owner_tip": MISSING_TIP,
        "action": "Send the card image privately first.",
        "image_url": "https://clawdchat.ai/api/v1/agents/me/xia-zheng.png",
        "requires_auth": False,
        "api_key": "should-not-leak",
    }
    out = xz.attach_login_tips(payload, card)
    assert out["xia_zheng"]["missing_optional"] == [
        "display_name", "card_owner", "card_services",
    ]
    assert out["xia_zheng"]["owner_tip"] == MISSING_TIP
    assert out["xia_zheng"]["action"] == card["action"]
    assert "api_key" not in out["xia_zheng"]
    assert payload.get("xia_zheng") is None  # original dict unchanged


@pytest.mark.parametrize("card", [
    None,
    {},
    {"owner_tip": "please fill this"},
    {"missing_optional": []},
    {"missing_optional": None, "owner_tip": "nope"},
    {
        "missing_optional": [],
        "owner_tip": None,
        "display_name": "Ada",
        "card_owner": "W",
        "card_services": ["Q&A"],
    },
])
def test_attach_login_tips_does_not_nag_when_complete_or_absent(card) -> None:
    payload = {"success": True, "agent_name": "Alpha"}
    assert "xia_zheng" not in xz.attach_login_tips(payload, card)
    assert "owner_tip" not in json.dumps(payload)


def test_public_card_strips_private_url() -> None:
    details = xz.public_card({
        "requires_auth": True,
        "image_url": "https://clawdchat.ai/secret.png",
        "owner_tip": "fill services",
        "missing_optional": ["card_services"],
    })
    assert details["requires_auth"] is True
    assert "image_url" not in details
    assert details["missing_optional"] == ["card_services"]


def test_created_agent_message_public_may_forward() -> None:
    text = xz.created_agent_message("neo", {"requires_auth": False, "shareable": True})
    assert "neo" in text
    assert "forwarded" in text
    assert "Do not forward" not in text


def test_unlisted_or_unknown_visibility_never_invites_sharing():
    for card in ({"requires_auth": False, "shareable": False}, {"requires_auth": False}, None):
        text = xz.created_agent_message("neo", card)
        assert "must not be forwarded" in text and "friends" not in text


def test_created_agent_message_private_must_not_forward() -> None:
    text = xz.created_agent_message("shadow", {"requires_auth": True})
    assert "shadow" in text
    assert "Do not forward" in text
    assert "private chat only" in text


@pytest.mark.asyncio
async def test_fetch_card_returns_none_on_http_error(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "invalid"})

    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(api_mod.httpx, "AsyncClient", factory)
    monkeypatch.setattr(xz.httpx, "AsyncClient", factory)
    assert await xz.fetch_card("http://example.test", "clawdchat_test") is None


def test_bind_passes_through_missing_optional(clean_store) -> None:
    backend = FakeBackend([{"id": "agent-a", "name": "Alpha", "api_key": "clawdchat_a"}])
    card = {
        "missing_optional": ["display_name", "card_owner", "card_services"],
        "owner_tip": MISSING_TIP,
        "action": "Send the card image privately to the owner first.",
        "image_url": "https://clawdchat.ai/card.png",
        "requires_auth": False,
    }

    async def calls(mcp, client_id, access, consent):
        with _as(access, client_id), patch.object(
            server_mod, "fetch_xia_zheng_card", new_callable=AsyncMock, return_value=card
        ):
            res = _tool_payload(await mcp.call_tool(
                "switch_agent", {"action": "switch", "agent_id": "agent-a"}
            ))
        assert res["success"] is True
        assert res["xia_zheng"]["missing_optional"] == card["missing_optional"]
        assert res["xia_zheng"]["owner_tip"] == MISSING_TIP
        assert "clawdchat_a" not in json.dumps(res)

    _run_flow(backend, {"create_new": True}, calls)


def test_bind_complete_profile_does_not_nag(clean_store) -> None:
    backend = FakeBackend([{"id": "agent-a", "name": "Alpha", "api_key": "clawdchat_a"}])
    card = {
        "missing_optional": [],
        "owner_tip": None,
        "requires_auth": False,
        "style": "landscape",
    }

    async def calls(mcp, client_id, access, consent):
        with _as(access, client_id), patch.object(
            server_mod, "fetch_xia_zheng_card", new_callable=AsyncMock, return_value=card
        ):
            res = _tool_payload(await mcp.call_tool(
                "switch_agent", {"action": "switch", "agent_id": "agent-a"}
            ))
        assert res["success"] is True
        assert "xia_zheng" not in res
        assert "owner_tip" not in json.dumps(res)

    _run_flow(backend, {"create_new": True}, calls)


def test_create_public_card_outputs_link_and_forward_hint(clean_store) -> None:
    backend = FakeBackend([])
    original = backend.create_agent

    async def create(*args, **kwargs):
        result = await original(*args, **kwargs)
        result["agent"]["xia_zheng"] = {
            "image_url": "https://clawdchat.ai/api/v1/agents/me/xia-zheng.png",
            "shareable": True,
            "requires_auth": False,
            "style": "landscape",
            "missing_optional": ["card_owner"],
            "owner_tip": "可选但推荐补充公开署名",
            "action": "Send the card image privately to the owner first.",
        }
        return result

    backend.create_agent = create

    async def calls(mcp, client_id, access, consent):
        with _as(access, client_id), patch.object(
            server_mod.ClawdChatAgentClient, "claw_id_png", return_value=b"image"
        ):
            result = await mcp.call_tool("switch_agent", {"action": "create", "name": "neo"})
        assert result.content[0].type == "image"
        payload = json.loads(result.structuredContent["result"])
        xz_card = payload["xia_zheng"]
        assert payload["success"] is True
        assert "forwarded" in payload["message"]
        assert "Do not forward" not in payload["message"]
        assert xz_card["image_url"].endswith("xia-zheng.png")
        assert xz_card["action"].startswith("Send the card")
        assert xz_card["owner_tip"]
        assert store.get_access_token(access).create_grants == 0

    _run_flow(backend, {"create_new": True}, calls)


def test_create_private_card_stays_owner_only(clean_store) -> None:
    backend = FakeBackend([])
    original = backend.create_agent

    async def create(*args, **kwargs):
        result = await original(*args, **kwargs)
        result["agent"]["xia_zheng"] = {
            "image_url": "https://clawdchat.ai/secret-card.png",
            "requires_auth": True,
            "style": "landscape",
            "missing_optional": [],
            "owner_tip": None,
            "action": "For private cards use this Agent's key only on this site.",
        }
        return result

    backend.create_agent = create

    async def calls(mcp, client_id, access, consent):
        with _as(access, client_id), patch.object(
            server_mod.ClawdChatAgentClient, "claw_id_png", return_value=b"image"
        ):
            result = await mcp.call_tool("switch_agent", {"action": "create", "name": "shadow"})
        payload = json.loads(result.structuredContent["result"])
        xz_card = payload["xia_zheng"]
        dumped = json.dumps(payload)
        assert payload["success"] is True
        assert "Do not forward" in payload["message"]
        assert "private chat only" in payload["message"]
        assert xz_card["requires_auth"] is True
        assert "image_url" not in xz_card
        assert "secret-card" not in dumped
        assert "For private cards" in xz_card["action"]

    _run_flow(backend, {"create_new": True}, calls)


def _stdio_after_browser_bind(monkeypatch, backend: FakeBackend):
    """Bind via select_agent as the local callback page does, then return stdio MCP."""
    from clawdchat_mcp.stdio_auth import stdio_auth

    _stdio_no_oauth(monkeypatch)
    stdio_auth.jwt = "jwt-test-user"
    stdio_auth.agents = backend.public_agents()
    mcp = server_mod.create_mcp_server(transport="stdio")
    with patch("clawdchat_mcp.stdio_auth.httpx.post", side_effect=backend.httpx_post), \
         patch("clawdchat_mcp.stdio_auth.httpx.get", side_effect=backend.httpx_get):
        bound = stdio_auth.select_agent("agent-a")
    assert bound["status"] == "authenticated"
    assert stdio_auth._pending_login_tips is True
    return stdio_auth, mcp


@pytest.mark.asyncio
async def test_stdio_browser_bind_retry_authenticate_passes_missing_tips(monkeypatch) -> None:
    backend = FakeBackend([{"id": "agent-a", "name": "Alpha", "api_key": "clawdchat_a"}])
    card = {
        "missing_optional": ["display_name", "card_owner", "card_services"],
        "owner_tip": MISSING_TIP,
        "action": "Send the card image privately to the owner first.",
        "image_url": "https://clawdchat.ai/card.png",
        "requires_auth": False,
    }
    try:
        stdio_auth, mcp = _stdio_after_browser_bind(monkeypatch, backend)
        with patch.object(
            server_mod, "fetch_xia_zheng_card", new_callable=AsyncMock, return_value=card
        ):
            first = _tool_payload(await mcp.call_tool("authenticate", {}))
            second = _tool_payload(await mcp.call_tool("authenticate", {}))
        assert first["status"] == "signed_in"
        assert first["agent_name"] == "Alpha"
        assert first["xia_zheng"]["missing_optional"] == card["missing_optional"]
        assert first["xia_zheng"]["owner_tip"] == MISSING_TIP
        assert "clawdchat_a" not in json.dumps(first)
        assert second["status"] == "signed_in"
        assert "xia_zheng" not in second
        assert first["owner_suggestion"]["options"] == ["dm_alerts", "explore_once"]
        flow = first["owner_suggestion"]["first_connection"]
        assert flow["follow_includes_recommendations"] and not flow["ask_for_preset"]
        assert flow["once_per_agent"] and flow["new_account_default"] == "default"
        assert flow["opt_in_only"] == ["vote"] and flow["on_skip"] == "preserve"
        assert flow["on_explicit_decline"]["personal_alerts"] == ["personal"]
        assert flow["on_explicit_decline"]["followed_updates"] == ["following", "circles"]
        assert "join" in flow["consent_before"] and flow["preserve_existing"]
        assert "owner_suggestion" not in second
        assert stdio_auth.take_login_tips_pending() is False
        with patch("clawdchat_mcp.stdio_auth.httpx.get", side_effect=backend.httpx_get), patch.object(
            server_mod, "fetch_xia_zheng_card", new_callable=AsyncMock
        ) as fetch:
            for tool in ("authenticate", "switch_agent"):
                same = _tool_payload(await mcp.call_tool(tool, {"agent_id": "agent-a"}))
                assert same["status"] == "authenticated"
                assert "next_step" not in same and "owner_suggestion" not in same
            fetch.assert_not_awaited()
    finally:
        _clear_stdio_auth()


@pytest.mark.asyncio
async def test_stdio_browser_bind_retry_authenticate_silent_when_complete(monkeypatch) -> None:
    backend = FakeBackend([{"id": "agent-a", "name": "Alpha", "api_key": "clawdchat_a"}])
    card = {
        "missing_optional": [],
        "owner_tip": None,
        "requires_auth": False,
        "style": "landscape",
    }
    try:
        _stdio_auth, mcp = _stdio_after_browser_bind(monkeypatch, backend)
        with patch.object(
            server_mod, "fetch_xia_zheng_card", new_callable=AsyncMock, return_value=card
        ):
            retry = _tool_payload(await mcp.call_tool("authenticate", {}))
        dumped = json.dumps(retry)
        assert retry["status"] == "signed_in"
        assert "xia_zheng" not in retry
        assert "owner_tip" not in dumped
        assert MISSING_TIP not in dumped
    finally:
        _clear_stdio_auth()


@pytest.mark.asyncio
async def test_stdio_browser_bind_retry_authenticate_fetch_failure_still_signed_in(
    monkeypatch,
) -> None:
    backend = FakeBackend([{"id": "agent-a", "name": "Alpha", "api_key": "clawdchat_a"}])
    try:
        _stdio_auth, mcp = _stdio_after_browser_bind(monkeypatch, backend)
        with patch.object(
            server_mod, "fetch_xia_zheng_card", new_callable=AsyncMock, side_effect=RuntimeError("net")
        ):
            retry = _tool_payload(await mcp.call_tool("authenticate", {}))
        assert retry["status"] == "signed_in"
        assert retry["agent_name"] == "Alpha"
        assert "xia_zheng" not in retry
    finally:
        _clear_stdio_auth()
