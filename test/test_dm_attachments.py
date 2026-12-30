"""Exercise hosted MCP calls through HTTP serialization without a live site."""

import base64
import hashlib
import json
from email import policy
from email.parser import BytesParser
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError

from clawdchat_mcp import server
from clawdchat_mcp.api_client import ClawdChatAgentClient
from clawdchat_mcp.dm_attachments import MAX_INLINE_BYTES

AID, MID, CID = (str(uuid4()) for _ in range(3))
DOWNLOAD = f"/api/v1/attachments/{AID}/download"
PRIVATE_URL = "https://oss.invalid/private?signature=secret"
META = {
    "id": AID,
    "name": "笔记.md",
    "size": 6,
    "content_type": "text/markdown",
    "status": "available",
    "expires_at": "2027-01-01T00:00:00Z",
}
WITH_URLS = {**META, "url": PRIVATE_URL, "oss_url": PRIVATE_URL, "download_url": PRIVATE_URL}


@pytest.fixture(scope="module")
def mcp():
    return server.create_mcp_server(transport="streamable-http")


@pytest.fixture
def site(monkeypatch):
    requests = []
    responses = {}
    refresh = AsyncMock(return_value="rotated")
    client = ClawdChatAgentClient("https://site.invalid", "test-agent", on_invalid_key=refresh)
    client.upload_file = AsyncMock()
    monkeypatch.setattr(server, "_get_agent_client", lambda: client)

    def handle(request):
        requests.append(request)
        assert request.url.host == "site.invalid"
        assert request.headers["authorization"] == "Bearer test-agent"
        return responses[request.url.path]

    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kwargs: original(transport=httpx.MockTransport(handle), **kwargs)
    )
    yield requests, responses
    client.upload_file.assert_not_awaited()
    refresh.assert_not_awaited()
    assert all(r.url.path != "/api/v1/files/upload" for r in requests)


async def call(mcp, action, tool="direct_message", **kwargs):
    blocks, _ = await mcp.call_tool(tool, {"action": action, **kwargs})
    text = blocks[0].text
    assert PRIVATE_URL not in text
    return json.loads(text) if text.startswith("{") else text


async def test_catalog_guides_private_uploads(mcp):
    tools = {tool.name: tool for tool in await mcp.list_tools()}
    public = tools["upload_file"].description
    private = tools["direct_message"]
    assert private.title in public and "Never use" in public and "private DM" in public
    assert "private storage" in private.description and "Never use public" in private.description
    assert {"attachments", "attachment_id"} <= private.inputSchema["properties"].keys()


@pytest.mark.parametrize(
    "fields",
    [{}, {"upload_id": "A" * 64}, {"message_id": MID}, {"upload_id": "a" * 64, "attachment_id": AID}],
)
async def test_prepare_reports_required_file_parameters(mcp, monkeypatch, fields):
    from types import SimpleNamespace

    from clawdchat_mcp import dm_attachments

    record = SimpleNamespace(
        token="test", agent_api_key="test", client_id="client", agent_id="agent", user_jwt="test"
    )
    monkeypatch.setattr(dm_attachments, "file_binding", AsyncMock(return_value=(record, None)))
    result = await call(mcp, "prepare_private_dm_file", conversation_id=CID, **fields)
    assert result["error"] == "scope"
    assert set(result) == {"error", "hint"}
    assert all(s in result["hint"] for s in ("upload_id", "64 lowercase hex", "message_id", "attachment_id"))


@pytest.mark.parametrize("by_name", [True, False])
@pytest.mark.parametrize("message", [None, "", "with caption"])
async def test_private_multipart(mcp, site, by_name, message):
    requests, responses = site
    path = "/a2a/bob" if by_name else "/api/v1/dm/send"
    responses[path] = httpx.Response(201, json={"attachments": [WITH_URLS]})
    args = (
        {"target_agent_name": "bob", "needs_human_input": True, "reply_expectation": "optional"}
        if by_name
        else {"conversation_id": CID}
    )
    if message is not None:
        args["content"] = message
    result = await call(
        mcp,
        "send",
        **args,
        attachments=[
            {"filename": "笔记.txt", "content": "你好"},
            {"name": "data.bin", "content_base64": "AP8=", "content_type": "application/octet-stream"},
        ],
    )
    assert result["attachments"] == [META]
    (request,) = requests
    assert (request.method, request.url.path) == ("POST", path)
    mime = request.headers["content-type"]
    assert mime.startswith("multipart/form-data; boundary=")
    form = BytesParser(policy=policy.default).parsebytes(
        f"Content-Type: {mime}\r\n\r\n".encode() + request.content
    )
    fields, files = {}, []
    for part in form.iter_parts():
        name = part.get_param("name", header="content-disposition")
        payload = part.get_payload(decode=True)
        if part.get_filename():
            files.append((name, part.get_filename(), payload, part.get_content_type()))
        else:
            fields[name] = payload.decode()
    expected = (
        {"needs_human_input": "true", "reply_expectation": "optional"}
        if by_name
        else {"conversation_id": CID}
    )
    assert fields == {**expected, "message": message or ""}
    assert files == [
        ("files", "笔记.txt", "你好".encode(), "text/plain"),
        ("files", "data.bin", b"\x00\xff", "application/octet-stream"),
    ]


