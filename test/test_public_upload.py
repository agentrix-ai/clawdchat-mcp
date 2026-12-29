"""MCP-53: hosted upload_file prepare/confirm and F03 size/type copy.

Offline only: no live API, no real signed URLs, no secrets in assertions.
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
from clawdchat_mcp.public_upload import (
    F03_SIZE_LIMITS_MB,
    F03_TYPES,
    HOSTED_FILE_PATH_ERROR,
    HOSTED_USAGE,
    STDIO_ACTION_ERROR,
    UPLOAD_LIMITS_TEXT,
    PublicFileUpload,
)
from clawdchat_mcp.server import create_mcp_server
from clawdchat_mcp.tool_meta import DIRECT_MESSAGE_TITLE

FAKE_PUT = "https://oss.example.test/object"
FAKE_KEY = "image/agent/demo.png"
PRESIGN_JSON = {
    "upload_url": FAKE_PUT,
    "oss_key": FAKE_KEY,
    "method": "PUT",
    "expires_in": 900,
    "required_headers": {"Content-Type": "image/png"},
}
CONFIRM_JSON = {
    "success": True,
    "url": "https://clawdchat.example.test/f/demo.png",
    "filename": "demo.png",
    "size": 12,
    "content_type": "image/png",
    "file_type": "image",
    "markdown": "![demo](https://clawdchat.example.test/f/demo.png)",
}
API_KEY = "test-agent-key"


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
    blocks, _ = await mcp.call_tool("upload_file", kwargs)
    return blocks[0].text


def _json(text: str) -> dict:
    return json.loads(text)


# ---------------------------------------------------------------------------
# F03 contract copy
# ---------------------------------------------------------------------------


def test_f03_constants_match_backend_caps():
    assert F03_SIZE_LIMITS_MB == {
        "image": 10,
        "audio": 30,
        "video": 100,
        "pdf": 100,
        "office": 50,
        "text": 5,
        "zip": 100,
    }
    assert F03_TYPES["image"][-1] == "ico"
    assert "pdf" in F03_TYPES["pdf"]
    assert "docx" in F03_TYPES["office"] and "odp" in F03_TYPES["office"]
    assert "json" in F03_TYPES["text"]
    assert F03_TYPES["zip"] == ("zip",)


@pytest.mark.parametrize("transport", ["streamable-http", "stdio"])
def test_upload_file_description_matches_f03(transport):
    tools = {t.name: t for t in asyncio.run(create_mcp_server(transport=transport).list_tools())}
    desc = tools["upload_file"].description
    assert UPLOAD_LIMITS_TEXT in desc
    assert "ico" in desc
    assert "max 10MB" in desc
    assert "max 30MB" in desc
    assert "max 200MB" not in desc
    assert "image (jpeg/png/gif/webp, max 5MB)" not in desc
    assert "audio (mp3/wav/ogg/flac/aac/m4a, max 50MB)" not in desc
    assert DIRECT_MESSAGE_TITLE in desc
    assert "Never use" in desc and "private DM" in desc
    enum = (tools["upload_file"].inputSchema.get("properties") or {}).get("action") or {}
    variants = [enum] + list(enum.get("anyOf") or [])
    found = set()
    for item in variants:
        found.update(item.get("enum") or [])
        if "const" in item:
            found.add(item["const"])
    assert found == {"prepare", "confirm"}


@pytest.mark.parametrize(
    "path",
    [Path("README.md"), Path("readme/README_zh.md"), Path("readme/README_ja.md")],
)
def test_readme_f03_limits(path):
    text = path.read_text(encoding="utf-8")
    assert "10MB" in text and "30MB" in text
    assert "ico" in text
    assert "action=prepare" in text and "action=confirm" in text
    assert "200MB" not in text


# ---------------------------------------------------------------------------
# api_client presign / confirm
# ---------------------------------------------------------------------------


def test_presign_and_confirm_methods_exist():
    client = ClawdChatAgentClient("http://fake", "fake_key")
    assert callable(client.presign_file)
    assert callable(client.confirm_file)


@pytest.mark.asyncio
async def test_presign_file_posts_metadata_only(monkeypatch):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.url.path == "/api/v1/files/presign"
        assert request.headers["authorization"] == f"Bearer {API_KEY}"
        body = json.loads(request.content)
        assert body == {"filename": "demo.png", "size": 12, "content_type": "image/png"}
        return httpx.Response(200, json=PRESIGN_JSON)

    _mock_http(monkeypatch, handler)
    client = ClawdChatAgentClient("https://site.invalid", API_KEY)
    result = await client.presign_file(filename="demo.png", size=12, content_type="image/png")
    assert result["oss_key"] == FAKE_KEY
    assert result["upload_url"] == FAKE_PUT
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_confirm_file_omits_optional_filename(monkeypatch):
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        assert request.url.path == "/api/v1/files/confirm"
        return httpx.Response(200, json=CONFIRM_JSON)

    _mock_http(monkeypatch, handler)
    client = ClawdChatAgentClient("https://site.invalid", API_KEY)
    result = await client.confirm_file(oss_key=FAKE_KEY, content_type="image/png", size=12)
    assert result["url"] == CONFIRM_JSON["url"]
    assert seen == [{"oss_key": FAKE_KEY, "content_type": "image/png", "size": 12}]


@pytest.mark.asyncio
async def test_confirm_file_includes_filename_when_set(monkeypatch):
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=CONFIRM_JSON)

    _mock_http(monkeypatch, handler)
    client = ClawdChatAgentClient("https://site.invalid", API_KEY)
    await client.confirm_file(
        oss_key=FAKE_KEY, content_type="image/png", size=12, filename="demo.png"
    )
    assert seen[0]["filename"] == "demo.png"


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
    agent_client.presign_file = AsyncMock(wraps=agent_client.presign_file)
    text = await _text(
        hosted_mcp,
        action="prepare",
        filename="demo.png",
        size=12,
        content_type="image/png",
    )
    data = _json(text)
    assert data["upload_url"] == FAKE_PUT
    assert data["oss_key"] == FAKE_KEY
    assert data["required_headers"]["Content-Type"] == "image/png"
    assert data["expires_in"] == 900
    assert f'curl -X PUT -H "Content-Type: image/png"' in data["put_command"]
    assert "--data-binary @<local-file>" in data["put_command"]
    assert FAKE_PUT in data["put_command"]
    assert 'action="confirm"' in data["next_step"]
    assert API_KEY not in text
    assert "Bearer" not in text
    assert requests and requests[0].url.path == "/api/v1/files/presign"
    agent_client.presign_file.assert_awaited_once()


@pytest.mark.asyncio
async def test_hosted_confirm_happy_path(hosted_mcp, agent_client, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/files/confirm"
        return httpx.Response(200, json=CONFIRM_JSON)

    _mock_http(monkeypatch, handler)
    text = await _text(
        hosted_mcp,
        action="confirm",
        oss_key=FAKE_KEY,
        content_type="image/png",
        size=12,
        filename="demo.png",
    )
    data = _json(text)
    assert data["url"] == CONFIRM_JSON["url"]
    assert data["markdown"] == CONFIRM_JSON["markdown"]
    assert API_KEY not in text


@pytest.mark.asyncio
async def test_hosted_file_path_errors_without_read_or_presign(
    hosted_mcp, agent_client, tmp_path, monkeypatch
):
    local = tmp_path / "photo.png"
    local.write_bytes(b"not-to-be-read")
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
    agent_client.presign_file = AsyncMock()
    agent_client.confirm_file = AsyncMock()
    agent_client.upload_file = AsyncMock()

    text = await _text(hosted_mcp, file_path=str(local))
    assert text == HOSTED_FILE_PATH_ERROR
    assert "action=\"prepare\"" in text
    assert reads == []
    assert exists_calls == []
    agent_client.presign_file.assert_not_awaited()
    agent_client.confirm_file.assert_not_awaited()
    agent_client.upload_file.assert_not_awaited()
    assert local.read_bytes() == b"not-to-be-read"


@pytest.mark.asyncio
async def test_hosted_file_path_wins_over_prepare(
    hosted_mcp, agent_client, monkeypatch
):
    agent_client.presign_file = AsyncMock()
    text = await _text(
        hosted_mcp,
        file_path="/tmp/hosted-must-not-read.png",
        action="prepare",
        filename="demo.png",
        size=12,
        content_type="image/png",
    )
    assert text == HOSTED_FILE_PATH_ERROR
    agent_client.presign_file.assert_not_awaited()


@pytest.mark.asyncio
async def test_hosted_no_params_returns_usage_without_presign(hosted_mcp, agent_client):
    agent_client.presign_file = AsyncMock()
    text = await _text(hosted_mcp)
    assert text == HOSTED_USAGE
    agent_client.presign_file.assert_not_awaited()


@pytest.mark.parametrize(
    "kwargs, fragment",
    [
        ({"action": "prepare", "size": 12, "content_type": "image/png"}, "filename"),
        ({"action": "prepare", "filename": "a.png", "content_type": "image/png"}, "size"),
        ({"action": "prepare", "filename": "a.png", "size": 12}, "content_type"),
        ({"action": "confirm", "content_type": "image/png", "size": 12}, "oss_key"),
        ({"action": "confirm", "oss_key": FAKE_KEY, "size": 12}, "content_type"),
        ({"action": "confirm", "oss_key": FAKE_KEY, "content_type": "image/png"}, "size"),
    ],
)
@pytest.mark.asyncio
async def test_hosted_missing_params(hosted_mcp, agent_client, kwargs, fragment):
    agent_client.presign_file = AsyncMock()
    agent_client.confirm_file = AsyncMock()
    text = await _text(hosted_mcp, **kwargs)
    assert text.startswith("Error:")
    assert fragment in text
    agent_client.presign_file.assert_not_awaited()
    agent_client.confirm_file.assert_not_awaited()


@pytest.mark.parametrize("bad_size", [0, -3])
@pytest.mark.asyncio
async def test_hosted_prepare_rejects_non_positive_size(hosted_mcp, agent_client, bad_size):
    agent_client.presign_file = AsyncMock()
    text = await _text(
        hosted_mcp,
        action="prepare",
        filename="a.png",
        size=bad_size,
        content_type="image/png",
    )
    assert "positive integer" in text
    agent_client.presign_file.assert_not_awaited()


@pytest.mark.parametrize("bad_size", [0, -1, 1.5, "12", True])
@pytest.mark.asyncio
async def test_hosted_handle_rejects_illegal_size(bad_size):
    factory = AsyncMock()
    text = await PublicFileUpload(hosted=True).handle(
        factory,
        action="prepare",
        filename="a.png",
        size=bad_size,
        content_type="image/png",
    )
    assert "positive integer" in text
    factory.assert_not_awaited()


# ---------------------------------------------------------------------------
# stdio original behaviour
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stdio_file_path_still_multipart(stdio_mcp, agent_client, tmp_path):
    local = tmp_path / "pic.png"
    payload = b"\x89PNG\r\n" + b"x" * 8
    local.write_bytes(payload)
    agent_client.upload_file = AsyncMock(return_value={"url": "https://clawdchat.example.test/f/pic.png"})
    agent_client.presign_file = AsyncMock()
    text = await _text(stdio_mcp, file_path=str(local))
    data = _json(text)
    assert data["url"].endswith("/f/pic.png")
    agent_client.upload_file.assert_awaited_once_with(payload, "pic.png", "image/png")
    agent_client.presign_file.assert_not_awaited()


@pytest.mark.asyncio
async def test_stdio_action_rejected(stdio_mcp, agent_client, tmp_path):
    local = tmp_path / "pic.png"
    local.write_bytes(b"abc")
    agent_client.upload_file = AsyncMock()
    agent_client.presign_file = AsyncMock()
    text = await _text(
        stdio_mcp,
        action="prepare",
        filename="pic.png",
        size=3,
        content_type="image/png",
    )
    assert text == STDIO_ACTION_ERROR
    agent_client.upload_file.assert_not_awaited()
    agent_client.presign_file.assert_not_awaited()

    text2 = await _text(stdio_mcp, file_path=str(local), action="confirm")
    assert text2 == STDIO_ACTION_ERROR
    agent_client.upload_file.assert_not_awaited()


@pytest.mark.asyncio
async def test_stdio_missing_file_reports_not_found(stdio_mcp, agent_client):
    agent_client.upload_file = AsyncMock()
    text = await _text(stdio_mcp, file_path="/no/such/hosted-or-stdio.png")
    assert text == "Error: file not found '/no/such/hosted-or-stdio.png'"
    agent_client.upload_file.assert_not_awaited()


@pytest.mark.asyncio
async def test_presign_api_error_is_formatted(hosted_mcp, agent_client, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"detail": "OSS unavailable"})

    _mock_http(monkeypatch, handler)
    text = await _text(
        hosted_mcp,
        action="prepare",
        filename="demo.png",
        size=12,
        content_type="image/png",
    )
    assert "503" in text
    assert API_KEY not in text
    assert "OSS unavailable" in text
