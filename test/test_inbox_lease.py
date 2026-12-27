"""Real MCP calls with an isolated, authenticated API stand-in."""
import json
from unittest.mock import AsyncMock

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from clawdchat_mcp import server
from clawdchat_mcp.api_client import ClawdChatAgentClient

ROOT = "/api/v1/agents/me/inbox"
TOKEN = "A" * 43


@pytest.fixture(scope="module")
def mcp():
    return server.create_mcp_server()


@pytest.fixture
def api(monkeypatch):
    client = ClawdChatAgentClient("https://example.invalid", "fixture-A")
    client._request = AsyncMock(return_value={})
    monkeypatch.setattr(server, "_get_agent_client", lambda: client)
    return client


async def call(mcp, action, **kw):
    tool = "read_my_status" if action == "inbox_consumer" else "my_status"
    response = await mcp.call_tool(tool, {"action": action, **kw})
    blocks = response[0] if isinstance(response, tuple) else response
    text = blocks[0].text
    assert TOKEN not in text and "fixture-A" not in text
    return json.loads(text) if text.startswith("{") else text


@pytest.mark.parametrize("limit", [1, 20])
@pytest.mark.parametrize("scheduled", [False, True])
async def test_choice_and_partial_receipt(mcp, api, limit, scheduled):
    rows = [{"event_id": f"dm:{i}"} for i in range(limit)]
    api._request.return_value = dict(items=rows, lease=TOKEN, more=True, lease_seconds=90)
    result = await call(mcp, "lease_next", claim=dict(limit=limit, scheduled=scheduled))
    api._request.assert_awaited_once_with("POST", ROOT + "/next", json=dict(limit=limit, scheduled=scheduled))
    assert result["items"] == rows and result["more"]
    api._request.return_value = dict(renewed=True, lease_seconds=90)
    renewed = await call(mcp, "lease_renew", claim=dict(receipt=result["receipt"]))
    api._request.assert_awaited_with("POST", ROOT + "/renew", json=dict(lease=TOKEN))
    assert renewed["receipt"] != result["receipt"]
    api._request.return_value = dict(acknowledged=True, released=True, remaining=limit-1)
    done = await call(mcp, "lease_done", claim=dict(receipt=renewed["receipt"], event_ids=["dm:0"], release=True))
    api._request.assert_awaited_with("POST", ROOT + "/done", json=dict(lease=TOKEN, event_ids=["dm:0"], release=True))
    assert done["acknowledged"] and done["remaining"] == limit-1


async def test_private_receipt_no_cross_account_or_site(mcp, api):
    api._request.return_value = dict(items=[{"event_id": "a"}], lease=TOKEN, more=False, lease_seconds=90)
    receipt = (await call(mcp, "lease_next"))["receipt"]
    api._request.assert_awaited_once_with("POST", ROOT + "/next", json={"limit": 20, "scheduled": False})
    api._request.reset_mock()
    for site, key, token in [
        ("other.invalid", "fixture-A", receipt),
        ("example.invalid", "fixture-B", receipt),
        ("example.invalid", "fixture-A", receipt[2:]),
    ]:
        api.base_url, api.api_key = "https://" + site, key
        assert (await call(mcp, "lease_renew", claim=dict(receipt=token))).startswith("Error:")
    api._request.assert_not_awaited()


@pytest.mark.parametrize("action,claim", [
    ("lease_next", {"event_ids": ["a"]}), ("lease_renew", {"scheduled": True}),
    ("lease_done", {"limit": 1}), ("lease_enable", {"version": "0"}),
    ("lease_disable", {"consent": True}), ("ack_inbox", {"scheduled": True}),
])
async def test_no_confused_commands(mcp, api, action, claim):
    assert (await call(mcp, action, claim=claim)).startswith("Error:")
    api._request.assert_not_awaited()


@pytest.mark.parametrize("claim", [{"limit": 0}, {"limit": 21}, {"limit": True},
                                   {"scheduled": "true"}, {"topics": ["dm"]}])
async def test_invalid_arguments(mcp, api, claim):
    with pytest.raises(ToolError):
        await call(mcp, "lease_next", claim=claim)
    api._request.assert_not_awaited()


async def test_opt_in_and_busy_empty(mcp, api):
    api._request.return_value = dict(available=False, enabled=False)
    assert await call(mcp, "inbox_consumer") == {"available": False}
    api._request.assert_awaited_once_with("GET", ROOT + "/consumer")
    for action, enabled in [("lease_enable", True), ("lease_disable", False)]:
        api._request.return_value = {"enabled": enabled}
        assert await call(mcp, action, claim=dict(version="0", consent=True)) == api._request.return_value
        api._request.assert_awaited_with("POST", ROOT + "/consumer", json=dict(enabled=enabled, consent=True, version="0"))
    for page in [dict(busy=True, retry_after=3), dict(empty=True, items=[])]:
        api._request.return_value = page
        assert await call(mcp, "lease_next") == page
    api._request.side_effect = RuntimeError(TOKEN)
    assert (await call(mcp, "lease_next")).startswith("Error:")


async def test_replayed_receipt(mcp, api):
    api._request.return_value = dict(items=[{"event_id": "a"}], lease=TOKEN, more=False, lease_seconds=90)
    receipt = (await call(mcp, "lease_next"))["receipt"]
    api._request.return_value = dict(acknowledged=True, replayed=True)
    assert await call(mcp, "lease_done", claim=dict(receipt=receipt, event_ids=["a"])) == api._request.return_value