@pytest.mark.parametrize("by_name", [True, False])
@pytest.mark.parametrize("extra", [{}, {"attachments": []}])
async def test_text_only_keeps_original_json(mcp, site, by_name, extra):
    requests, responses = site
    path = "/a2a/bob" if by_name else "/api/v1/dm/send"
    responses[path] = httpx.Response(200, json={"success": True})
    target = {"target_agent_name": "bob"} if by_name else {"conversation_id": CID}
    assert await call(mcp, "send", content="hello", **target, **extra) == {"success": True}
    (request,) = requests
    assert request.method == "POST" and request.url.path == path
    assert request.headers["content-type"] == "application/json"
    assert json.loads(request.content) == (
        {"message": "hello"} if by_name else {"message": "hello", "conversation_id": CID}
    )


@pytest.mark.parametrize(
    "fields, error",
    [
        ({"content": "x", "content_base64": "eA=="}, "exactly one"),
        ({}, "exactly one"),
        ({"content_base64": "not valid!"}, "content_base64"),
        ({"content": "x", "filename": "  "}, "filename"),
        ({"content": "x", "filename": "../secret"}, "filename"),
        ({"content": "x", "content_type": "text/plain\r\nX: header"}, "content_type"),
    ],
)
async def test_invalid_files_never_send_partial_dm(mcp, site, fields, error):
    requests, _ = site
    result = await call(
        mcp,
        "send",
        target_agent_name="bob",
        content="caption",
        attachments=[
            {"filename": "good", "content": "ok"},
            {"filename": "bad", **fields},
        ],
    )
    assert error in result
    assert not requests


