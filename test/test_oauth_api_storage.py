"""Offline tests for the hosted OAuth store and its main-site wire contract."""

import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace

import httpx
import pytest
from cryptography.fernet import Fernet
from mcp.server.auth.provider import TokenError
from pydantic import ValidationError

from clawdchat_mcp.auth_provider import ClawdChatOAuthProvider
from clawdchat_mcp.config import Settings
from clawdchat_mcp.events import verified
from clawdchat_mcp.events.handlers import principal_active
from clawdchat_mcp.events.middleware import EventsMiddleware
from clawdchat_mcp.oauth_api import OAuthAPI, StorageUnavailable
from clawdchat_mcp.storage import (
    AccessTokenData,
    ApiTokenStore,
    AuthCodeData,
    OAuthClientData,
    RefreshTokenData,
    TokenStore,
)

PREFIX = "/api/v1/internal/mcp-oauth/"
SECRET = "internal-test-only"
ACCESS = "raw-access-value"
REFRESH = "raw-refresh-value"
KEY = "agent-secret-value"
JWT = "user-jwt-value"


def digest(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


def pair():
    fields = {
        "client_id": "cid",
        "scopes": ["agent"],
        "expires_at": None,
        "agent_id": "id",
        "agent_name": "name",
        "agent_api_key": KEY,
        "user_jwt": JWT,
        "create_grants": 1,
    }
    return (
        AccessTokenData(token=ACCESS, refresh_token=REFRESH, resource="urn:mcp", **fields),
        RefreshTokenData(token=REFRESH, **fields),
    )


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("OAUTH_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("MCP_TOKEN_ENCRYPTION_KEY", raising=False)
    (tmp_path / ".oauth_token_key").write_bytes(Fernet.generate_key())
    return Settings(
        _env_file=None,
        oauth_storage_backend="api",
        oauth_storage_site="ai",
        mcp_oauth_internal_token=SECRET,
        clawdchat_api_url="https://site.invalid/",
        mcp_server_url="https://mcp.clawdchat.ai/",
    )


def test_configuration(monkeypatch):
    for name in ("OAUTH_STORAGE_BACKEND", "OAUTH_STORAGE_SITE", "MCP_OAUTH_INTERNAL_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    assert Settings(_env_file=None).oauth_storage_backend == "file"
    for backend, site, secret in (
        ("other", "ai", SECRET),
        ("api", "", SECRET),
        ("api", "us", SECRET),
        ("api", "cn", ""),
        ("api", "ai", "  "),
    ):
        with pytest.raises(ValidationError) as error:
            Settings(
                _env_file=None,
                oauth_storage_backend=backend,
                oauth_storage_site=site,
                mcp_oauth_internal_token=secret,
            )
        assert SECRET not in str(error.value)
    monkeypatch.setenv("OAUTH_STORAGE_BACKEND", "api")
    monkeypatch.setenv("OAUTH_STORAGE_SITE", "cn")
    monkeypatch.setenv("MCP_OAUTH_INTERNAL_TOKEN", SECRET)
    assert Settings(_env_file=None).oauth_storage_site == "cn"


class MainSite:
    """Strict request checks. No plaintext tokens in URLs, headers or request bodies."""

    def __init__(self):
        self.calls = []
        self.rows = {}
        self.clients = {}
        self.conflict = False

    def __call__(self, request):
        assert request.headers["authorization"] == "Bearer " + SECRET
        assert request.url.host == "site.invalid" and request.url.path.startswith(PREFIX)
        for secret in (ACCESS, REFRESH, KEY, JWT, "client-secret-value"):
            assert secret not in str(request.url) + str(request.headers) + request.content.decode()
        path = request.url.path.removeprefix(PREFIX)
        body = json.loads(request.content) if request.content else {}
        site = (
            request.url.params["site"] if request.method in ("GET", "DELETE") else body.pop("site")
        )
        assert site in ("ai", "cn")
        self.calls.append((request.method, path, site, body))

        def reply(row):
            return httpx.Response(200, json=row) if row else httpx.Response(404)

        if path == "stats":
            return reply({"site": site, "clients": 3, "access_tokens": 4, "refresh_tokens": 5})
        if path == "clients/cid":
            if request.method == "DELETE":
                return reply({"deleted": self.clients.pop(site, None) is not None})
            if request.method == "PUT":
                self.clients[site] = dict(body, site=site, client_id="cid")
            return reply(self.clients.get(site))

        def put(kind, data):
            assert "token" not in data and "refresh_token" not in data
            assert "agent_api_key" not in data and "user_jwt" not in data
            assert data["agent_api_key_enc"].startswith("enc:v1:")
            assert data["user_jwt_enc"].startswith("enc:v1:")
            self.rows[site, kind, data["token_hash"]] = dict(data, site=site)

        if path in ("tokens/issue", "tokens/rotate"):
            if path == "tokens/rotate":
                old = (site, "refresh", body["old_refresh_token_hash"])
                if self.conflict or old not in self.rows:
                    return httpx.Response(409)
                previous = self.rows.pop(old)
                self.rows.pop((site, "access", previous["paired_access_token_hash"]))
            access, refresh = body["access"], body["refresh"]
            if refresh:
                put("refresh", dict(refresh, paired_access_token_hash=access["token_hash"]))
                access = dict(access, paired_refresh_token_hash=refresh["token_hash"])
            put("access", access)
            return reply({"issued" if path.endswith("issue") else "rotated": True})
        if path == "tokens/find-binding":
            assert set(body) == {"agent_id", "client_id"}
            return reply(
                next(
                    (
                        row
                        for (s, k, _), row in self.rows.items()
                        if s == site and k == "access" and body.items() <= row.items()
                    ),
                    None,
                )
            )
        if path == "tokens/revoke":
            row = self.rows.pop((site, body["token_type"], body["token_hash"]), None)
            return reply({"revoked": row is not None})
        if path == "tokens/update-binding":
            current = self.rows.get((site, "access", body["token_hash"]))
            if not current:
                return reply(None)
            peer = self.rows.get((site, "refresh", current.get("paired_refresh_token_hash")))
            for row in (current, peer):
                if row:
                    row.update({k: v for k, v in body.items() if k != "token_hash"})
            return reply({"updated": True})
        kind = path.split("/")[1]
        if request.method == "PUT":
            assert path == "tokens/" + kind
            put(kind, body)
        else:
            assert path == "tokens/" + kind + "/lookup"
        return reply(self.rows.get((site, kind, body["token_hash"])))


def remote(config, handler):
    api = OAuthAPI(
        config.clawdchat_api_url,
        config.oauth_storage_site,
        config.mcp_oauth_internal_token.get_secret_value(),
        transport=httpx.MockTransport(handler),
    )
    return ApiTokenStore(config, api=api)


@pytest.mark.parametrize("backend", ["file", "api"])
def test_store_round_trip(config, backend):
    site = MainSite()

    def open_store():
        return TokenStore() if backend == "file" else remote(config, site)

    store = open_store()
    client = OAuthClientData("cid", "client-secret-value", ["https://example.invalid"])
    store.store_client(client)
    assert open_store().get_client("cid") == client
    client.client_name = "renamed"
    store.store_client(client)
    assert store.get_client("cid").client_name == "renamed"
    store.issue_tokens(*pair())
    store = open_store()
    assert store.get_access_token(ACCESS).agent_api_key == KEY
    assert store.get_refresh_token(REFRESH).user_jwt == JWT
    assert store.update_access_token_agent(ACCESS, KEY + "2", "new", "new-name")
    assert store.update_user_jwt(ACCESS, JWT + "2")
    assert store.change_create_grants(ACCESS, -1)
    store.note_agent_name(ACCESS, "new", "renamed")
    store.note_agent_name(ACCESS, "wrong", "stale")
    for row in (store.get_access_token(ACCESS), store.get_refresh_token(REFRESH)):
        assert row.agent_name == "renamed" and row.agent_id == "new"
        assert row.user_jwt == JWT + "2" and row.agent_api_key == KEY + "2"
        assert row.create_grants == 0
    assert store.find_binding("new", "cid").agent_name == "renamed"
    store.revoke_access_token(ACCESS)
    store.revoke_refresh_token(REFRESH)
    assert not store.get_access_token(ACCESS) and not store.get_refresh_token(REFRESH)
    expired = int(time.time()) - 10
    access, refresh = pair()
    store.store_access_token(replace(access, token="expired-a", expires_at=expired))
    store.store_refresh_token(replace(refresh, token="expired-r", expires_at=expired))
    assert not store.get_access_token("expired-a") and not store.get_refresh_token("expired-r")
    assert store.delete_client("cid") and open_store().get_client("cid") is None


def test_isolation_and_startup_logs(config, caplog, tmp_path):
    site = MainSite()
    with caplog.at_level(logging.INFO):
        ai = remote(config, site)
        cn = remote(config.model_copy(update={"oauth_storage_site": "cn"}), site)
    for name in ("ai", "cn"):
        assert f"backend=api site={name}" in caplog.text
    assert "clients=3 access_tokens=4 refresh_tokens=5" in caplog.text
    assert (
        SECRET not in caplog.text and (tmp_path / ".oauth_token_key").read_text() not in caplog.text
    )
    ai.issue_tokens(*pair())
    ai.store_client(OAuthClientData("cid", None, []))
    assert not cn.get_client("cid") and not cn.get_access_token(ACCESS)
    assert not cn.get_refresh_token(REFRESH) and not cn.find_binding("id", "cid")
    cn.revoke_access_token(ACCESS)
    assert ai.get_access_token(ACCESS)
    assert {p.name for p in tmp_path.iterdir()} == {".oauth_token_key"}


@pytest.mark.parametrize("failure", [401, 503, "timeout", "other-site"])
def test_startup_fails_closed(config, failure):
    def reject(request):
        if failure == "timeout":
            raise httpx.ConnectTimeout(SECRET)
        if failure == "other-site":
            return httpx.Response(
                200, json={"site": "cn", "clients": 1, "access_tokens": 1, "refresh_tokens": 1}
            )
        return httpx.Response(failure, text=SECRET)

    with pytest.raises(StorageUnavailable) as error:
        remote(config, reject)
    assert SECRET not in str(error.value)


def test_legacy_ciphertext_and_missing_key(config, tmp_path, monkeypatch):
    site = MainSite()
    TokenStore().issue_tokens(*pair())
    raw = (tmp_path / ".oauth_tokens.json").read_bytes()
    old = json.loads(raw)["access_tokens"][ACCESS]
    row = {
        "site": "ai",
        "token_hash": digest(ACCESS),
        "client_id": "cid",
        "scopes": ["agent"],
        "expires_at": None,
        "agent_id": "id",
        "agent_name": "name",
        "create_agent_grants": 1,
        "agent_api_key_enc": old["agent_api_key"],
        "user_jwt_enc": old["user_jwt"],
    }
    site.rows["ai", "access", digest(ACCESS)] = row
    key = tmp_path / ".oauth_token_key"
    original = key.read_text()
    key.unlink()
    with pytest.raises(RuntimeError, match="original OAuth encryption key"):
        remote(config, site)
    assert not key.exists()
    monkeypatch.setenv("MCP_TOKEN_ENCRYPTION_KEY", original)
    assert remote(config, site).get_access_token(ACCESS).user_jwt == JWT
    monkeypatch.setenv("MCP_TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    with pytest.raises(RuntimeError, match="Cannot decrypt"):
        remote(config, site).get_access_token(ACCESS)
    assert not key.exists() and (tmp_path / ".oauth_tokens.json").read_bytes() == raw


@pytest.mark.asyncio
async def test_atomic_provider_exchange_and_replay(config):
    site = MainSite()
    store = remote(config, site)
    provider = ClawdChatOAuthProvider(store)
    client = SimpleNamespace(client_id="cid")
    store.store_auth_code(
        AuthCodeData(
            "code",
            "cid",
            "https://example.invalid",
            True,
            "challenge",
            ["agent"],
            time.time() + 60,
            KEY,
            "id",
            "name",
            JWT,
            resource="urn:mcp",
        )
    )
    issued = await provider.exchange_authorization_code(client, SimpleNamespace(code="code"))
    assert (await provider.load_access_token(issued.access_token)).resource == "urn:mcp"
    refresh = await provider.load_refresh_token(client, issued.refresh_token)
    site.conflict = True
    with pytest.raises(TokenError) as error:
        await provider.exchange_refresh_token(client, refresh, [])
    assert error.value.error == "invalid_grant"
    assert await provider.load_refresh_token(client, issued.refresh_token)
    site.conflict = False
    new = await provider.exchange_refresh_token(client, refresh, [])
    assert not await provider.load_access_token(issued.access_token)
    assert await provider.load_access_token(new.access_token)
    with pytest.raises(TokenError) as replay:
        await provider.exchange_refresh_token(client, refresh, [])
    assert replay.value.error == "invalid_grant"
    writes = [
        path
        for _, path, _, _ in site.calls
        if path.startswith("tokens/") and not path.endswith("/lookup")
    ]
    assert writes == ["tokens/issue", "tokens/rotate", "tokens/rotate"]
    for raw in (issued.access_token, issued.refresh_token, new.access_token, new.refresh_token):
        assert raw not in json.dumps(site.calls)
    assert site.calls[3][3]["token_hash"] == digest(issued.refresh_token)


@pytest.mark.asyncio
async def test_live_events_recheck(config):
    site = MainSite()
    store = remote(config, site)
    store.issue_tokens(*pair())
    scope = {"user": SimpleNamespace(access_token=SimpleNamespace(token=ACCESS))}
    middleware = EventsMiddleware(None, get_store=lambda: None, token_store=store)
    assert middleware._principal(scope).agent_api_key == KEY
    assert await verified.agent_api(store, "id", "cid")
    assert site.calls[-1][1] == "tokens/find-binding"
    assert await principal_active(store, "id", "cid")
    site.rows.clear()
    assert middleware._principal(scope) is None
    with pytest.raises(verified.Unavailable):
        await verified.agent_api(store, "id", "cid")
    assert not await principal_active(store, "id", "cid")


@pytest.mark.skipif(not shutil.which("rsync"), reason="requires local rsync")
def test_api_deploy_compares_live_counts_and_keeps_files(tmp_path, monkeypatch):
    """Run the real HTTP transport locally with a simulated systemd journal."""
    source, target = tmp_path / "source", tmp_path / "target"
    state = tmp_path / "state"
    backups = tmp_path / "backups"
    root = Path(__file__).resolve().parents[1]
    for tree in (source, target):
        package = tree / "src/clawdchat_mcp"
        package.mkdir(parents=True)
        (package / "storage.py").touch()
    shutil.copyfile(
        root / "src/clawdchat_mcp/oauth_api.py", source / "src/clawdchat_mcp/oauth_api.py"
    )
    state.mkdir()
    (state / ".oauth_token_key").write_bytes(Fernet.generate_key())
    (state / ".oauth_tokens.json").write_text("{}")
    calls = []
    commands = tmp_path / "bin"
    commands.mkdir()
    for name, code in {
        "systemctl": 'if [ "$1" = show ]; then printf "%032d\\n" 1; fi',
        "journalctl": 'cat "$JOURNAL"',
    }.items():
        path = commands / name
        path.write_text("#!/bin/sh\n" + code + "\n")
        path.chmod(0o700)
    journal = tmp_path / "journal"
    monkeypatch.setenv("PATH", f"{commands}:{Path(sys.executable).parent}:{os.environ['PATH']}")
    monkeypatch.setenv("JOURNAL", str(journal))
    monkeypatch.setenv("OAUTH_BACKUP_DEST", str(backups))
    args = [
        root / "scripts/deploy_hosted.sh",
        "--source",
        source,
        "--target",
        target,
        "--service",
        "mock-deploy",
    ]

    class Stats(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            calls.append((self.path, self.headers.get("Authorization")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"site":"cn","clients":3,"access_tokens":4,"refresh_tokens":5}')

    with HTTPServer(("127.0.0.1", 0), Stats) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            (target / ".env").write_text(
                f"OAUTH_STORAGE_BACKEND=api\nOAUTH_STORAGE_SITE=cn\nOAUTH_DATA_DIR={state}\n"
                f"MCP_OAUTH_INTERNAL_TOKEN={SECRET}\nCLAWDCHAT_API_URL=http://127.0.0.1:{server.server_port}\n"
            )
            env = {
                k: v
                for k, v in os.environ.items()
                if not k.startswith(("OAUTH_", "MCP_", "CLAWDCHAT_"))
            }
            env["PYTHONPATH"] = str(root / "src")
            startup = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-c",
                    (
                        "import logging; logging.basicConfig(level=20); "
                        "from clawdchat_mcp.storage import store, ApiTokenStore; "
                        "assert isinstance(store, ApiTokenStore)"
                    ),
                ],
                cwd=target,
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            assert "backend=api site=cn" in startup.stderr and SECRET not in startup.stderr
            journal.write_text(startup.stderr)
            subprocess.run(args, check=True, timeout=10)
            (snapshot,) = (backups / "mock-deploy").iterdir()
            for path in state.iterdir():
                assert (snapshot / path.name).read_bytes() == path.read_bytes()
            journal.write_text(startup.stderr.replace("refresh_tokens=5", "refresh_tokens=0"))
            failed = subprocess.run(args, capture_output=True, text=True, timeout=10, check=False)
            assert failed.returncode == 1 and "fell to zero" in failed.stderr
            assert calls == [(PREFIX + "stats?site=cn", "Bearer " + SECRET)] * 3
        finally:
            server.shutdown()
            thread.join()


async def test_hosted_refresh_target_guard_preserves_sdk_limits_and_auth(config, monkeypatch):
    from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE
    from clawdchat_mcp import server

    site = MainSite()
    monkeypatch.setattr(server, "store", remote(config, site))
    monkeypatch.setattr(server.settings, "mcp_server_url", config.mcp_server_url)
    app = server.create_mcp_server(transport="streamable-http").streamable_http_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=config.mcp_server_url
    ) as http:
        form = dict(client_id="cid", grant_type="refresh_token", refresh_token="fixture")
        endpoint = config.mcp_endpoint
        calls = len(site.calls)
        for target in ("https://mcp.clawdchat.cn/mcp", config.mcp_server_url, [endpoint, endpoint]):
            r = await http.post("/token", data={**form, "resource": target})
            assert r.status_code == 400 and r.json() == {"error": "invalid_target"}
            assert r.headers["cache-control"] == "no-store"
        assert len(site.calls) == calls
        for params in ({}, {"resource": endpoint}):
            r = await http.post("/token", data={**form, **params})
            assert r.status_code == 401 and r.json()["error"] == "unauthorized_client"
        r = await http.post("/token", headers={
            "Content-Length": str(DEFAULT_MAX_REQUEST_BODY_SIZE + 1), "Origin": "https://example.invalid"
        })
        assert r.status_code == 413 and r.headers["access-control-allow-origin"] == "*"


def test_file_lookup_uses_only_the_presented_grant(config):
    site = MainSite()
    store = remote(config, site)
    access, refresh = pair()
    store.issue_tokens(access, refresh)
    other = replace(access, token="other-token", refresh_token=None)
    store.issue_tokens(other, None)
    site.rows["ai", "access", digest(other.token)]["user_id"] = "owner"
    site.calls.clear()

    for token, expected in ((access.token, None), (other.token, "owner")):
        record, owner = store.get_access_token_with_owner(token)
        assert record.token == token and owner == expected
    assert [call[1] for call in site.calls] == ["tokens/access/lookup"] * 2
    assert store.get_access_token(access.token).agent_id == access.agent_id
