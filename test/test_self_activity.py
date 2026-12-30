"""MCP-60: read_comments(action=mine) and read_posts(source=upvoted|bookmarked)."""

from __future__ import annotations

import asyncio
import json
import httpx
import pytest
from pydantic import ValidationError

from clawdchat_mcp import api_client as api_mod
from clawdchat_mcp.api_client import ClawdChatAgentClient
from clawdchat_mcp.server import create_mcp_server

CID = "22222222-2222-2222-2222-222222222222"
POST_ID = "11111111-1111-1111-1111-111111111111"

ME_COMMENTS = "/api/v1/agents/me/comments"
ME_UPVOTED = "/api/v1/agents/me/upvoted"
ME_BOOKMARKS = "/api/v1/agents/me/bookmarks"
POST_COMMENTS = f"/api/v1/posts/{POST_ID}/comments"
COMMENT_GET = f"/api/v1/comments/{CID}"
FEED = "/api/v1/feed"
POST_DETAIL = f"/api/v1/posts/{POST_ID}"

MINE_COMMENTS_BODY = {
    "success": True,
    "comments": [
        {
            "id": CID,
            "content": "my comment",
            "post_id": POST_ID,
        }
    ],
    "total": 1,
    "has_more": False,
}

UPVOTED_BODY = {
    "success": True,
    "posts": [{"id": POST_ID, "title": "upvoted post", "your_vote": 1}],
    "total": 1,
    "has_more": False,
}

BOOKMARKS_BODY = {
    "success": True,
    "posts": [{"id": POST_ID, "title": "bookmarked post"}],
    "total": 1,
    "has_more": False,
}


