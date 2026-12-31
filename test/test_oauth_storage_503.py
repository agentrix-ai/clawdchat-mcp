"""Offline transport and hosted OAuth outage tests."""

from unittest.mock import AsyncMock

import httpx
import pytest

from clawdchat_mcp import server
from clawdchat_mcp.oauth_api import OAuthAPI, StorageUnavailable
from clawdchat_mcp.oauth_redirect import AllowlistedOAuthClient


READS = [
    ("POST", "tokens/access/lookup"),
    ("POST", "tokens/refresh/lookup"),
    ("POST", "tokens/find-binding"),
    ("GET", "stats"),
    ("GET", "clients/private-client"),
]
WRITES = [
    ("POST", "tokens/issue"),
    ("POST", "tokens/rotate"),
    ("PUT", "tokens/access"),
    ("PUT", "tokens/refresh"),
    ("POST", "tokens/revoke"),
    ("POST", "tokens/update-binding"),
    ("PUT", "clients/c1"),
    ("DELETE", "clients/c1"),
    ("POST", "file-grant"),
    ("POST", "tokens/unknown?key=private-query"),
    ("PUT", "tokens/access/lookup"),
]


@pytest.fixture
def storage():
    calls = []
    outcomes = []

    def handle(request):
        calls.append(request)
        outcome = outcomes.pop(0)
        if isinstance(outcome, int):
            return httpx.Response(outcome, json={"site": "ai"})
        raise outcome("https://private-host/private-body?key=private-query")

    api = OAuthAPI("https://private-host", "ai", "private-secret", transport=httpx.MockTransport(handle))
    with api.client:
        yield api, calls, outcomes


@pytest.mark.parametrize("method,path", READS)
@pytest.mark.parametrize("error", [
    httpx.RemoteProtocolError, httpx.ConnectError, httpx.ReadError, httpx.WriteError, httpx.CloseError,
])
def test_read_recovers_once(storage, method, path, error, caplog):
    api, calls, outcomes = storage
    outcomes.extend([error, 200])
    assert api.request(method, path, token_hash="private-hash") == {"site": "ai"}
    first, retry = calls
    assert first.headers.get("connection") != "close"
    assert retry.headers["connection"] == "close"
    assert first.headers["authorization"] == retry.headers["authorization"] == "Bearer private-secret"
    assert first.content == retry.content
    assert first.url == retry.url
    assert "attempt=1 retrying=True" in caplog.text
    assert "private-" not in caplog.text


@pytest.mark.parametrize("method,path", READS)
@pytest.mark.parametrize("error,count", [(httpx.RemoteProtocolError, 2), (httpx.ReadTimeout, 1)])
def test_read_failure(storage, method, path, error, count, caplog):
    api, calls, outcomes = storage
    outcomes.extend([error] * count)
    with pytest.raises(StorageUnavailable) as exc:
        api.request(method, path, token_hash="private-hash")
    assert len(calls) == count
    assert str(exc.value) == "OAuth storage API unreachable"
    assert exc.value.__suppress_context__
    assert error.__name__ in caplog.text
    assert f"site=ai attempt={count} retrying=False" in caplog.text
    assert "private-" not in caplog.text


@pytest.mark.parametrize("method,path", WRITES)
@pytest.mark.parametrize("error", [httpx.RemoteProtocolError, httpx.ConnectError])
def test_no_write_replay(storage, method, path, error, caplog):
    api, calls, outcomes = storage
    outcomes.append(error)
    with pytest.raises(StorageUnavailable) as exc:
        api.request(method, path, token_hash="private-hash")
    assert len(calls) == 1
    assert error.__name__ in caplog.text
    assert "attempt=1 retrying=False" in caplog.text
    assert "private-" not in caplog.text + str(exc.value)


def test_no_status_retry(storage):
    api, calls, outcomes = storage
    outcomes.append(503)
    with pytest.raises(StorageUnavailable, match="HTTP 503"):
        api.request("GET", "stats")
    assert len(calls) == 1


def assert_unavailable(response):
    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "error": "temporarily_unavailable",
        "error_description": "OAuth storage service is temporarily unavailable. Please retry shortly.",
    }


@pytest.fixture
async def client():
    app = server.create_mcp_server(transport="streamable-http").streamable_http_app()
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost:8347") as http:
        yield http


@pytest.mark.parametrize("error", [StorageUnavailable("private-detail"), RuntimeError("unexpected boom")])
async def test_bearer_auth_failure(client, monkeypatch, error, caplog):
    lookup = AsyncMock(side_effect=error)
    monkeypatch.setattr(server.ClawdChatOAuthProvider, "load_access_token", lookup)
    response = await client.post("/mcp", headers={"Authorization": "Bearer private-token"})
    lookup.assert_awaited_once()
    if isinstance(error, StorageUnavailable):
        assert_unavailable(response)
        assert "method=POST path=/mcp" in caplog.text
        assert "private-" not in caplog.text
    else:
        assert response.status_code == 500


@pytest.mark.parametrize("path,operation,fields", [
    ("/register", "register_client", {"json": {}}),
    ("/token", "get_client", {"data": {
        "client_id": "c1", "grant_type": "refresh_token", "refresh_token": "test",
    }}),
    ("/authorize", "get_client", {"data": {
        "client_id": "c1", "response_type": "code", "code_challenge_method": "S256",
        "code_challenge": "a" * 43, "redirect_uri": "http://localhost/callback",
    }}),
])
async def test_oauth_outage(client, monkeypatch, path, operation, fields):
    fail = AsyncMock(side_effect=StorageUnavailable("unavailable"))
    monkeypatch.setattr(server.ClawdChatOAuthProvider, operation, fail)
    response = await client.post(path, **fields)
    fail.assert_awaited_once()
    assert_unavailable(response)


async def test_authorize_outage_after_client_lookup(client, monkeypatch):
    redirect = "http://localhost/callback"
    registered = AllowlistedOAuthClient(client_id="c1", redirect_uris=[redirect])
    lookup = AsyncMock(return_value=registered)
    fail = AsyncMock(side_effect=StorageUnavailable("unavailable"))
    monkeypatch.setattr(server.ClawdChatOAuthProvider, "get_client", lookup)
    monkeypatch.setattr(server.ClawdChatOAuthProvider, "authorize", fail)
    response = await client.get("/authorize", params={
        "client_id": "c1", "response_type": "code", "code_challenge_method": "S256",
        "code_challenge": "a" * 43, "redirect_uri": redirect,
    })
    lookup.assert_awaited_once()
    fail.assert_awaited_once()
    assert_unavailable(response)


async def test_started_response_is_not_replaced():
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200})
        raise StorageUnavailable()

    send = AsyncMock()
    with pytest.raises(StorageUnavailable):
        await server.StorageUnavailableMiddleware(app)({"type": "http"}, AsyncMock(), send)
    send.assert_awaited_once()


async def test_non_http_passthrough():
    app = AsyncMock(side_effect=StorageUnavailable())
    args = ({"type": "websocket"}, AsyncMock(), AsyncMock())
    with pytest.raises(StorageUnavailable):
        await server.StorageUnavailableMiddleware(app)(*args)
    app.assert_awaited_once_with(*args)
