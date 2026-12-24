"""Offline OAuth persistence and hosted deployment safeguards."""

import json
import logging
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from clawdchat_mcp import storage
from clawdchat_mcp.config import settings


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
DEPLOY = SCRIPTS / "deploy_hosted.sh"
BACKUP = SCRIPTS / "backup_oauth_state.sh"


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OAUTH_DATA_DIR", "  ~/nested/../state  ")
    monkeypatch.delenv("MCP_TOKEN_ENCRYPTION_KEY", raising=False)
    monkeypatch.setattr(settings, "mcp_token_encryption_key", "")
    return tmp_path / "state"


def seed():
    store = storage.TokenStore()
    store.store_client(storage.OAuthClientData("cid", "client-secret", []))
    fields = dict(
        client_id="cid", scopes=[], expires_at=None, agent_api_key="agent-secret",
        agent_id="id", agent_name="agent", user_jwt="jwt-secret",
    )
    store.store_access_token(storage.AccessTokenData(token="access-value", **fields))
    store.store_refresh_token(storage.RefreshTokenData(token="refresh-value", **fields))
    return store


@pytest.mark.parametrize("raw", [None, "", "   "])
def test_default_directory(raw, monkeypatch):
    monkeypatch.setattr(settings, "oauth_data_dir", "")
    if raw is None:
        monkeypatch.delenv("OAUTH_DATA_DIR", raising=False)
    else:
        monkeypatch.setenv("OAUTH_DATA_DIR", raw)
    root = Path(storage.__file__).parent.parent.parent
    mode = root.stat().st_mode
    assert storage._storage_files() == (
        root / ".oauth_clients.json", root / ".oauth_tokens.json", root / ".oauth_token_key",
    )
    assert root.stat().st_mode == mode


def test_storage_and_log(state, caplog):
    seed()
    assert stat.S_IMODE(state.stat().st_mode) == 0o700
    assert {p.name for p in state.iterdir()} == {
        ".oauth_clients.json", ".oauth_tokens.json", ".oauth_token_key",
    }
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in state.iterdir())
    with caplog.at_level(logging.INFO, logger=storage.__name__):
        store = storage.TokenStore()
    assert store.access_tokens["access-value"].user_jwt == "jwt-secret"
    assert store.refresh_tokens["refresh-value"].agent_api_key == "agent-secret"
    assert f"OAUTH_DATA_DIR={state.resolve()} key_source=file" in caplog.text
    assert "clients=1 access_tokens=1 refresh_tokens=1" in caplog.text
    for secret in ("client-secret", "agent-secret", "jwt-secret", "access-value",
                   "refresh-value", (state / ".oauth_token_key").read_text()):
        assert secret not in caplog.text


def test_store_keeps_its_directory(state, monkeypatch):
    first = seed()
    other = state.parent / "other"
    monkeypatch.setenv("OAUTH_DATA_DIR", str(other))
    assert not storage.TokenStore().clients
    first.store_client(storage.OAuthClientData("new", None, []))
    assert not (other / ".oauth_clients.json").exists()
    assert "new" in json.loads((state / ".oauth_clients.json").read_text())


