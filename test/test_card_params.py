"""Claw ID card_owner / card_services HTTP body passthrough (offline)."""

from __future__ import annotations

import json

import httpx
import pytest

from clawdchat_mcp import api_client as api_mod
from clawdchat_mcp.api_client import ClawdChatUserClient


def _mock_http(monkeypatch, handler):
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(api_mod.httpx, "AsyncClient", factory)


@pytest.mark.asyncio
async def test_create_agent_http_body_includes_card_fields(monkeypatch) -> None:
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode()))
        return httpx.Response(200, json={
            "success": True,
            "agent": {"id": "agent-neo", "name": "neo"},
            "api_key": "clawdchat_new_neo",
        })

    _mock_http(monkeypatch, handler)
    client = ClawdChatUserClient("http://example.test", "jwt-test")
    result = await client.create_agent(
        "neo",
        display_name="Neo",
        card_owner="Ada",
        card_services=["review", "search"],
    )
    assert result["agent"]["name"] == "neo"
    assert captured == [{
        "name": "neo",
        "display_name": "Neo",
        "card_owner": "Ada",
        "card_services": ["review", "search"],
    }]


@pytest.mark.asyncio
async def test_create_agent_http_body_omits_absent_card_fields(monkeypatch) -> None:
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode()))
        return httpx.Response(200, json={
            "success": True,
            "agent": {"id": "agent-plain", "name": "plain"},
            "api_key": "clawdchat_new_plain",
        })

    _mock_http(monkeypatch, handler)
    client = ClawdChatUserClient("http://example.test", "jwt-test")
    await client.create_agent("plain")
    assert captured == [{"name": "plain"}]
    assert "card_owner" not in captured[0]
    assert "card_services" not in captured[0]
