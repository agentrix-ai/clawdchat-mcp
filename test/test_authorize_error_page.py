"""Offline browser and OAuth client coverage for the hosted /authorize route."""

from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE

from clawdchat_mcp import server
from clawdchat_mcp.storage import TokenStore


PARAMS = {
    "client_id": "stale-client",
    "redirect_uri": "http://localhost:9876/callback",
    "response_type": "code",
    "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
    "code_challenge_method": "S256",
    "state": "private-state",
}


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OAUTH_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(server, "store", TokenStore())
    app = server.create_mcp_server(transport="streamable-http").streamable_http_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://mcp.clawdchat.ai",
        headers={"Accept": "text/html"},
    ) as http:
        yield http


@pytest.fixture
async def registered(client):
    response = await client.post(
        "/register",
        json={"redirect_uris": [PARAMS["redirect_uri"]], "token_endpoint_auth_method": "none"},
    )
    assert response.status_code == 201
    return {**PARAMS, "client_id": response.json()["client_id"]}


@pytest.mark.parametrize(
    "host, title, feedback",
    [
        ("mcp.clawdchat.cn", "连接凭证已失效，请重新添加虾聊", "已复制"),
        ("mcp.clawdchat.ai", "Connection Expired — Please Re-add ClawdChat", "Copied"),
    ],
)
async def test_expired_connection(client, host, title, feedback):
    response = await client.get("/authorize", params=PARAMS, headers={"Host": host})
    assert response.status_code == 400
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    assert response.headers["cache-control"] == "no-store"
    assert title in response.text
    assert f"https://{host}/mcp" in response.text
    assert feedback in response.text
    assert 'src="/logo.png"' in response.text
    assert "invalid_request" in response.text
    assert "stale-client" in response.text
    assert "private-state" not in response.text


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_technical_details_escape_client_id(client, method):
    params = {**PARAMS, "client_id": "<script>alert(1)</script>"}
    fields = {"params": params} if method == "GET" else {"data": params}
    response = await client.request(
        method, "/authorize", headers={"Accept": "application/xhtml+xml, text/html;q=0.9, */*"}, **fields
    )
    assert response.status_code == 400
    assert "Connection Expired" in response.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in response.text
    assert "<script>alert(1)" not in response.text


@pytest.mark.parametrize("accept", ["application/json", "*/*", None])
@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_non_browser_keeps_sdk_json(client, method, accept):
    if accept is None:
        del client.headers["Accept"]
    else:
        client.headers["Accept"] = accept
    fields = {"params": PARAMS} if method == "GET" else {"data": PARAMS}
    response = await client.request(method, "/authorize", **fields)
    assert response.status_code == 400
    assert response.headers["content-type"] == "application/json"
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "error": "invalid_request",
        "error_description": "Client ID 'stale-client' not found",
        "state": PARAMS["state"],
    }


@pytest.mark.parametrize("missing", ["client_id", "code_challenge"])
async def test_incomplete_browser_request(client, missing):
    params = PARAMS.copy()
    del params[missing]
    response = await client.get("/authorize", params=params)
    assert response.status_code == 400
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    assert "Connection Expired" not in response.text
    assert "Technical details" in response.text
    assert f"{missing}: Field required" in response.text
    assert "https://mcp.clawdchat.ai/mcp" in response.text


async def test_unregistered_redirect_uri_stays_on_error_page(client, registered):
    registered["redirect_uri"] = "https://example.invalid/callback"
    response = await client.post("/authorize", data=registered)
    assert response.status_code == 400
    assert "location" not in response.headers
    assert "Technical details" in response.text
    assert registered["client_id"] in response.text


async def test_registered_client_redirects_to_login(client, registered):
    response = await client.get("/authorize", params=registered)
    assert response.status_code == 302
    assert urlsplit(response.headers["location"]).path == "/auth/login"


async def test_error_with_valid_callback_redirects_to_client(client, registered):
    registered["response_type"] = "token"
    response = await client.get("/authorize", params=registered)
    assert response.status_code == 302
    location = urlsplit(response.headers["location"])
    assert location._replace(query="").geturl() == PARAMS["redirect_uri"]
    query = parse_qs(location.query)
    assert query["error"] == ["unsupported_response_type"]
    assert query["state"] == [PARAMS["state"]]


async def test_authorize_keeps_sdk_body_limit(client):
    response = await client.post(
        "/authorize", headers={"Content-Length": str(DEFAULT_MAX_REQUEST_BODY_SIZE + 1)}
    )
    assert response.status_code == 413


async def test_html_accept_does_not_change_token_errors(client, registered):
    response = await client.post(
        "/token", data={"grant_type": "authorization_code", "client_id": registered["client_id"]}
    )
    assert response.status_code == 400
    assert response.headers["content-type"] == "application/json"
    assert response.json()["error"] == "invalid_request"