@pytest.mark.parametrize("operation", ["fsync", "replace"])
def test_atomic_failure(tmp_path, monkeypatch, operation):
    target = tmp_path / "state"
    storage._atomic_write(target, "old")
    assert stat.S_IMODE(target.stat().st_mode) == 0o600

    def fail(*args):
        raise OSError("injected failure")

    monkeypatch.setattr(storage.os, operation, fail)
    with pytest.raises(OSError, match="injected"):
        storage._atomic_write(target, "new")
    assert target.read_text() == "old"
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.parametrize(
    "problem", ["missing", "refresh-only", "wrong", "wrong-file", "corrupt", "invalid-json"]
)
def test_failed_load_preserves_state(state, monkeypatch, problem):
    seed()
    key = state / ".oauth_token_key"
    tokens = state / ".oauth_tokens.json"
    message = "Cannot decrypt"
    if problem in ("missing", "refresh-only"):
        key.unlink()
        if problem == "refresh-only":
            data = json.loads(tokens.read_text())
            data["access_tokens"].clear()
            tokens.write_text(json.dumps(data))
        message = "encryption key is missing"
    elif problem == "wrong":
        monkeypatch.setenv("MCP_TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    elif problem == "wrong-file":
        key.write_bytes(Fernet.generate_key())
    elif problem == "corrupt":
        data = json.loads(tokens.read_text())
        data["refresh_tokens"]["refresh-value"]["user_jwt"] = "enc:v1:invalid"
        tokens.write_text(json.dumps(data))
    else:
        tokens.write_text("{")
        message = "Invalid OAuth JSON"
    before = {p: p.read_bytes() for p in state.iterdir()}
    with pytest.raises(RuntimeError, match=message):
        storage.TokenStore()
    assert {p: p.read_bytes() for p in state.iterdir()} == before


def test_env_key(state, monkeypatch, caplog):
    key = Fernet.generate_key().decode()
    monkeypatch.setenv("MCP_TOKEN_ENCRYPTION_KEY", key)
    with caplog.at_level(logging.INFO, logger=storage.__name__):
        seed()
        storage.TokenStore()
    assert "key_source=env" in caplog.text
    assert key not in caplog.text
    assert not (state / ".oauth_token_key").exists()


def test_hosted_scripts():
    for path in (DEPLOY, BACKUP):
        assert path.stat().st_mode & stat.S_IXUSR
        subprocess.run(["bash", "-n", path], check=True)
    deploy = DEPLOY.read_text()
    for pattern in (".oauth_*", ".env", ".env.*", ".venv", "__pycache__"):
        assert f"--exclude='{pattern}'" in deploy
    assert "--delete-excluded" not in deploy


def test_daily_backup_and_retention(tmp_path, monkeypatch):
    src, dest = tmp_path / "data", tmp_path / "backups"
    monkeypatch.setenv("OAUTH_BACKUP_SRC", str(src))
    monkeypatch.setenv("OAUTH_BACKUP_DEST", str(dest))
    monkeypatch.setenv("OAUTH_BACKUP_RETENTION_DAYS", "7")
    monkeypatch.delenv("OAUTH_BACKUP_SINGLE", raising=False)
    for site in ("ai", "cn"):
        (src / site).mkdir(parents=True)
        (src / site / ".oauth_tokens.json").write_text(site)
        (src / site / ".env").write_text("ignored")
    old = dest / "oauth-20000101T000000000000Z"
    old.mkdir(parents=True)
    unrelated = dest / "oauth-other"
    unrelated.mkdir()
    for path in (old, unrelated):
        os.utime(path, (1, 1))
    snapshot = Path(subprocess.check_output([BACKUP], text=True).strip())
    assert snapshot.parent == dest and unrelated.exists() and not old.exists()
    assert stat.S_IMODE(snapshot.stat().st_mode) == 0o700
    for site in ("ai", "cn"):
        token_file = snapshot / site / ".oauth_tokens.json"
        assert token_file.read_text() == site
        assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
        assert stat.S_IMODE(token_file.parent.stat().st_mode) == 0o700
        assert not (snapshot / site / ".env").exists()


@pytest.mark.skipif(not shutil.which("rsync"), reason="requires local rsync")
def test_deploy_dry_run_guards_and_count_check(state, tmp_path, monkeypatch):
    seed()
    source, target = tmp_path / "source", tmp_path / "target"
    for root in (source, target):
        module = root / "src/clawdchat_mcp/storage.py"
        module.parent.mkdir(parents=True)
        module.write_text(root.name)
    (target / ".env").write_text('OAUTH_DATA_DIR="../state"\n')
    (source / ".env").write_text("OAUTH_DATA_DIR=invalid")
    (target / ".env.local").write_text("keep")
    (target / ".oauth_clients.json").write_text("keep")
    (source / ".oauth_clients.json").write_text("never copy")
    (target / "obsolete").touch()

    # Exercise real rsync, but never call a live service, journal or health endpoint.
    commands = tmp_path / "bin"
    commands.mkdir()
    for name, code in {
        "systemctl": 'echo "$1" >> "$CALLS"\nif [ "$1" = show ]; then printf "%032d\\n" 1; fi',
        "journalctl": 'echo "OAuth storage OAUTH_DATA_DIR=$STATE key_source=file '
                      'clients=1 access_tokens=1 refresh_tokens=$COUNT"',
        "curl": 'echo health >> "$CALLS"',
    }.items():
        script = commands / name
        script.write_text("#!/bin/sh\n" + code + "\n")
        script.chmod(0o700)
    calls = tmp_path / "calls"
    backups = tmp_path / "backups"
    monkeypatch.setenv("PATH", f"{commands}:{Path(sys.executable).parent}:{os.environ['PATH']}")
    monkeypatch.setenv("CALLS", str(calls))
    monkeypatch.setenv("STATE", str(state.resolve()))
    monkeypatch.setenv("OAUTH_BACKUP_DEST", str(backups))
    monkeypatch.setenv("COUNT", "1")
    args = [DEPLOY, "--source", source, "--target", target, "--service", "test-unit",
            "--health-url", "http://example.invalid/health"]
    subprocess.run([*args, "--dry-run"], check=True)
    assert not calls.exists() and not backups.exists() and (target / "obsolete").exists()
    subprocess.run(args, check=True)
    assert calls.read_text().splitlines() == ["restart", "is-active", "health", "show", "is-active"]
    assert not (target / "obsolete").exists()
    assert (target / ".env").read_text() == 'OAUTH_DATA_DIR="../state"\n'
    assert (target / ".env.local").read_text() == "keep"
    assert (target / ".oauth_clients.json").read_text() == "keep"
    snapshot, = (backups / "test-unit").iterdir()
    for path in state.iterdir():
        assert (snapshot / path.name).read_bytes() == path.read_bytes()
    monkeypatch.setenv("COUNT", "0")
    failure = subprocess.run(args, capture_output=True, text=True)
    assert failure.returncode == 1 and "fell to zero" in failure.stderr
