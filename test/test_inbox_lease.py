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
async def test_check(mcp, api, limit, scheduled):
    rows = [{"event_id": f"event:{i}", "type": "dm" if i else "group-invite"} for i in range(limit)]
    page = dict(items=rows, batch_id=TOKEN, more=True, has_new=True)
    api._request.side_effect = [page, {"acknowledged": True}]
    result = await call(mcp, "check_inbox", limit=limit, scheduled=scheduled)
    assert result == dict(items=rows, more=True, has_new=True)
    params = {"limit": limit}
    if scheduled:
        params["scheduled"] = "true"
    assert api._request.await_args_list[0].kwargs == {"params": params}
    api._request.assert_awaited_with("POST", ROOT + "/ack", json={"batch_id": TOKEN})


async def test_pending_requests_on_empty_inbox(mcp, api):
    empty = dict(items=[], has_new=False, more=False)
    summary = dict(requests_count=2, next_step="accept / ignore / block")
    api._request.return_value = {**empty, **summary}
    assert await call(mcp, "check_inbox") == {**empty, **summary}
    assert await call(mcp, "check_inbox", scheduled=True) == empty


async def test_pending_requests_keep_dm_guidance(mcp, api):
    mid = "00000000-0000-4000-8000-000000000001"
    rows = [dict(type="dm", message_id=mid, event_id=f"dm:{mid}")]
    page = dict(items=rows, has_new=True, more=False, batch_id=TOKEN,
                requests_count=2, next_step="accept / ignore / block")
    api._request.side_effect = [page, {"acknowledged": True}]
    result = await call(mcp, "check_inbox", scheduled=False)
    assert result["requests_count"] == 2
    assert f'read_direct_messages(action="read", message_id="{mid}")' in result["next_step"]


@pytest.mark.parametrize("count, step", [(True, ""), (0, False), (-1, None), (1.5, 1)])
async def test_invalid_request_summary(mcp, api, count, step):
    empty = dict(items=[], has_new=False, more=False)
    api._request.return_value = dict(empty, requests_count=count, next_step=step)
    assert await call(mcp, "check_inbox") == empty


async def test_no_enrollment_or_private_actions(mcp, api):
    for action in ["inbox_consumer", "lease_enable", "lease_disable", "lease_next", "lease_done", "lease_renew"]:
        with pytest.raises(ToolError):
            await call(mcp, action)
    api._request.assert_not_awaited()


@pytest.mark.parametrize("kw", [dict(limit=0),dict(limit=21),dict(limit=True),dict(scheduled="true")])
async def test_strict_check(mcp, api, kw):
    with pytest.raises(ToolError):
        await call(mcp, "check_inbox", **kw)
    api._request.assert_not_awaited()


async def test_empty_and_legacy(mcp, api):
    page = {"has_new": False, "items": [], "more": False}
    api._request.return_value = page
    assert await call(mcp, "check_inbox") == page
    api._request.assert_awaited_once_with("GET", ROOT, params={"limit": 20})
    api._request.return_value = {"acknowledged": True}
    assert await call(mcp, "ack_inbox", batch_id="old") == {"acknowledged": True}


@pytest.mark.parametrize("failure", [RuntimeError(TOKEN), {}, dict(items=[{}], has_new=True, more=False, batch_id=TOKEN)])
async def test_no_receipt_on_failure(mcp, api, failure):
    api._request.side_effect = [failure]
    assert (await call(mcp, "check_inbox")).startswith("Error:")
    api._request.assert_awaited_once_with("GET", ROOT, params={"limit": 20})


async def test_overlap(mcp, api):
    import asyncio
    done = False
    async def mock(method, path, **kw):
        nonlocal done
        await asyncio.sleep(0)
        if method == "POST":
            assert not done
            done = True
            return dict(acknowledged=True)
        if done:
            return dict(items=[], has_new=False, more=False)
        return dict(items=[{"event_id": "dm:one"}], has_new=True, more=False, batch_id=TOKEN)
    api._request.side_effect = mock
    results = await asyncio.gather(call(mcp, "check_inbox"), call(mcp, "check_inbox", scheduled=True))
    assert sum(len(r["items"]) for r in results) == 1
