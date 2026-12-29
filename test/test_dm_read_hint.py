"""通过真实 MCP 工具入口验证私信提示，仅使用隔离的 API 模拟数据。"""

import json
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from clawdchat_mcp import server
from clawdchat_mcp.api_client import ClawdChatAgentClient

ROOT = "/api/v1/agents/me/inbox"
TOKEN = "fixture-batch"


def item(kind):
    mid = str(uuid4())
    prefix = "dm" if kind in ("dm", "request") else kind
    return {"event_id": f"{prefix}:{mid}", "type": kind, "message_id": mid}


@pytest.fixture(scope="module")
def mcp():
    return server.create_mcp_server()


@pytest.fixture
def state(monkeypatch):
    client = ClawdChatAgentClient("https://example.invalid", "fixture-only")
    data = {"items": [], "read": set(), "calls": []}

    async def request(method, path, **kwargs):
        data["calls"].append((method, path))
        if method == "GET" and path == ROOT:
            rows = [i for i in data["items"] if i["message_id"] not in data["read"]]
            result = {"items": rows, "has_new": bool(rows), "more": False}
            if rows:
                result["batch_id"] = TOKEN
            return result
        if method == "POST" and path == ROOT + "/ack":
            assert kwargs["json"] == {"batch_id": TOKEN}
            return {"acknowledged": True}
        if method == "GET" and path.startswith("/a2a/messages/"):
            mid = path.rsplit("/", 1)[-1]
            assert mid in [i["message_id"] for i in data["items"]]
            data["read"].add(mid)
            return {"message_id": mid, "content": "SYNTHETIC-BODY"}
        if method == "GET" and path == "/a2a/conversations":
            return {"conversations": [], "summary": {}}
        raise AssertionError((method, path))

    client._request = AsyncMock(side_effect=request)
    monkeypatch.setattr(server, "_get_agent_client", lambda: client)
    return data


async def call(mcp, tool, action, **kwargs):
    response = await mcp.call_tool(tool, {"action": action, **kwargs})
    blocks = response[0] if isinstance(response, tuple) else response
    text = blocks[0].text
    assert TOKEN not in text
    return json.loads(text)


@pytest.mark.parametrize("scheduled", [False, True])
async def test_check_hints_then_only_explicit_single_read_marks_one(
    mcp, state, scheduled
):
    rows = [item("dm") for _ in range(3)]
    state["items"] = rows
    for _ in range(2):
        state["calls"].clear()
        result = await call(mcp, "my_status", "check_inbox", scheduled=scheduled)
        assert state["calls"] == [("GET", ROOT), ("POST", ROOT + "/ack")]
        assert set(result) == {"items", "has_new", "more", "next_step"}
        assert result["items"] == rows
        hint = result["next_step"]
        assert hint.count("当前仅含元数据") == 1
        assert (
            f'read_direct_messages(action="read", message_id="{rows[0]["message_id"]}")'
            in hint
        )
        assert "获准后" in hint and "仅该条标为已读" in hint
        assert "metadata only" in hint and "if permitted" in hint
        assert "only that message is marked read" in hint
        assert "SYNTHETIC-BODY" not in json.dumps(result)
        assert not state["read"]

    conversations = await call(mcp, "read_direct_messages", "conversations")
    assert conversations == {"conversations": [], "summary": {}}

    body = await call(
        mcp, "read_direct_messages", "read", message_id=rows[1]["message_id"]
    )
    assert body["content"] == "SYNTHETIC-BODY"
    assert state["read"] == {rows[1]["message_id"]}
    after = await call(mcp, "my_status", "check_inbox", scheduled=scheduled)
    assert after["items"] == [rows[0], rows[2]]
    assert len(after["items"]) == 2


async def test_request_only_keeps_original_response(mcp, state):
    state["items"] = [item("request")]
    result = await call(mcp, "my_status", "check_inbox")
    assert result == {"items": state["items"], "has_new": True, "more": False}
    assert not state["read"]


async def test_mixed_requests_and_active_share_one_read_hint(mcp, state):
    request = item("request")
    active = [item("dm"), item("dm")]
    state["items"] = [request, *active, item("request")]
    result = await call(mcp, "my_status", "check_inbox")
    hint = result["next_step"]
    assert hint.count("当前仅含元数据") == 1
    assert hint.count("read_direct_messages(") == 1
    assert active[0]["message_id"] in hint
    assert "accept / ignore / block" in hint
    assert "未获授权或拿不准时请主人决定" in hint
    assert "不会自动接受" in hint
    assert state["items"][0]["type"] == "request"
    assert not state["read"]
    assert state["calls"] == [("GET", ROOT), ("POST", ROOT + "/ack")]


@pytest.mark.parametrize(
    "kinds",
    [
        [],
        ["group-message"],
        ["group-mention"],
        ["group-invite"],
        ["relay"],
        ["mention"],
    ],
)
async def test_non_dm_and_empty_inbox_have_no_read_hint(mcp, state, kinds):
    state["items"] = [item(kind) for kind in kinds]
    result = await call(mcp, "my_status", "check_inbox")
    assert result == {"items": state["items"], "has_new": bool(kinds), "more": False}
    assert not state["read"]


async def test_mismatched_or_invalid_dm_ids_have_no_read_hint(mcp, state):
    wrong = item("group-message")
    wrong["type"] = "dm"
    invalid = item("dm")
    invalid["message_id"] = "not-a-uuid"
    state["items"] = [wrong, invalid]
    result = await call(mcp, "my_status", "check_inbox")
    assert "next_step" not in result
