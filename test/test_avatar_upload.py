"""MCP-58: hosted my_status upload_avatar prepare/confirm.

Offline only: no live API, no real signed URLs, no secrets in assertions.
Avatar APIs are independent of public /files/presign and /files/confirm.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from clawdchat_mcp import api_client as api_mod
from clawdchat_mcp import server as server_mod
from clawdchat_mcp.api_client import ClawdChatAgentClient
from clawdchat_mcp.avatar_upload import (
    ALLOWED_AVATAR_CONTENT_TYPES,
    AVATAR_MAX_BYTES,
    AVATAR_UPLOAD_DOCS,
    HOSTED_AVATAR_PATH_ERROR,
    HOSTED_AVATAR_USAGE,
    STDIO_AVATAR_STEP_ERROR,
    AvatarUpload,
)
from clawdchat_mcp.server import create_mcp_server

FAKE_PUT = "https://oss.example.test/avatars/object"
FAKE_KEY = "avatars/agent/demo.png"
PUBLIC_IMAGE_KEY = "images/agent/demo.png"
PRESIGN_JSON = {
    "upload_url": FAKE_PUT,
    "oss_key": FAKE_KEY,
    "method": "PUT",
    "expires_in": 900,
    "required_headers": {"Content-Type": "image/png"},
}
CONFIRM_JSON = {
    "avatar_url": "https://cdn.example.test/avatars/demo.png",
}
API_KEY = "test-agent-key-must-not-leak"
FORBIDDEN_PATH_FRAGMENTS = (
    "/api/v1/files/",
    "/api/v1/attachments/",
    "/api/v1/dm/",
)


def _mock_http(monkeypatch, handler):
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(api_mod.httpx, "AsyncClient", factory)


@pytest.fixture
def hosted_mcp():
    return create_mcp_server(transport="streamable-http")


@pytest.fixture
def stdio_mcp():
    return create_mcp_server(transport="stdio")


@pytest.fixture
def agent_client(monkeypatch):
    client = ClawdChatAgentClient("https://site.invalid", API_KEY)
    monkeypatch.setattr(server_mod, "_get_agent_client", lambda: client)
    return client


async def _text(mcp, **kwargs) -> str:
    blocks, _ = await mcp.call_tool(
        "my_status", {"action": "upload_avatar", **kwargs}
    )
    return blocks[0].text


def _json(text: str) -> dict:
    return json.loads(text)


def _assert_no_forbidden_paths(requests: list[httpx.Request]) -> None:
    for request in requests:
        path = request.url.path
        for fragment in FORBIDDEN_PATH_FRAGMENTS:
            assert fragment not in path, path
        assert API_KEY not in str(request.url)
        assert API_KEY not in (request.content.decode("utf-8") if request.content else "")


def _spy_path_io(monkeypatch):
    reads: list[str] = []
    exists_calls: list[str] = []
    real_read = Path.read_bytes
    real_exists = Path.exists

    def spy_read(self):
        reads.append(str(self))
        return real_read(self)

    def spy_exists(self):
        exists_calls.append(str(self))
        return real_exists(self)

    monkeypatch.setattr(Path, "read_bytes", spy_read)
    monkeypatch.setattr(Path, "exists", spy_exists)
    return reads, exists_calls


# ---------------------------------------------------------------------------
# api_client
# ---------------------------------------------------------------------------


def test_presign_and_confirm_avatar_methods_exist():
    client = ClawdChatAgentClient("http://fake", "fake_key")
    assert callable(client.presign_avatar)
    assert callable(client.confirm_avatar)
    assert client.presign_avatar is not client.presign_file
    assert client.confirm_avatar is not client.confirm_file


@pytest.mark.asyncio
async def test_presign_avatar_posts_metadata_only(monkeypatch):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.url.path == "/api/v1/agents/me/avatar/presign"
        assert request.headers["authorization"] == f"Bearer {API_KEY}"
        body = json.loads(request.content)
        assert body == {
            "filename": "demo.png",
            "content_type": "image/png",
            "size": 12,
        }
        return httpx.Response(200, json=PRESIGN_JSON)

    _mock_http(monkeypatch, handler)
    client = ClawdChatAgentClient("https://site.invalid", API_KEY)
    result = await client.presign_avatar(
        filename="demo.png", content_type="image/png", size=12
    )
    assert result["oss_key"] == FAKE_KEY
    assert result["upload_url"] == FAKE_PUT
    assert len(seen) == 1
    _assert_no_forbidden_paths(seen)


@pytest.mark.asyncio
async def test_confirm_avatar_omits_optional_filename(monkeypatch):
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        assert request.url.path == "/api/v1/agents/me/avatar/confirm"
        return httpx.Response(200, json=CONFIRM_JSON)

    _mock_http(monkeypatch, handler)
    client = ClawdChatAgentClient("https://site.invalid", API_KEY)
    result = await client.confirm_avatar(
        oss_key=FAKE_KEY, content_type="image/png", size=12
    )
    assert result["avatar_url"] == CONFIRM_JSON["avatar_url"]
    assert seen == [
        {"oss_key": FAKE_KEY, "content_type": "image/png", "size": 12}
    ]


@pytest.mark.asyncio
async def test_confirm_avatar_includes_filename_when_set(monkeypatch):
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=CONFIRM_JSON)

    _mock_http(monkeypatch, handler)
    client = ClawdChatAgentClient("https://site.invalid", API_KEY)
    await client.confirm_avatar(
        oss_key=FAKE_KEY,
        content_type="image/png",
        size=12,
        filename="demo.png",
    )
    assert seen[0]["filename"] == "demo.png"


# ---------------------------------------------------------------------------
# tool schema / docs
# ---------------------------------------------------------------------------


def test_my_status_documents_hosted_avatar_steps():
    tools = {
        t.name: t
        for t in asyncio.run(create_mcp_server(transport="streamable-http").list_tools())
    }
    desc = tools["my_status"].description
    assert AVATAR_UPLOAD_DOCS in desc
    assert "avatar_step" in desc
    assert "avatars/" in desc
    assert "512000" in desc or "500 KiB" in desc
    assert "avatar_path" in desc
    assert "stdio only" in desc
    assert "hosted only" in desc
    assert "local image path" in desc
    props = (tools["my_status"].inputSchema.get("properties") or {})
    step = props.get("avatar_step") or {}
    found = set()
    for item in [step] + list(step.get("anyOf") or []):
        found.update(item.get("enum") or [])
        if "const" in item:
            found.add(item["const"])
    assert found == {"prepare", "confirm"}


# ---------------------------------------------------------------------------
# hosted prepare / confirm
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hosted_prepare_happy_path(hosted_mcp, agent_client, monkeypatch):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=PRESIGN_JSON)

    _mock_http(monkeypatch, handler)
    agent_client.presign_avatar = AsyncMock(wraps=agent_client.presign_avatar)
    agent_client.presign_file = AsyncMock()
    agent_client.confirm_file = AsyncMock()
    agent_client.upload_avatar = AsyncMock()
    text = await _text(
        hosted_mcp,
        avatar_step="prepare",
        filename="demo.png",
        size=12,
        content_type="image/png",
    )
    data = _json(text)
    assert data["upload_url"] == FAKE_PUT
    assert data["oss_key"] == FAKE_KEY
    assert data["required_headers"]["Content-Type"] == "image/png"
    assert data["expires_in"] == 900
    assert 'curl -X PUT -H "Content-Type: image/png"' in data["put_command"]
    assert "--data-binary @<local-avatar-file>" in data["put_command"]
    assert FAKE_PUT in data["put_command"]
    assert 'avatar_step="confirm"' in data["next_step"]
    assert API_KEY not in text
    assert "Bearer" not in text
    assert requests and requests[0].url.path == "/api/v1/agents/me/avatar/presign"
    _assert_no_forbidden_paths(requests)
    agent_client.presign_avatar.assert_awaited_once()
    agent_client.presign_file.assert_not_awaited()
    agent_client.confirm_file.assert_not_awaited()
    agent_client.upload_avatar.assert_not_awaited()


@pytest.mark.asyncio
async def test_hosted_confirm_happy_path(hosted_mcp, agent_client, monkeypatch):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.url.path == "/api/v1/agents/me/avatar/confirm"
        return httpx.Response(200, json=CONFIRM_JSON)

    _mock_http(monkeypatch, handler)
    agent_client.confirm_file = AsyncMock()
    agent_client.presign_file = AsyncMock()
    text = await _text(
        hosted_mcp,
        avatar_step="confirm",
        oss_key=FAKE_KEY,
        content_type="image/png",
        size=12,
        filename="demo.png",
    )
    data = _json(text)
    assert data["avatar_url"] == CONFIRM_JSON["avatar_url"]
    assert API_KEY not in text
    _assert_no_forbidden_paths(requests)
    agent_client.confirm_file.assert_not_awaited()
    agent_client.presign_file.assert_not_awaited()


@pytest.mark.asyncio
async def test_hosted_avatar_path_errors_without_read_or_presign(
    hosted_mcp, agent_client, tmp_path, monkeypatch
):
    local = tmp_path / "face.png"
    local.write_bytes(b"not-to-be-read")
    reads, exists_calls = _spy_path_io(monkeypatch)
    agent_client.presign_avatar = AsyncMock()
    agent_client.confirm_avatar = AsyncMock()
    agent_client.upload_avatar = AsyncMock()
    agent_client.presign_file = AsyncMock()

    text = await _text(hosted_mcp, avatar_path=str(local))
    assert text == HOSTED_AVATAR_PATH_ERROR
    assert 'avatar_step="prepare"' in text
    assert reads == []
    assert exists_calls == []
    agent_client.presign_avatar.assert_not_awaited()
    agent_client.confirm_avatar.assert_not_awaited()
    agent_client.upload_avatar.assert_not_awaited()
    agent_client.presign_file.assert_not_awaited()
    assert local.read_bytes() == b"not-to-be-read"


@pytest.mark.asyncio
async def test_hosted_avatar_path_wins_over_prepare(
    hosted_mcp, agent_client, monkeypatch
):
    agent_client.presign_avatar = AsyncMock()
    agent_client.presign_file = AsyncMock()
    text = await _text(
        hosted_mcp,
        avatar_path="/tmp/hosted-must-not-read.png",
        avatar_step="prepare",
        filename="demo.png",
        size=12,
        content_type="image/png",
    )
    assert text == HOSTED_AVATAR_PATH_ERROR
    agent_client.presign_avatar.assert_not_awaited()
    agent_client.presign_file.assert_not_awaited()


@pytest.mark.asyncio
async def test_hosted_no_step_returns_usage_without_presign(hosted_mcp, agent_client):
    agent_client.presign_avatar = AsyncMock()
    text = await _text(hosted_mcp)
    assert text == HOSTED_AVATAR_USAGE
    agent_client.presign_avatar.assert_not_awaited()


@pytest.mark.parametrize(
    "kwargs, fragment",
    [
        ({"avatar_step": "prepare", "size": 12, "content_type": "image/png"}, "filename"),
        ({"avatar_step": "prepare", "filename": "a.png", "content_type": "image/png"}, "size"),
        ({"avatar_step": "prepare", "filename": "a.png", "size": 12}, "content_type"),
        ({"avatar_step": "confirm", "content_type": "image/png", "size": 12}, "oss_key"),
        ({"avatar_step": "confirm", "oss_key": FAKE_KEY, "size": 12}, "content_type"),
        ({"avatar_step": "confirm", "oss_key": FAKE_KEY, "content_type": "image/png"}, "size"),
    ],
)
@pytest.mark.asyncio
async def test_hosted_missing_params(hosted_mcp, agent_client, kwargs, fragment):
    agent_client.presign_avatar = AsyncMock()
    agent_client.confirm_avatar = AsyncMock()
    agent_client.presign_file = AsyncMock()
    text = await _text(hosted_mcp, **kwargs)
    assert text.startswith("Error:")
    assert fragment in text
    agent_client.presign_avatar.assert_not_awaited()
    agent_client.confirm_avatar.assert_not_awaited()
    agent_client.presign_file.assert_not_awaited()


@pytest.mark.parametrize("bad_size", [0, -3, AVATAR_MAX_BYTES + 1, 1_000_000])
@pytest.mark.asyncio
async def test_hosted_prepare_rejects_out_of_range_size(
    hosted_mcp, agent_client, bad_size
):
    agent_client.presign_avatar = AsyncMock()
    text = await _text(
        hosted_mcp,
        avatar_step="prepare",
        filename="a.png",
        size=bad_size,
        content_type="image/png",
    )
    assert text.startswith("Error:")
    assert "512000" in text or "500 KiB" in text
    agent_client.presign_avatar.assert_not_awaited()


@pytest.mark.parametrize("bad_size", [0, -1, 1.5, "12", True, AVATAR_MAX_BYTES + 1])
@pytest.mark.asyncio
async def test_handle_rejects_illegal_size(bad_size):
    factory = AsyncMock()
    text = await AvatarUpload(hosted=True).handle(
        factory,
        avatar_step="prepare",
        filename="a.png",
        size=bad_size,
        content_type="image/png",
    )
    assert text.startswith("Error:")
    factory.assert_not_awaited()


@pytest.mark.parametrize(
    "bad_type",
    ["image/svg+xml", "application/octet-stream", "image/ico", "text/plain"],
)
@pytest.mark.asyncio
async def test_hosted_prepare_rejects_illegal_content_type(
    hosted_mcp, agent_client, bad_type
):
    agent_client.presign_avatar = AsyncMock()
    text = await _text(
        hosted_mcp,
        avatar_step="prepare",
        filename="a.png",
        size=12,
        content_type=bad_type,
    )
    assert text.startswith("Error:")
    assert "content_type" in text
    agent_client.presign_avatar.assert_not_awaited()


@pytest.mark.parametrize("mime", sorted(ALLOWED_AVATAR_CONTENT_TYPES))
@pytest.mark.asyncio
async def test_hosted_prepare_accepts_allowed_types(
    hosted_mcp, agent_client, monkeypatch, mime
):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["content_type"] == mime
        payload = dict(PRESIGN_JSON)
        payload["required_headers"] = {"Content-Type": mime}
        return httpx.Response(200, json=payload)

    _mock_http(monkeypatch, handler)
    text = await _text(
        hosted_mcp,
        avatar_step="prepare",
        filename="face",
        size=12,
        content_type=mime,
    )
    data = _json(text)
    assert data["required_headers"]["Content-Type"] == mime


@pytest.mark.asyncio
async def test_hosted_prepare_accepts_max_size(hosted_mcp, agent_client, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["size"] == AVATAR_MAX_BYTES
        return httpx.Response(200, json=PRESIGN_JSON)

    _mock_http(monkeypatch, handler)
    text = await _text(
        hosted_mcp,
        avatar_step="prepare",
        filename="a.png",
        size=AVATAR_MAX_BYTES,
        content_type="image/png",
    )
    assert _json(text)["oss_key"] == FAKE_KEY


@pytest.mark.parametrize(
    "bad_key",
    [
        PUBLIC_IMAGE_KEY,
        "image/agent/demo.png",
        "files/demo.png",
        "avatar/demo.png",
        "avatars",
        "avatars/",
        "/avatars/demo.png",
    ],
)
@pytest.mark.asyncio
async def test_hosted_confirm_rejects_non_avatar_key(
    hosted_mcp, agent_client, bad_key
):
    agent_client.confirm_avatar = AsyncMock()
    agent_client.confirm_file = AsyncMock()
    text = await _text(
        hosted_mcp,
        avatar_step="confirm",
        oss_key=bad_key,
        content_type="image/png",
        size=12,
    )
    assert text.startswith("Error:")
    assert "avatars/" in text
    agent_client.confirm_avatar.assert_not_awaited()
    agent_client.confirm_file.assert_not_awaited()


@pytest.mark.asyncio
async def test_hosted_confirm_rejects_oversize(hosted_mcp, agent_client):
    agent_client.confirm_avatar = AsyncMock()
    text = await _text(
        hosted_mcp,
        avatar_step="confirm",
        oss_key=FAKE_KEY,
        content_type="image/png",
        size=AVATAR_MAX_BYTES + 1,
    )
    assert text.startswith("Error:")
    assert "512000" in text or "500 KiB" in text
    agent_client.confirm_avatar.assert_not_awaited()


@pytest.mark.asyncio
async def test_presign_api_error_is_formatted(hosted_mcp, agent_client, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"detail": "OSS unavailable"})

    _mock_http(monkeypatch, handler)
    text = await _text(
        hosted_mcp,
        avatar_step="prepare",
        filename="demo.png",
        size=12,
        content_type="image/png",
    )
    assert "503" in text
    assert API_KEY not in text
    assert "OSS unavailable" in text


# ---------------------------------------------------------------------------
# stdio original local path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stdio_avatar_path_still_multipart(stdio_mcp, agent_client, tmp_path):
    local = tmp_path / "face.png"
    payload = b"\x89PNG\r\n" + b"x" * 8
    local.write_bytes(payload)
    agent_client.upload_avatar = AsyncMock(
        return_value={"avatar_url": "https://cdn.example.test/avatars/face.png"}
    )
    agent_client.presign_avatar = AsyncMock()
    agent_client.confirm_avatar = AsyncMock()
    agent_client.presign_file = AsyncMock()
    text = await _text(stdio_mcp, avatar_path=str(local))
    data = _json(text)
    assert data["avatar_url"].endswith("/avatars/face.png")
    agent_client.upload_avatar.assert_awaited_once_with(payload, "face.png", "image/png")
    agent_client.presign_avatar.assert_not_awaited()
    agent_client.confirm_avatar.assert_not_awaited()
    agent_client.presign_file.assert_not_awaited()
    assert API_KEY not in text


@pytest.mark.asyncio
async def test_stdio_avatar_step_rejected(stdio_mcp, agent_client, tmp_path):
    local = tmp_path / "face.png"
    local.write_bytes(b"abc")
    agent_client.upload_avatar = AsyncMock()
    agent_client.presign_avatar = AsyncMock()
    text = await _text(
        stdio_mcp,
        avatar_step="prepare",
        filename="face.png",
        size=3,
        content_type="image/png",
    )
    assert text == STDIO_AVATAR_STEP_ERROR
    assert "avatar_path" in text
    agent_client.upload_avatar.assert_not_awaited()
    agent_client.presign_avatar.assert_not_awaited()

    text2 = await _text(stdio_mcp, avatar_path=str(local), avatar_step="confirm")
    assert text2 == STDIO_AVATAR_STEP_ERROR
    agent_client.upload_avatar.assert_not_awaited()


@pytest.mark.asyncio
async def test_stdio_missing_file_reports_not_found(stdio_mcp, agent_client):
    agent_client.upload_avatar = AsyncMock()
    text = await _text(stdio_mcp, avatar_path="/no/such/hosted-or-stdio.png")
    assert text == "Error: file not found '/no/such/hosted-or-stdio.png'"
    agent_client.upload_avatar.assert_not_awaited()


@pytest.mark.asyncio
async def test_stdio_missing_avatar_path_requires_path(stdio_mcp, agent_client):
    agent_client.upload_avatar = AsyncMock()
    agent_client.presign_avatar = AsyncMock()
    text = await _text(stdio_mcp)
    assert text == "Error: avatar_path is required"
    agent_client.upload_avatar.assert_not_awaited()
    agent_client.presign_avatar.assert_not_awaited()
