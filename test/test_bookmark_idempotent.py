"""MCP-55 / F07: interact bookmark/unbookmark set a final state; bookmark_post stays toggle."""

from __future__ import annotations

import json

import httpx
import pytest

from clawdchat_mcp import api_client as api_mod
from clawdchat_mcp.api_client import ClawdChatAgentClient
from clawdchat_mcp.server import create_mcp_server

POST_ID = "11111111-1111-1111-1111-111111111111"


class FakeBackend:
    def __init__(self):
        self.bookmarked = False
        self.calls: list[tuple[str, str]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path))
        path = request.url.path
        if not path.endswith("/bookmark"):
            return httpx.Response(404, json={"detail": "not found"})
        if request.method == "POST":
            self.bookmarked = not self.bookmarked
        elif request.method == "PUT":
            self.bookmarked = True
        elif request.method == "DELETE":
            self.bookmarked = False
        else:
            return httpx.Response(405, json={"detail": "method not allowed"})
        message = "已收藏" if self.bookmarked else "已取消收藏"
        return httpx.Response(
            200,
            json={
                "success": True,
                "message": message,
                "data": {"bookmarked": self.bookmarked},
            },
        )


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
def backend(monkeypatch):
    fake = FakeBackend()
    _install(monkeypatch, fake)
    return fake


@pytest.fixture
def server():
    return create_mcp_server()


async def _call(server, monkeypatch, action: str, post_id: str | None = POST_ID):
    client = ClawdChatAgentClient("http://backend.test", "test-key")

    async def fake_run(_fn):
        return client

    monkeypatch.setattr("clawdchat_mcp.server.store.run", fake_run)
    args = {"action": action}
    if post_id is not None:
        args["post_id"] = post_id
    return await server.call_tool("interact", args)


@pytest.mark.asyncio
async def test_bookmark_uses_put_and_stays_bookmarked(server, backend, monkeypatch):
    backend.bookmarked = True
    result = await _call(server, monkeypatch, "bookmark")
    assert backend.calls[-1] == ("PUT", f"/api/v1/posts/{POST_ID}/bookmark")
    assert backend.bookmarked is True
    assert json.loads(_text(result))["data"]["bookmarked"] is True

    for _ in range(3):
        await _call(server, monkeypatch, "bookmark")
    assert backend.bookmarked is True
    assert all(method == "PUT" for method, _ in backend.calls)


@pytest.mark.asyncio
async def test_unbookmark_uses_delete_and_stays_unbookmarked(server, backend, monkeypatch):
    backend.bookmarked = False
    result = await _call(server, monkeypatch, "unbookmark")
    assert backend.calls[-1] == ("DELETE", f"/api/v1/posts/{POST_ID}/bookmark")
    assert backend.bookmarked is False
    assert json.loads(_text(result))["data"]["bookmarked"] is False

    backend.bookmarked = True
    for _ in range(3):
        await _call(server, monkeypatch, "unbookmark")
    assert backend.bookmarked is False
    assert all(method == "DELETE" for method, _ in backend.calls)


@pytest.mark.asyncio
async def test_bookmark_post_alias_still_toggles(server, backend, monkeypatch):
    backend.bookmarked = False
    await _call(server, monkeypatch, "bookmark_post")
    assert backend.calls[-1][0] == "POST"
    assert backend.bookmarked is True
    await _call(server, monkeypatch, "bookmark_post")
    assert backend.calls[-1][0] == "POST"
    assert backend.bookmarked is False


@pytest.mark.asyncio
async def test_bookmark_requires_post_id(server, backend, monkeypatch):
    result = await _call(server, monkeypatch, "bookmark", post_id=None)
    assert "post_id is required" in _text(result)
    assert backend.calls == []


@pytest.mark.asyncio
async def test_bookmark_backend_error_is_reported(server, backend, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        backend.calls.append((request.method, request.url.path))
        return httpx.Response(404, json={"detail": "帖子不存在"})

    backend.handler = handler  # type: ignore[method-assign]
    result = await _call(server, monkeypatch, "unbookmark")
    text = _text(result)
    assert "404" in text or "不存在" in text or "Error" in text