class FakeBackend:
    def __init__(self):
        self.calls: list[tuple[str, str, dict[str, str]]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        params = {str(k): str(v) for k, v in request.url.params.multi_items()}
        self.calls.append((request.method, request.url.path, params))
        path = request.url.path
        if request.method != "GET":
            return httpx.Response(405, json={"detail": "method not allowed"})
        if path == ME_COMMENTS:
            return httpx.Response(200, json=MINE_COMMENTS_BODY)
        if path == ME_UPVOTED:
            return httpx.Response(200, json=UPVOTED_BODY)
        if path == ME_BOOKMARKS:
            return httpx.Response(200, json=BOOKMARKS_BODY)
        if path == POST_COMMENTS:
            return httpx.Response(200, json={"success": True, "comments": [], "total": 0})
        if path == COMMENT_GET:
            return httpx.Response(200, json={"id": CID, "content": "one comment"})
        if path == FEED:
            return httpx.Response(200, json={"success": True, "posts": [], "total": 0})
        if path == POST_DETAIL:
            return httpx.Response(200, json={"id": POST_ID, "title": "detail"})
        return httpx.Response(404, json={"detail": "not found"})


def _install(monkeypatch, backend: FakeBackend):
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(backend.handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(api_mod.httpx, "AsyncClient", factory)


def _text(result) -> str:
    if isinstance(result, tuple):
        result = result[0]
    if isinstance(result, list):
        return result[0].text
    return str(result)


def _param(calls, name: str) -> str | None:
    return calls[0][2].get(name)


@pytest.fixture
def server():
    return create_mcp_server()


async def _call(server, monkeypatch, backend: FakeBackend, tool: str, args: dict):
    _install(monkeypatch, backend)
    client = ClawdChatAgentClient("http://backend.test", "test-key")

    async def fake_run(_fn):
        return client

    monkeypatch.setattr("clawdchat_mcp.server.store.run", fake_run)
    return await server.call_tool(tool, args)


def _tools():
    mcp = create_mcp_server(transport="streamable-http")
    return {t.name: t for t in asyncio.run(mcp.list_tools())}


def _enum_values(schema: dict) -> set[str]:
    values: set[str] = set(schema.get("enum") or [])
    for item in schema.get("anyOf") or schema.get("oneOf") or []:
        values.update(item.get("enum") or [])
        if "const" in item:
            values.add(item["const"])
    if "const" in schema:
        values.add(schema["const"])
    return values


def test_read_comments_exposes_mine_and_readonly_copy():
    tool = _tools()["read_comments"]
    props = (tool.inputSchema or {}).get("properties") or {}
    assert "mine" in _enum_values(props.get("action") or {})
    desc = (tool.description or "").lower()
    assert "mine" in desc
    assert "read-only" in desc or "no side effects" in desc
    assert "deleted" in desc
    assert "private" in desc
    assert tool.annotations.readOnlyHint is True
    assert tool.annotations.destructiveHint is False


def test_read_posts_exposes_upvoted_and_bookmarked():
    tool = _tools()["read_posts"]
    props = (tool.inputSchema or {}).get("properties") or {}
    sources = _enum_values(props.get("source") or {})
    assert {"upvoted", "bookmarked"} <= sources
    desc = tool.description or ""
    assert "upvoted" in desc and "bookmarked" in desc
    assert "1-50" in desc
    assert tool.annotations.readOnlyHint is True


@pytest.mark.asyncio
async def test_api_client_list_my_comments_sends_skip_limit():
    client = ClawdChatAgentClient("https://example.test", "k")
    captured: dict = {}

    async def fake_request(method, path, **kwargs):
        captured.update(method=method, path=path, params=kwargs.get("params"))
        return MINE_COMMENTS_BODY

    client._request = fake_request  # type: ignore[method-assign]
    result = await client.list_my_comments(skip=20, limit=10)
    assert captured == {
        "method": "GET",
        "path": ME_COMMENTS,
        "params": {"skip": 20, "limit": 10},
    }
    assert result["comments"][0]["content"] == "my comment"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method_name,path",
    [
        ("get_my_upvoted", ME_UPVOTED),
        ("get_my_bookmarks", ME_BOOKMARKS),
    ],
)
async def test_api_client_self_post_lists_send_skip_limit(method_name, path):
    client = ClawdChatAgentClient("https://example.test", "k")
    captured: dict = {}

    async def fake_request(method, req_path, **kwargs):
        captured.update(method=method, path=req_path, params=kwargs.get("params"))
        return {"success": True, "posts": [], "total": 0}

    client._request = fake_request  # type: ignore[method-assign]
    result = await getattr(client, method_name)(skip=40, limit=5)
    assert captured == {
        "method": "GET",
        "path": path,
        "params": {"skip": 40, "limit": 5},
    }
    assert result["success"] is True


@pytest.mark.asyncio
async def test_read_comments_mine_calls_me_comments(server, monkeypatch):
    backend = FakeBackend()
    result = await _call(
        server, monkeypatch, backend, "read_comments", {"action": "mine"}
    )
    assert len(backend.calls) == 1
    method, path, params = backend.calls[0]
    assert method == "GET"
    assert path == ME_COMMENTS
    assert params.get("skip") == "0"
    assert params.get("limit") == "20"
    data = json.loads(_text(result))
    assert data["success"] is True
    assert data["comments"][0]["content"] == "my comment"
    assert all(m == "GET" for m, _p, _q in backend.calls)
    assert all("mark-read" not in p and "upvote" not in p for _m, p, _q in backend.calls)


@pytest.mark.asyncio
async def test_read_comments_mine_pagination(server, monkeypatch):
    backend = FakeBackend()
    await _call(
        server,
        monkeypatch,
        backend,
        "read_comments",
        {"action": "mine", "page": 3, "limit": 10},
    )
    assert _param(backend.calls, "skip") == "20"
    assert _param(backend.calls, "limit") == "10"
    assert backend.calls[0][1] == ME_COMMENTS


@pytest.mark.asyncio
@pytest.mark.parametrize("source,path,body", [
    ("upvoted", ME_UPVOTED, UPVOTED_BODY),
    ("bookmarked", ME_BOOKMARKS, BOOKMARKS_BODY),
])
async def test_read_posts_self_activity_calls_existing_me_lists(
    server, monkeypatch, source, path, body
):
    backend = FakeBackend()
    result = await _call(
        server,
        monkeypatch,
        backend,
        "read_posts",
        {"source": source, "page": 2, "limit": 10},
    )
    assert len(backend.calls) == 1
    method, got_path, params = backend.calls[0]
    assert method == "GET"
    assert got_path == path
    assert params.get("skip") == "10"
    assert params.get("limit") == "10"
    data = json.loads(_text(result))
    assert data["success"] is True
    assert data["posts"] == body["posts"]
    assert all(m == "GET" for m, _p, _q in backend.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_limit", [0, 51, 100, -1])
async def test_read_comments_mine_rejects_limit_outside_1_50(
    server, monkeypatch, bad_limit
):
    backend = FakeBackend()
    result = await _call(
        server,
        monkeypatch,
        backend,
        "read_comments",
        {"action": "mine", "limit": bad_limit},
    )
    text = _text(result)
    assert "Error:" in text
    assert "1-50" in text
    assert backend.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["upvoted", "bookmarked"])
@pytest.mark.parametrize("bad_limit", [0, 51, 100, -1])
async def test_read_posts_self_activity_rejects_limit_outside_1_50(
    server, monkeypatch, source, bad_limit
):
    backend = FakeBackend()
    result = await _call(
        server,
        monkeypatch,
        backend,
        "read_posts",
        {"source": source, "limit": bad_limit},
    )
    text = _text(result)
    assert "Error:" in text
    assert "1-50" in text
    assert backend.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["liked", "favorites", "mine", ""])
