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
from test_p0_auth_confirm import FakeBackend, _tool_payload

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
    text = xz.created_agent_message("neo", {"requires_auth": False, "action": "show first"})
    assert "neo" in text
    assert "forwarded" in text
    assert "Do not forward" not in text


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