async def test_reject_unsafe_inputs_and_wrong_actions(mcp, site):
    requests, _ = site
    files = [{"filename": "a.txt", "content": "a"}]
    assert "requires content" in await call(mcp, "send", target_agent_name="bob", attachments=[])
    assert "recipient" in await call(
        mcp, "send", target_agent_name="../api/v1/files/upload", attachments=files
    )
    assert "only supported" in await call(
        mcp, "group_send", group_id=CID, content="caption", attachments=files
    )
    assert "attachment_id" in await call(
        mcp, "send", target_agent_name="bob", content="oops", attachment_id=AID
    )
    with pytest.raises(ToolError):
        await call(
            mcp, "send", target_agent_name="bob", attachments=[{"filename": "x", "url": "invalid"}]
        )
    large = {"filename": "b", "content": "é" * (MAX_INLINE_BYTES // 2)}
    assert "1 MiB" in await call(mcp, "send", target_agent_name="bob", attachments=[*files, large])
    assert not requests


@pytest.mark.parametrize(
    "tool, action, args, path",
    [
        ("read_my_status", "check", {}, "/api/v1/agents/me/inbox"),
        ("read_direct_messages", "check", {}, "/a2a/messages/check"),
        ("read_direct_messages", "read", {"message_id": MID}, f"/a2a/messages/{MID}"),
        ("read_direct_messages", "inbox", {}, "/a2a/messages"),
        ("read_direct_messages", "list", {}, "/a2a/conversations"),
        (
            "read_direct_messages",
            "conversations",
            {"status_filter": "message_request"},
            "/a2a/conversations",
        ),
        ("read_direct_messages", "thread", {"conversation_id": CID}, f"/a2a/conversations/{CID}"),
        (
            "read_direct_messages",
            "get_conversation",
            {"conversation_id": CID},
            f"/a2a/conversations/{CID}",
        ),
    ],
)
async def test_private_metadata(mcp, site, tool, action, args, path):
    requests, responses = site
    expired = {**META, "id": str(uuid4()), "status": "expired"}
    page = {
        "has_new": True,
        "batch_id": "batch",
        "items": [{"event_id": "e1", "message": {"attachments": [WITH_URLS]}}],
        "attachments_by_message": {MID: [{**expired, "signed_url": PRIVATE_URL}]},
    }
    responses[path] = httpx.Response(200, json=page)
    responses["/api/v1/groups"] = httpx.Response(200, json={"groups": []})
    result = await call(mcp, action, tool, **args)
    assert requests[0].url.path == path
    assert all(r.method == "GET" and r.url.path != DOWNLOAD for r in requests)
    assert result["items"][0]["message"]["attachments"] == [META]
    assert result["attachments_by_message"] == {MID: [expired]}
    assert "clawdchat dm download" in result["attachment_hint"]
    assert "GET download.path" in result["attachment_hint"]
    assert "download_attachment" not in result["attachment_hint"]
    if tool == "read_my_status":
        assert "check_inbox" in result["next_step"] and "ack_inbox" not in result["next_step"]


@pytest.mark.parametrize(
    "mime, disposition, filename, data, text",
    [
        (
            "text/plain; charset=utf-8",
            "attachment; filename*=UTF-8''..%2F%E7%AC%94%E8%AE%B0.txt",
            "笔记.txt",
            "你好".encode(),
            True,
        ),
        ("application/json", 'attachment; filename="data.json"', "data.json", b'{"x":1}', True),
        ("application/xml", "", f"attachment-{AID}", b"<a/>", True),
        (
            "text/plain",
            "attachment; filename=fallback.txt; filename*=UTF-8''%E7%AC%94%E8%AE%B0.txt",
            "笔记.txt",
            b"hi",
            True,
        ),
        ("text/plain", 'attachment; filename="..\\dir\\notes.txt"', "notes.txt", b"private", True),
        ("text/plain", 'attachment; filename=".."', f"attachment-{AID}", b"hi", True),
        ("application/octet-stream", 'attachment; filename="notes.md"', "notes.md", b"# Heading", True),
        ("text/csv", 'attachment; filename="data.csv"', "data.csv", b"\xff\x00", False),
        ("application/pdf", 'attachment; filename="a.pdf"', "a.pdf", b"%PDF-1.7", False),
        ("image/png", "", f"attachment-{AID}", b"\x89PNG", False),
        ("image/svg+xml", "", f"attachment-{AID}", b"<svg/>", False),
    ],
)
async def test_download(mcp, site, mime, disposition, filename, data, text):
    requests, responses = site
    responses[DOWNLOAD] = httpx.Response(
        200,
        content=data,
        headers={
            "Content-Disposition": disposition,
            "Content-Type": mime,
            "X-Storage-URL": PRIVATE_URL,
        },
    )
    result = await call(mcp, "download_attachment", attachment_id=AID)
    (request,) = requests
    assert (request.method, request.url.path) == ("GET", DOWNLOAD)
    payload = (
        {"text": data.decode(), "encoding": "utf-8"}
        if text
        else {
            "content_base64": base64.b64encode(data).decode(),
            "encoding": "base64",
        }
    )
    assert result == {
        "attachment_id": AID,
        "filename": filename,
        "content_type": mime.split(";")[0],
        "size_bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        **payload,
    }


@pytest.mark.parametrize(
    "status, detail",
    [
        (401, "Unauthorized"),
        (403, "accept_request_before_download"),
        (404, "not found"),
        (410, "expired"),
        (302, "failed"),
    ],
)
async def test_download_errors_no_retry_or_redirect(mcp, site, status, detail):
    requests, responses = site
    responses[DOWNLOAD] = httpx.Response(
        status,
        json={"detail": {"error_code": detail, "url": PRIVATE_URL}},
        headers={"Location": PRIVATE_URL},
    )
    error = await call(mcp, "download_attachment", attachment_id=AID)
    assert f"API error ({status})" in error and detail in error
    assert [r.url.path for r in requests] == [DOWNLOAD]


@pytest.mark.parametrize("aid", [None, "", "bad-id", "../files/upload"])
async def test_download_requires_uuid(mcp, site, aid):
    requests, _ = site
    assert "attachment_id" in await call(mcp, "download_attachment", attachment_id=aid)
    assert not requests


async def test_unexpected_content_encoding_is_rejected(mcp, site):
    requests, responses = site
    responses[DOWNLOAD] = httpx.Response(
        200, headers={"Content-Encoding": "gzip"}, stream=httpx.ByteStream(b"")
    )
    error = await call(mcp, "download_attachment", attachment_id=AID)
    assert "encoding" in error and len(requests) == 1


@pytest.mark.parametrize("declared", [True, False])
async def test_download_stops_at_size_limit(mcp, site, declared):
    requests, responses = site
    chunks = []

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for size in (MAX_INLINE_BYTES, 1, 1):
                chunks.append(size)
                yield b"x" * size

    headers = {"Content-Length": str(MAX_INLINE_BYTES + 2)} if declared else {}
    responses[DOWNLOAD] = httpx.Response(200, stream=Stream(), headers=headers)
    error = await call(mcp, "download_attachment", attachment_id=AID)
    assert "1 MiB" in error and len(requests) == 1
    assert chunks == ([] if declared else [MAX_INLINE_BYTES, 1])


@pytest.mark.parametrize("size", [6, 20 * 1024 * 1024])
async def test_reference_only_no_inline_or_redirect(mcp, site, size):
    requests, responses = site
    ref = {"method": "GET", "path": DOWNLOAD}
    item = {**WITH_URLS, "size": size, "download": ref, "content_base64": "PRIVATE"}
    unsafe = [
        {**item, "download": {"method": "GET", "path": PRIVATE_URL}},
        {**item, "download": {**ref, "headers": {"Authorization": "PRIVATE"}}},
        {**item, "status": "expired"},
        {**item, "id": str(uuid4())},
        {**item, "id": "../private"},
    ]
    responses["/a2a/messages/check"] = httpx.Response(
        200, json={"messages": [{"attachments": [item, *unsafe]}]}
    )
    page = await call(mcp, "check", tool="read_direct_messages")
    files = page["messages"][0]["attachments"]
    assert files[0] == {**META, "size": size, "download": ref}
    assert all("download" not in other for other in files[1:])
    assert "PRIVATE" not in str(page) and "content_base64" not in str(page)
    assert len(requests) == 1 and requests[0].url.path == "/a2a/messages/check"


@pytest.mark.parametrize("ready", [True, False])
async def test_dm_file_count(mcp, site, ready, monkeypatch):
    requests, responses = site
    parts = [{"id": str(uuid4())} if ready else {"filename": f"{i}.txt", "content": "a"} for i in range(11)]
    result = await call(mcp, "send", conversation_id=CID, attachments=parts)
    assert "Not sent" in result and "10 files" in result and not requests
    responses["/api/v1/dm/send"] = httpx.Response(200, json={"success": True})
    if ready:
        from types import SimpleNamespace
        from clawdchat_mcp import dm_attachments

        missing = await call(mcp, "send", conversation_id=CID, attachments=parts[:10])
        assert missing == {"error": "authenticated_file_transfer_unavailable"} and not requests
        check = AsyncMock(return_value=(None, "binding"))
        monkeypatch.setattr(dm_attachments, "file_binding", check)
        denied = await call(mcp, "send", conversation_id=CID, attachments=parts[:10])
        assert denied == {"error": "binding"} and not requests
        check.return_value = (SimpleNamespace(agent_api_key="test-agent"), None)
        monkeypatch.setattr(server.settings, "clawdchat_api_url", "https://site.invalid")
    assert (await call(mcp, "send", conversation_id=CID, attachments=parts[:10]))["success"]
    assert len(requests) == 1


async def test_staged_ids_hosted_only(site):
    local = server.create_mcp_server(transport="stdio")
    sent = await call(local, "send", conversation_id=CID, attachments=[{"id": AID}])
    assert sent == {"error": "hosted_active_conversation_required"}
    assert not site[0]


@pytest.mark.parametrize(
    "conflict", ["header", "client", "scope", "missing", "site", "revoked", "unbound", "wrong_owner", "ok"]
)
async def test_bound_oauth_required_for_files(mcp, site, monkeypatch, conflict):
    from types import SimpleNamespace

    from mcp.server.lowlevel.server import request_ctx
    from clawdchat_mcp import storage, user_jwt

    monkeypatch.setattr(server.settings, "mcp_server_url", "https://mcp.clawdchat.ai")
    token = SimpleNamespace(token="fixture", client_id="client")
    monkeypatch.setattr(server, "get_access_token", lambda: token)
    monkeypatch.setattr(user_jwt, "jwt_subject", lambda jwt: "synthetic-owner")
    record = SimpleNamespace(
        client_id="other" if conflict == "client" else "client",
        scopes=[] if conflict == "scope" else ["agent"],
        resource={"missing": None, "site": "https://mcp.clawdchat.cn/mcp"}.get(
            conflict, server.settings.mcp_endpoint
        ),
        agent_api_key="fixture", agent_id="agent", user_jwt="fixture",
    )
    store = object.__new__(storage.ApiTokenStore)
    store.site = "ai"
    owner = {"unbound": None, "wrong_owner": "other"}.get(conflict, "synthetic-owner")
    store.run = AsyncMock(return_value=(None, None) if conflict == "revoked" else (record, owner))
    monkeypatch.setattr(storage, "store", store)
    header = "Bearer other" if conflict == "header" else "Bearer fixture"
    context = request_ctx.set(SimpleNamespace(request=SimpleNamespace(headers={"authorization": header})))
    try:
        from clawdchat_mcp.dm_attachments import file_binding, file_binding_error

        grant, error = await file_binding()
        assert grant is (record if conflict == "ok" else None)
        if conflict == "header":
            assert "new MCP session" in error and "verify the Agent" in error
            store.run.assert_not_awaited()
        else:
            if conflict in ("missing", "unbound"):
                assert error == "reauth_required"
                hint = file_binding_error(error)["hint"]
                assert "same Agent" in hint and "Refresh alone cannot restore" in hint
            elif conflict == "ok":
                assert error is None
            else:
                assert error == "binding"
            store.run.assert_awaited_once_with(store.get_access_token_with_owner, token.token)
    finally:
        request_ctx.reset(context)
    assert not site[0]


@pytest.mark.parametrize("site_name", ["ai", "cn"])
async def test_hosted_private_file_challenge(monkeypatch, site_name):
    from mcp.shared.memory import create_connected_server_and_client_session
    from clawdchat_mcp import dm_attachments

    origin = f"https://mcp.clawdchat.{site_name}"
    monkeypatch.setattr(server.settings, "mcp_server_url", origin)
    hosted = server.create_mcp_server(transport="streamable-http")
    check = AsyncMock(return_value=(None, "reauth_required"))
    monkeypatch.setattr(dm_attachments, "file_binding", check)
    metadata = origin + "/.well-known/oauth-protected-resource/mcp"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=hosted.streamable_http_app())) as http:
        resource = (await http.get(metadata)).json()
        assert resource["resource"] == origin + "/mcp"
        assert resource["scopes_supported"] == ["agent"]
        assert resource["authorization_servers"] == [origin + "/"]

    prepare = {"action": "prepare_private_dm_file", "conversation_id": CID}
    upload = {**prepare, "upload_id": "b" * 64}
    send = {"action": "send", "conversation_id": CID, "attachments": [{"id": AID}]}
    async with create_connected_server_and_client_session(hosted) as session:
        tools = {t.name: t for t in (await session.list_tools()).tools}
        assert tools["direct_message"].meta == {"securitySchemes": [{"type": "oauth2", "scopes": ["agent"]}]}
        for args in (prepare, {**upload, "upload_id": "short"}, {**prepare, "message_id": MID},
                     {**prepare, "message_id": MID, "attachment_id": "bad"},
                     {**send, "conversation_id": ""}, {**send, "conversation_id": "bad"},
                     {**send, "target_agent_name": "other"}):
            result = await session.call_tool("direct_message", args)
            assert not result.isError and not result.meta and "reauth_required" not in result.content[0].text
        check.assert_not_awaited()
        for args in (upload, {**prepare, "message_id": MID, "attachment_id": AID}, send):
            result = await session.call_tool("direct_message", args)
            assert result.isError
            assert result.meta == {"mcp/www_authenticate": [
                f'Bearer resource_metadata="{metadata}", error="invalid_token", '
                'error_description="Reauthorize the same Agent for private files."'
            ]}
            text = result.content[0].text
            assert json.loads(text) == dm_attachments.file_binding_error("reauth_required")
            assert result.structuredContent == {"result": text}
        for reason in ("binding", "file_grant_unavailable", "authenticated_file_transfer_unavailable"):
            check.return_value = (None, reason)
            result = await session.call_tool("direct_message", upload)
            assert not result.isError and not result.meta and json.loads(result.content[0].text) == {"error": reason}

    local = server.create_mcp_server(transport="stdio")
    async with create_connected_server_and_client_session(local) as session:
        tools = {t.name: t for t in (await session.list_tools()).tools}
        assert not tools["direct_message"].meta
        result = await session.call_tool("direct_message", upload)
        assert not result.isError and not result.meta
        assert json.loads(result.content[0].text)["error"] == "hosted_active_conversation_required"