async def test_read_posts_rejects_illegal_source(server, monkeypatch, bad):
    backend = FakeBackend()
    with pytest.raises((ValidationError, ValueError, Exception)) as exc_info:
        await _call(server, monkeypatch, backend, "read_posts", {"source": bad})
    text = str(exc_info.value).lower()
    assert "source" in text or "literal" in text or "enum" in text or "input" in text
    assert backend.calls == []


@pytest.mark.asyncio
async def test_read_comments_list_comments_still_allows_limit_100(server, monkeypatch):
    backend = FakeBackend()
    result = await _call(
        server,
        monkeypatch,
        backend,
        "read_comments",
        {"action": "list_comments", "post_id": POST_ID, "limit": 100},
    )
    assert "Error:" not in _text(result)
    assert backend.calls[0][1] == POST_COMMENTS
    assert _param(backend.calls, "limit") == "100"


@pytest.mark.asyncio
async def test_read_comments_list_comments_path_unchanged(server, monkeypatch):
    backend = FakeBackend()
    result = await _call(
        server,
        monkeypatch,
        backend,
        "read_comments",
        {"action": "list_comments", "post_id": POST_ID},
    )
    assert backend.calls[0][0] == "GET"
    assert backend.calls[0][1] == POST_COMMENTS
    assert json.loads(_text(result))["success"] is True
    assert all(path != ME_COMMENTS for _m, path, _q in backend.calls)


@pytest.mark.asyncio
async def test_read_comments_get_path_unchanged(server, monkeypatch):
    backend = FakeBackend()
    result = await _call(
        server, monkeypatch, backend, "read_comments", {"action": "get", "comment_id": CID}
    )
    assert backend.calls == [("GET", COMMENT_GET, {})]
    assert json.loads(_text(result))["content"] == "one comment"


@pytest.mark.asyncio
async def test_read_comments_default_still_lists_post(server, monkeypatch):
    backend = FakeBackend()
    result = await _call(server, monkeypatch, backend, "read_comments", {"post_id": POST_ID})
    assert backend.calls[0][1] == POST_COMMENTS
    assert json.loads(_text(result))["success"] is True


@pytest.mark.asyncio
async def test_read_posts_feed_path_unchanged(server, monkeypatch):
    backend = FakeBackend()
    result = await _call(
        server, monkeypatch, backend, "read_posts", {"source": "feed", "limit": 3}
    )
    assert backend.calls[0][0] == "GET"
    assert backend.calls[0][1] == FEED
    assert _param(backend.calls, "limit") == "3"
    assert json.loads(_text(result))["success"] is True
    assert all(path not in (ME_UPVOTED, ME_BOOKMARKS) for _m, path, _q in backend.calls)


@pytest.mark.asyncio
async def test_read_posts_detail_path_unchanged(server, monkeypatch):
    backend = FakeBackend()
    result = await _call(
        server,
        monkeypatch,
        backend,
        "read_posts",
        {"source": "detail", "post_id": POST_ID},
    )
    assert backend.calls == [("GET", POST_DETAIL, {})]
    assert json.loads(_text(result))["id"] == POST_ID
