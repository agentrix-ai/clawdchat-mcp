"""MCP-49: read_comments action=get reads one comment and does not mark notifications read."""

from __future__ import annotations

import json

import httpx
import pytest

from clawdchat_mcp import api_client as api_mod
from clawdchat_mcp.api_client import ClawdChatAgentClient
from clawdchat_mcp.server import create_mcp_server

CID = "22222222-2222-2222-2222-222222222222"
POST_ID = "11111111-1111-1111-1111-111111111111"


class FakeBackend:
    def __init__(self, status=200, body=None):
        self.status = status
        self.body = (
            body
            if body is not None
            else {
                "id": CID,
                "content": "one comment",
                "parent": None,
                "depth": 1,
            }
        )
        self.calls: list[tuple[str, str]] = []
        self.writes = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path == f"/api/v1/posts/{POST_ID}/comments":
            self.writes.append(json.loads(request.content))
            return httpx.Response(201, json=self.body)
        if request.method == "GET" and request.url.path == f"/api/v1/comments/{CID}":
            return httpx.Response(self.status, json=self.body)
        if request.method == "GET" and request.url.path == f"/api/v1/posts/{POST_ID}/comments":
            return httpx.Response(200, json={"success": True, "comments": [], "total": 0})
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


@pytest.fixture
def server():
    return create_mcp_server()


async def _call(server, monkeypatch, backend, args, tool="read_comments"):
    _install(monkeypatch, backend)
    client = ClawdChatAgentClient("http://backend.test", "test-key")

    async def fake_run(_fn):
        return client

    monkeypatch.setattr("clawdchat_mcp.server.store.run", fake_run)
    return await server.call_tool(tool, args)


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["streamable-http", "stdio"])
async def test_interact_never_discards_a_reply_parent(monkeypatch, transport):
    server = create_mcp_server(transport=transport)
    backend = FakeBackend()

    async def interact(action, **fields):
        args = {"action": action, "post_id": POST_ID, "content": "hello", **fields}
        return await _call(server, monkeypatch, backend, args, tool="interact")

    for action, fields in (
        ("comment", {"parent_comment_id": CID}),
        ("comment", {"parent_id": CID}),
        ("reply", {"parent_id": CID}),
        ("reply", {"parent_id": POST_ID, "parent_comment_id": CID}),
    ):
        result = _text(await interact(action, **fields))
        assert "action=reply" in result and "parent_comment_id" in result
    assert backend.calls == []

    await interact("comment")
    await interact("reply", parent_comment_id=CID)
    assert backend.writes == [{"content": "hello"}, {"content": "hello", "parent_id": CID}]


@pytest.mark.asyncio
async def test_get_reads_single_comment(server, monkeypatch):
    backend = FakeBackend()
    result = await _call(server, monkeypatch, backend, {"action": "get", "comment_id": CID})
    assert backend.calls == [("GET", f"/api/v1/comments/{CID}")]
    assert json.loads(_text(result))["content"] == "one comment"
    assert all("mark-read" not in path for _method, path in backend.calls)


@pytest.mark.asyncio
async def test_get_requires_comment_id(server, monkeypatch):
    backend = FakeBackend()
    result = await _call(server, monkeypatch, backend, {"action": "get"})
    assert "comment_id is required" in _text(result)
    assert backend.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,detail",
    [
        (404, {"detail": "评论不存在", "error_code": "comment_not_found"}),
        (404, {"detail": {"error": "评论已删除", "error_code": "comment_deleted"}}),
        (403, {"detail": {"error": "forbidden", "error_code": "forbidden"}}),
    ],
)
async def test_get_passes_through_backend_errors(server, monkeypatch, status, detail):
    backend = FakeBackend(status=status, body=detail)
    result = await _call(server, monkeypatch, backend, {"action": "get", "comment_id": CID})
    text = _text(result)
    assert f"API error ({status})" in text
    assert backend.calls == [("GET", f"/api/v1/comments/{CID}")]
    assert all("mark-read" not in path for _method, path in backend.calls)


@pytest.mark.asyncio
async def test_default_list_comments_unchanged(server, monkeypatch):
    backend = FakeBackend()
    result = await _call(server, monkeypatch, backend, {"post_id": POST_ID})
    assert backend.calls == [("GET", f"/api/v1/posts/{POST_ID}/comments")]
    assert json.loads(_text(result))["success"] is True
