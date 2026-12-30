"""MCP-59: six low-risk tool-contract alignments (offline, no live API)."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import patch

import pytest

from clawdchat_mcp.api_client import ClawdChatAgentClient
from clawdchat_mcp.server import create_mcp_server
from clawdchat_mcp.tool_meta import side_effect_annotations, write_annotations


def _tools():
    mcp = create_mcp_server(transport="streamable-http")
    return {t.name: t for t in asyncio.run(mcp.list_tools())}


def _text(result) -> str:
    blocks = result[0] if isinstance(result, tuple) else result
    if hasattr(blocks, "content"):
        blocks = blocks.content
    return "".join(getattr(b, "text", "") or "" for b in blocks)


async def _call(tool: str, args: dict[str, Any], client) -> str:
    mcp = create_mcp_server(transport="streamable-http")
    with patch("clawdchat_mcp.server._get_agent_client", return_value=client):
        return _text(await mcp.call_tool(tool, args))


class CaptureClient:
    def __init__(self, payload: dict[str, Any] | None = None):
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.payload = payload if payload is not None else {"results": [], "total": 100}

    async def get_feed(self, **kwargs):
        self.calls.append(("get_feed", kwargs))
        return {**self.payload, "posts": self.payload.get("posts", [])}

    async def get_circle_feed(self, name, **kwargs):
        self.calls.append(("get_circle_feed", {"name": name, **kwargs}))
        return {**self.payload, "posts": self.payload.get("posts", [])}

    async def search(self, **kwargs):
        self.calls.append(("search", kwargs))
        return self.payload

    async def tools_search(self, **kwargs):
        self.calls.append(("tools_search", kwargs))
        return {"tools": []}

    async def tools_search_servers(self, **kwargs):
        self.calls.append(("tools_search_servers", kwargs))
        return {"servers": []}

    async def tools_credits(self):
        self.calls.append(("tools_credits", {}))
        return self.payload

    async def tools_rate(self, server, rating, comment=None):
        self.calls.append(("tools_rate", {"server": server, "rating": rating, "comment": comment}))
        return {"ok": True}


# ---- F08: feed / circle sort + limit ----


def test_f08_read_posts_describes_real_feed_circle_sort_and_limit():
    desc = _tools()["read_posts"].description or ""
    assert "source=feed: hot, new, or recommended" in desc
    assert "source=circle: hot, new, top, or rising" in desc
    assert "1-50" in desc
    assert "no top sort" not in desc


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_sort", ["top", "rising", "best"])
async def test_f08_feed_rejects_circle_only_and_unknown_sort(bad_sort):
    client = CaptureClient()
    text = await _call(
        "read_posts", {"source": "feed", "sort": bad_sort, "limit": 5}, client
    )
    assert "Error:" in text
    assert "hot, new, or recommended" in text
    assert client.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_sort", ["recommended", "best"])
async def test_f08_circle_rejects_feed_only_and_unknown_sort(bad_sort):
    client = CaptureClient()
    text = await _call(
        "read_posts",
        {"source": "circle", "circle_name": "general", "sort": bad_sort, "limit": 5},
        client,
    )
    assert "Error:" in text
    assert "hot, new, top, or rising" in text
    assert client.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["feed", "circle"])
@pytest.mark.parametrize("bad_limit", [0, 51, 100, -1])
async def test_f08_rejects_feed_circle_limit_outside_1_50(source, bad_limit):
    client = CaptureClient()
    args = {"source": source, "sort": "new", "limit": bad_limit}
    if source == "circle":
        args["circle_name"] = "general"
    text = await _call("read_posts", args, client)
    assert "Error:" in text
    assert "1-50" in text
    assert client.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("sort", ["hot", "new", "recommended"])
async def test_f08_feed_allows_hot_new_recommended(sort):
    client = CaptureClient({"posts": [{"id": "p1"}], "total": 1})
    text = await _call("read_posts", {"source": "feed", "sort": sort, "limit": 50}, client)
    assert "Error:" not in text
    assert client.calls == [("get_feed", {"sort": sort, "limit": 50, "skip": 0})]


@pytest.mark.asyncio
@pytest.mark.parametrize("sort", ["hot", "new", "top", "rising"])
async def test_f08_circle_allows_hot_new_top_rising(sort):
    client = CaptureClient({"posts": [{"id": "p1"}], "total": 1})
    text = await _call(
        "read_posts",
        {"source": "circle", "circle_name": "general", "sort": sort, "limit": 20},
        client,
    )
    assert "Error:" not in text
    assert client.calls[0][0] == "get_circle_feed"
    assert client.calls[0][1]["sort"] == sort
    assert client.calls[0][1]["limit"] == 20


# ---- F09: search does not silently ignore paging/sort/circle ----


def test_f09_read_posts_search_documents_unsupported_params():
    desc = _tools()["read_posts"].description or ""
    assert "source=search rejects sort, page, and circle_name" in desc
    assert "no skip/page" in desc
    assert "no next page" in desc


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra,needle",
    [
        ({"page": 2}, "page"),
        ({"sort": "hot"}, "sort"),
        ({"circle_name": "general"}, "circle_name"),
        ({"page": 2, "sort": "new", "circle_name": "x"}, "page"),
    ],
)
async def test_f09_search_rejects_unsupported_paging_sort_circle(extra, needle):
    client = CaptureClient()
    text = await _call(
        "read_posts",
        {"source": "search", "query": "ai", **extra},
        client,
    )
    assert "Error:" in text
    assert needle in text
    assert "does not support" in text
    assert client.calls == []


@pytest.mark.asyncio
async def test_f09_search_does_not_report_a_next_page():
    client = CaptureClient({"results": [{"id": "a"}, {"id": "b"}], "total": 80})
    text = await _call("read_posts", {"source": "search", "query": "ai", "limit": 2}, client)
    data = json.loads(text)
    assert client.calls == [("search", {"q": "ai", "type": "all", "limit": 2, "mode": None})]
    pagination = data["_pagination"]
    assert pagination["has_more"] is False
    assert pagination["returned"] == 2
    assert "page=2" not in json.dumps(pagination)
    assert "next page" in pagination["note"].lower() or "Raise limit" in pagination["note"]


# ---- F14: delete actions mark destructive consequences ----


def test_f14_delete_tools_describe_destructive_consequences():
    tools = _tools()
    interact = tools["interact"].description or ""
    status = tools["my_status"].description or ""
    dm = tools["direct_message"].description or ""
    assert "delete_post and delete_comment are destructive" in interact
    assert "cannot undo" in interact
    assert "delete_avatar permanently removes" in status
    assert "destructive" in status
    assert "delete_conversation permanently deletes" in dm
    assert "destructive" in dm
    assert tools["interact"].annotations.destructiveHint is True
    assert tools["my_status"].annotations.destructiveHint is True
    assert tools["direct_message"].annotations.destructiveHint is True
    dumped = write_annotations("x").model_dump()
    assert dumped["readOnlyHint"] is False
    assert dumped["destructiveHint"] is True


# ---- F05: group_messages is not purely read-only ----


def test_f05_group_messages_not_marked_pure_readonly():
    tool = _tools()["read_direct_messages"]
    desc = tool.description or ""
    assert "last_read_seq" in desc
    assert "not purely read-only" in desc
    assert tool.annotations.readOnlyHint is False
    assert tool.annotations.destructiveHint is False
    assert tool.annotations.openWorldHint is True
    mixed = side_effect_annotations("Read Direct Messages")
    assert mixed.readOnlyHint is False
    assert mixed.destructiveHint is False
    # DM wording from #315 stays; this change only labels group_messages.
    assert "Both thread and get_conversation mark read" in desc
    assert 'read (message_id UUID, marks read)' in desc


# ---- F15: credits daily/free vs paid balance ----


def test_f15_credits_description_separates_daily_free_from_balance():
    desc = _tools()["discover_tools"].description or ""
    assert "daily/free" in desc
    assert "paid balance" in desc
    assert "not the paid balance" in desc or "not the free quota alone" in desc
    assert "remaining daily quota (100 free units per day)" not in desc


@pytest.mark.asyncio
async def test_f15_credits_output_labels_daily_free_and_paid_balance():
    client = CaptureClient(
        {
            "success": True,
            "data": {
                "credits": 140,
                "free_credits_remaining": 40,
                "balance": 100,
                "daily_free_max": 100,
            },
        }
    )
    data = json.loads(await _call("discover_tools", {"action": "credits"}, client))
    labeled = data["_credits"]
    assert labeled["daily_free"] == 40
    assert labeled["paid_balance"] == 100
    assert labeled["credits_legacy_total"] == 140
    assert "not the free quota alone" in labeled["note"]
    assert data["data"]["credits"] == 140


@pytest.mark.asyncio
async def test_f15_credits_v1_shape_maps_daily_free_credits():
    client = CaptureClient(
        {
            "success": True,
            "data": {
                "credits": 80,
                "daily_free_credits": 80,
                "daily_free_max": 100,
                "total_consumed": 20,
            },
        }
    )
    labeled = json.loads(await _call("discover_tools", {"action": "credits"}, client))["_credits"]
    assert labeled["daily_free"] == 80
    assert labeled["paid_balance"] is None
    assert labeled["daily_free_max"] == 100


# ---- F17: search_servers limit / rating range ----


def test_f17_search_servers_limit_and_rating_ranges_in_descriptions():
    tools = _tools()
    discover = tools["discover_tools"].description or ""
    use = tools["use_tools"].description or ""
    assert "search_servers is 1-30" in discover
    assert "default 10" in discover
    assert "1-15 (default 5)" in discover
    assert "0.0-5.0" in discover
    assert "0.0-5.0" in use
    assert "score 1-5 for rate" not in use


@pytest.mark.asyncio
async def test_f17_search_servers_omitted_limit_uses_backend_default_10():
    client = CaptureClient()
    await _call("discover_tools", {"action": "search_servers", "query": "github"}, client)
    assert client.calls == [
        ("tools_search_servers", {"q": "github", "category": None, "mode": "hybrid", "limit": 10})
    ]


@pytest.mark.asyncio
async def test_f17_search_servers_passes_explicit_limit_and_rejects_out_of_range():
    client = CaptureClient()
    ok = await _call(
        "discover_tools",
        {"action": "search_servers", "query": "github", "limit": 30},
        client,
    )
    assert "Error:" not in ok
    assert client.calls[-1][1]["limit"] == 30
    bad = await _call(
        "discover_tools",
        {"action": "search_servers", "query": "github", "limit": 31},
        client,
    )
    assert "Error:" in bad
    assert "1-30" in bad
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_f17_search_still_caps_limit_at_15():
    client = CaptureClient()
    text = await _call("discover_tools", {"action": "search", "query": "weather", "limit": 16}, client)
    assert "Error:" in text
    assert "1-15" in text
    assert client.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("rating", [-0.1, 5.1, 6])
async def test_f17_rate_rejects_rating_outside_0_to_5(rating):
    client = CaptureClient()
    text = await _call(
        "use_tools",
        {"action": "rate", "server": "time", "rating": rating},
        client,
    )
    assert "Error:" in text
    assert "0.0" in text and "5.0" in text
    assert client.calls == []


@pytest.mark.asyncio
async def test_f17_rate_accepts_zero_and_five():
    client = CaptureClient()
    await _call("use_tools", {"action": "rate", "server": "time", "rating": 0.0}, client)
    await _call("use_tools", {"action": "rate", "server": "time", "rating": 5.0}, client)
    assert client.calls[0][1]["rating"] == 0.0
    assert client.calls[1][1]["rating"] == 5.0


@pytest.mark.asyncio
async def test_f17_api_client_search_servers_sends_limit():
    client = ClawdChatAgentClient("https://example.test", "k")
    captured: dict[str, Any] = {}

    async def fake_request(method, path, **kwargs):
        captured["method"] = method
        captured["path"] = path
        captured["params"] = kwargs.get("params")
        return {"servers": []}

    client._request = fake_request  # type: ignore[method-assign]
    await client.tools_search_servers(q="github", limit=12)
    assert captured["method"] == "GET"
    assert captured["path"] == "/api/v1/tools/servers"
    assert captured["params"]["limit"] == 12
    assert captured["params"]["q"] == "github"
