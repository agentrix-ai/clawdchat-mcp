"""Storage for OAuth tokens, authorization codes, and clients.

Client registrations, access tokens, and refresh tokens are persisted to JSON
files by default, or to the site-scoped internal API. Auth codes and pending logins are
short-lived and kept in-memory only.

Both backends store ``agent_api_key`` and ``user_jwt`` encrypted with Fernet
(``enc:v1:`` prefix). The key comes from ``MCP_TOKEN_ENCRYPTION_KEY``;
only file mode may generate a new key in ``.oauth_token_key`` (0600).
Legacy plaintext file values still load and are re-encrypted on the next save.
"""

import asyncio
import hashlib
import json
import logging
import os
import secrets
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional, ParamSpec, TypeVar
from urllib.parse import quote

from cryptography.fernet import Fernet, InvalidToken

from .config import Settings, settings
from .oauth_api import OAuthAPI, StorageUnavailable

P = ParamSpec("P")
R = TypeVar("R")

logger = logging.getLogger(__name__)

# Keep the legacy paths for callers that override individual files.
_DATA_DIR = Path(__file__).parent.parent.parent
CLIENTS_FILE = _DATA_DIR / ".oauth_clients.json"
TOKENS_FILE = _DATA_DIR / ".oauth_tokens.json"
TOKEN_KEY_FILE = _DATA_DIR / ".oauth_token_key"

_DEFAULT_FILES = (CLIENTS_FILE, TOKENS_FILE, TOKEN_KEY_FILE)

_ENC_PREFIX = "enc:v1:"
_SECRET_FIELDS = ("agent_api_key", "user_jwt")


def _storage_files(config: Settings = settings) -> tuple[Path, Path, Path]:
    # Bind paths once per store, so later environment changes cannot redirect saves.
    raw = os.getenv("OAUTH_DATA_DIR", config.oauth_data_dir).strip()
    files = (CLIENTS_FILE, TOKENS_FILE, TOKEN_KEY_FILE)
    if not raw or files != _DEFAULT_FILES:
        return files
    directory = Path(raw).expanduser().resolve()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return (
        directory / CLIENTS_FILE.name,
        directory / TOKENS_FILE.name,
        directory / TOKEN_KEY_FILE.name,
    )


def _atomic_write(path: Path, text: str) -> None:
    """Publish a fully written private file on the same filesystem."""
    tmp = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=path.name + ".", delete=False
    )
    try:
        with tmp:
            os.fchmod(tmp.fileno(), 0o600)
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, path)
    except BaseException:
        Path(tmp.name).unlink(missing_ok=True)
        raise


def _read_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError:
        raise RuntimeError(f"Invalid OAuth JSON in {path.name}. Restore a valid snapshot.") from None
    if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
        raise RuntimeError(f"Invalid OAuth records in {path.name}. Restore a valid snapshot.")
    return data


def _load_fernet(key_file: Path, tokens: dict, config: Settings = settings) -> tuple[Fernet, str]:
    key = os.getenv("MCP_TOKEN_ENCRYPTION_KEY", config.mcp_token_encryption_key).strip()
    source = "env"
    if not key:
        source = "file"
        try:
            key = key_file.read_text(encoding="utf-8").strip()
        except UnicodeDecodeError:
            raise RuntimeError("Invalid OAuth encryption key file. Restore the original key.") from None
        except FileNotFoundError:
            if config.oauth_storage_backend == "api":
                raise RuntimeError("API storage requires the original OAuth encryption key") from None
            if any(
                isinstance(value, str) and value.startswith(_ENC_PREFIX)
                for group in tokens.values()
                for record in group.values()
                for value in record.values()
            ):
                raise RuntimeError(
                    "Encrypted OAuth tokens exist but the encryption key is missing. "
                    "Restore the original .oauth_token_key or MCP_TOKEN_ENCRYPTION_KEY."
                )
            key = Fernet.generate_key().decode()
            _atomic_write(key_file, key)
    try:
        return Fernet(key.encode()), source
    except ValueError:
        raise RuntimeError("Invalid OAuth encryption key. Restore the original key.") from None


def _encrypt_secrets(record: dict, fernet: Fernet) -> dict:
    out = dict(record)
    for name in _SECRET_FIELDS:
        value = out.get(name)
        if value and not str(value).startswith(_ENC_PREFIX):
            out[name] = _ENC_PREFIX + fernet.encrypt(str(value).encode()).decode()
    return out


def _unseal(value: str, fernet: Fernet, name: str) -> str:
    try:
        return fernet.decrypt(value[len(_ENC_PREFIX):].encode()).decode()
    except (InvalidToken, UnicodeDecodeError):
        raise RuntimeError(
            f"Cannot decrypt OAuth field {name}. Check the encryption key and token file."
        ) from None


def _decrypt_secrets(record: dict, fernet: Fernet) -> dict:
    out = dict(record)
    for name in _SECRET_FIELDS:
        value = out.get(name)
        if isinstance(value, str) and value.startswith(_ENC_PREFIX):
            out[name] = _unseal(value, fernet, name)
    return out


@dataclass
class AuthCodeData:
    """Data associated with an authorization code."""
    code: str
    client_id: str
    redirect_uri: str
    redirect_uri_provided_explicitly: bool
    code_challenge: str
    scopes: list[str]
    expires_at: float
    # ClawdChat-specific
    agent_api_key: str
    agent_id: str
    agent_name: str
    user_jwt: str
    resource: Optional[str] = None
    # 主人在授权页上选了「新建」：允许 switch_agent(create) 的次数（用一次扣一次）
    create_grants: int = 0


@dataclass
class AccessTokenData:
    """Data associated with an access token."""
    token: str
    client_id: str
    scopes: list[str]
    expires_at: Optional[int]
    # ClawdChat-specific
    agent_api_key: str
    agent_id: str
    agent_name: str
    user_jwt: str
    resource: Optional[str] = None
    # Refresh token issued together with this access token (keeps bindings in sync)
    refresh_token: Optional[str] = None
    create_grants: int = 0


@dataclass
class RefreshTokenData:
    """Data associated with a refresh token."""
    token: str
    client_id: str
    scopes: list[str]
    expires_at: Optional[int]
    # ClawdChat-specific
    agent_api_key: str
    agent_id: str
    agent_name: str
    user_jwt: str
    create_grants: int = 0
    resource: str | None = None


@dataclass
class OAuthClientData:
    """Registered OAuth client."""
    client_id: str
    client_secret: Optional[str]
    redirect_uris: list[str]
    client_name: Optional[str] = None
    grant_types: list[str] = field(default_factory=lambda: ["authorization_code", "refresh_token"])
    response_types: list[str] = field(default_factory=lambda: ["code"])
    token_endpoint_auth_method: str = "none"
    scope: Optional[str] = None  # Space-separated scopes, e.g. "agent"
    client_id_issued_at: Optional[int] = None
    client_secret_expires_at: Optional[int] = None


@dataclass
class PendingLogin:
    """Pending login state during OAuth authorize flow."""
    state: str  # Internal state for login flow
    oauth_state: str  # Original OAuth state from MCP client (must be returned in redirect)
    client_id: str
    redirect_uri: str
    redirect_uri_provided_explicitly: bool
    code_challenge: str
    scopes: list[str]
    resource: Optional[str] = None
    # After login:
    user_jwt: Optional[str] = None
    user_info: Optional[dict] = None
    created_at: float = 0.0

    def __post_init__(self):
        if self.created_at == 0.0:
            self.created_at = time.time()


CREATE_TICKET_TTL = 15 * 60


class _TransientStore:
    """Short-lived flows stay in process for both storage modes."""

    def __init__(self):
        self.auth_codes: dict[str, AuthCodeData] = {}
        self.pending_logins: dict[str, PendingLogin] = {}
        self.create_tickets: dict[str, dict] = {}

    async def run(self, fn: Callable[P, R], /, *args: P.args, **kwargs: P.kwargs) -> R:
        """Keep file operations inline and offload blocking HTTP in API mode."""
        return fn(*args, **kwargs)

    # ---- Auth Codes (in-memory, short-lived) ----

    def store_auth_code(self, data: AuthCodeData) -> None:
        self.auth_codes[data.code] = data

    def get_auth_code(self, code: str) -> Optional[AuthCodeData]:
        data = self.auth_codes.get(code)
        if data and data.expires_at < time.time():
            del self.auth_codes[code]
            return None
        return data

    def consume_auth_code(self, code: str) -> Optional[AuthCodeData]:
        return self.auth_codes.pop(code, None)

    # ---- Create confirmations (in-memory, short-lived) ----

    def store_create_ticket(self, ticket: str, data: dict) -> None:
        data.setdefault("created_at", time.time())
        self.create_tickets[ticket] = data

    def get_create_ticket(self, ticket: str) -> Optional[dict]:
        data = self.create_tickets.get(ticket)
        if data and (time.time() - data["created_at"]) > CREATE_TICKET_TTL:
            del self.create_tickets[ticket]
            return None
        return data

    def consume_create_ticket(self, ticket: str) -> Optional[dict]:
        """Mark a ticket used so a later GET can say "already used" instead of "expired"."""
        data = self.get_create_ticket(ticket)
        if not data or data.get("used"):
            return None
        data["used"] = True
        data["used_at"] = time.time()
        return dict(data)

    # ---- Pending Logins (in-memory, short-lived) ----

    def store_pending_login(self, data: PendingLogin) -> None:
        self.pending_logins[data.state] = data

    def get_pending_login(self, state: str) -> Optional[PendingLogin]:
        data = self.pending_logins.get(state)
        # Expire after 10 minutes
        if data and (time.time() - data.created_at) > 600:
            del self.pending_logins[state]
            return None
        return data

    def consume_pending_login(self, state: str) -> Optional[PendingLogin]:
        return self.pending_logins.pop(state, None)

    # ---- Utilities ----

    @staticmethod
    def generate_token() -> str:
        return secrets.token_urlsafe(32)

    @staticmethod
    def generate_code() -> str:
        return secrets.token_urlsafe(32)

    def cleanup_expired(self) -> None:
        """Remove expired entries and persist changes."""
        now = time.time()
        self.auth_codes = {
            k: v for k, v in self.auth_codes.items() if v.expires_at > now
        }
        self.pending_logins = {
            k: v for k, v in self.pending_logins.items()
            if (now - v.created_at) < 600
        }
        self.create_tickets = {
            k: v for k, v in self.create_tickets.items()
            if (now - v.get("created_at", 0)) <= CREATE_TICKET_TTL
        }


class TokenStore(_TransientStore):
    """Storage for all OAuth-related data.

    Persisted to disk (survive restarts): clients, access tokens, refresh tokens.
    In-memory only (short-lived): auth codes, pending logins.
    """

    def __init__(self):
        super().__init__()
        self.access_tokens: dict[str, AccessTokenData] = {}
        self.refresh_tokens: dict[str, RefreshTokenData] = {}
        self.clients: dict[str, OAuthClientData] = {}
        self._clients_file, self._tokens_file, key_file = _storage_files()
        for path in (self._clients_file, self._tokens_file, key_file):
            if path.is_symlink() or (path.exists() and not path.is_file()):
                raise RuntimeError(f"Expected a regular OAuth state file: {path.name}")
            if path.exists() and (path.stat().st_mode & 0o777) != 0o600:
                path.chmod(0o600)

        self._load_clients()
        tokens = _read_state(self._tokens_file)
        if any(
            name not in ("access_tokens", "refresh_tokens")
            or not all(isinstance(record, dict) for record in records.values())
            for name, records in tokens.items()
        ):
            raise RuntimeError("Invalid OAuth token records. Restore a valid snapshot.")
        self._fernet, source = _load_fernet(key_file, tokens)
        self._load_tokens(tokens)
        logger.info(
            "OAuth storage OAUTH_DATA_DIR=%s key_source=%s "
            "clients=%d access_tokens=%d refresh_tokens=%d",
            self._tokens_file.parent.resolve(),
            source,
            len(self.clients),
            len(self.access_tokens),
            len(self.refresh_tokens),
        )

    def issue_tokens(self, access: AccessTokenData, refresh: RefreshTokenData | None) -> None:
        self.store_access_token(access)
        if refresh is not None:
            self.store_refresh_token(refresh)

    def find_binding(
        self, agent_id: str, client_id: str, *, require_key: bool = True
    ) -> AccessTokenData | None:
        now = time.time()
        for grant in list(self.access_tokens.values()):
            if (
                grant.agent_id == agent_id and grant.client_id == client_id
                and (not grant.expires_at or grant.expires_at > now)
                and (not require_key or grant.agent_api_key)
            ):
                return grant
        return None

    # ---- Access Tokens (persisted) ----

    def store_access_token(self, data: AccessTokenData) -> None:
        self.access_tokens[data.token] = data
        self._save_tokens()

    def get_access_token(self, token: str) -> Optional[AccessTokenData]:
        data = self.access_tokens.get(token)
        if data and data.expires_at and data.expires_at < time.time():
            del self.access_tokens[token]
            self._save_tokens()
            return None
        return data

    def revoke_access_token(self, token: str) -> None:
        old = self.access_tokens.pop(token, None)
        if old is not None:
            if old.refresh_token:
                self.refresh_tokens.pop(old.refresh_token, None)
            self._save_tokens()

    def update_access_token_agent(
        self, token: str, agent_api_key: str, agent_id: str, agent_name: str
    ) -> bool:
        """Bind an access token (and its refresh token) to an agent.

        The refresh token is updated too, so a later token refresh keeps the
        agent the user switched to instead of reverting to the original one.
        """
        data = self.access_tokens.get(token)
        if not data:
            return False
        data.agent_api_key = agent_api_key
        data.agent_id = agent_id
        data.agent_name = agent_name
        rt = self.refresh_tokens.get(data.refresh_token or "")
        if rt is not None:
            rt.agent_api_key = agent_api_key
            rt.agent_id = agent_id
            rt.agent_name = agent_name
        self._save_tokens()
        return True

    def note_agent_name(self, token: str, agent_id: str, name: str) -> None:
        """Refresh the cached handle only if this session still belongs to that agent."""
        data = self.access_tokens.get(token)
        if not data or data.agent_id != agent_id or data.agent_name == name:
            return
        data.agent_name = name
        paired = self.refresh_tokens.get(data.refresh_token or "")
        if paired and paired.agent_id == agent_id:
            paired.agent_name = name
        self._save_tokens()

    def update_user_jwt(self, token: str, user_jwt: str) -> bool:
        """Store a renewed ClawdChat user JWT on an access token and its refresh token."""
        data = self.access_tokens.get(token)
        if not data:
            return False
        data.user_jwt = user_jwt
        rt = self.refresh_tokens.get(data.refresh_token or "")
        if rt is not None:
            rt.user_jwt = user_jwt
        self._save_tokens()
        return True

    # ---- Refresh Tokens (persisted) ----

    def store_refresh_token(self, data: RefreshTokenData) -> None:
        self.refresh_tokens[data.token] = data
        self._save_tokens()

    def get_refresh_token(self, token: str) -> Optional[RefreshTokenData]:
        data = self.refresh_tokens.get(token)
        if data and data.expires_at and data.expires_at < time.time():
            del self.refresh_tokens[token]
            self._save_tokens()
            return None
        return data

    def revoke_refresh_token(self, token: str) -> None:
        if self.refresh_tokens.pop(token, None) is not None:
            self.access_tokens = {
                key: access for key, access in self.access_tokens.items()
                if access.refresh_token != token
            }
            self._save_tokens()

    # ---- Clients (persisted) ----

    def store_client(self, data: OAuthClientData) -> None:
        self.clients[data.client_id] = data
        self._save_clients()

    def get_client(self, client_id: str) -> Optional[OAuthClientData]:
        return self.clients.get(client_id)

    def delete_client(self, client_id: str) -> bool:
        if self.clients.pop(client_id, None) is None:
            return False
        self._save_clients()
        return True

    def _save_clients(self) -> None:
        """Persist client registrations to JSON file."""
        data = {cid: asdict(c) for cid, c in self.clients.items()}
        _atomic_write(self._clients_file, json.dumps(data, indent=2))

    def _load_clients(self) -> None:
        for cid, record in _read_state(self._clients_file).items():
            self.clients[cid] = OAuthClientData(**record)

    # ---- Tokens persistence ----

    def _save_tokens(self) -> None:
        data = {
            "access_tokens": {
                k: _encrypt_secrets(asdict(v), self._fernet)
                for k, v in self.access_tokens.items()
            },
            "refresh_tokens": {
                k: _encrypt_secrets(asdict(v), self._fernet)
                for k, v in self.refresh_tokens.items()
            },
        }
        _atomic_write(self._tokens_file, json.dumps(data, indent=2))

    def _load_tokens(self, data: dict) -> None:
        """Decrypt even expired entries so a wrong key always stops startup."""
        now = time.time()
        # Older files stored the audience on the paired access record only.
        # Never guess the target of an unbound refresh from the current request.
        pairs = {}
        for name, model, target in (
            ("access_tokens", AccessTokenData, self.access_tokens),
            ("refresh_tokens", RefreshTokenData, self.refresh_tokens),
        ):
            for k, v in data.get(name, {}).items():
                token = model(**_decrypt_secrets(v, self._fernet))
                if isinstance(token, AccessTokenData) and token.refresh_token:
                    pairs[token.refresh_token] = token if token.refresh_token not in pairs else None
                elif isinstance(token, RefreshTokenData) and token.resource is None:
                    peer = pairs.get(k)
                    if (peer and peer.client_id == token.client_id
                            and peer.agent_id == token.agent_id and peer.user_jwt == token.user_jwt):
                        token.resource = peer.resource
                if not token.expires_at or token.expires_at >= now:
                    target[k] = token

    # ---- Create grants (owner approved creating an Agent) ----

    def change_create_grants(self, token: str, delta: int) -> bool:
        """Add / use a create grant on an access token and its refresh token."""
        data = self.access_tokens.get(token)
        if not data:
            return False
        data.create_grants = max(0, (data.create_grants or 0) + delta)
        rt = self.refresh_tokens.get(data.refresh_token or "")
        if rt is not None:
            rt.create_grants = data.create_grants
        self._save_tokens()
        return True

    def cleanup_expired(self) -> None:
        super().cleanup_expired()
        now = time.time()
        old_at_count = len(self.access_tokens)
        old_rt_count = len(self.refresh_tokens)
        self.access_tokens = {
            k: v for k, v in self.access_tokens.items()
            if not v.expires_at or v.expires_at > now
        }
        self.refresh_tokens = {
            k: v for k, v in self.refresh_tokens.items()
            if not v.expires_at or v.expires_at > now
        }
        # Persist if any tokens were cleaned up
        if len(self.access_tokens) != old_at_count or len(self.refresh_tokens) != old_rt_count:
            self._save_tokens()


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class ApiTokenStore(_TransientStore):
    """Only hashes and sealed credentials cross the internal API boundary."""

    def __init__(self, config: Settings, *, api: OAuthAPI | None = None):
        super().__init__()
        if config.oauth_storage_backend != "api":
            raise StorageUnavailable("OAuth API storage is not configured")
        self.site = config.oauth_storage_site
        self.issuer = config.mcp_server_url.rstrip("/")
        _, _, key_file = _storage_files(config)
        if key_file.is_symlink():
            raise RuntimeError("Refusing symlink for OAuth encryption key")
        self._fernet, source = _load_fernet(key_file, {}, config)
        self.api = api or OAuthAPI(
            config.clawdchat_api_url, self.site, config.mcp_oauth_internal_token.get_secret_value()
        )
        if self.api.site != self.site:
            raise StorageUnavailable("OAuth storage site mismatch")
        counts = self.api.stats()
        logger.info(
            "OAuth storage backend=api site=%s OAUTH_DATA_DIR=%s key_source=%s "
            "clients=%d access_tokens=%d refresh_tokens=%d",
            self.site, key_file.parent.resolve(), source, *counts,
        )

    async def run(self, fn: Callable[P, R], /, *args: P.args, **kwargs: P.kwargs) -> R:
        return await asyncio.to_thread(fn, *args, **kwargs)

    def _seal(self, value: str) -> str:
        return _ENC_PREFIX + self._fernet.encrypt(value.encode()).decode() if value else ""

    def _record(self, data: AccessTokenData | RefreshTokenData) -> dict:
        from .user_jwt import jwt_subject

        record = {
            "token_hash": _digest(data.token),
            "client_id": data.client_id,
            "scopes": data.scopes,
            "expires_at": data.expires_at,
            "agent_id": data.agent_id,
            "agent_name": data.agent_name,
            "agent_api_key_enc": self._seal(data.agent_api_key),
            "user_jwt_enc": self._seal(data.user_jwt),
            "create_agent_grants": data.create_grants,
        }
        if subject := jwt_subject(data.user_jwt):
            record["user_id"] = subject
        if isinstance(data, AccessTokenData):
            record["resource"] = data.resource
        return record

    def _fields(self, row: dict, token: str) -> dict:
        fields = {
            "token": token,
            "client_id": row["client_id"],
            "scopes": row["scopes"],
            "expires_at": row["expires_at"],
            "agent_id": row["agent_id"] or "",
            "agent_name": row["agent_name"] or "",
            "create_grants": row["create_agent_grants"],
        }
        for name in _SECRET_FIELDS:
            value = row[name + "_enc"] or ""
            if value and not value.startswith(_ENC_PREFIX):
                raise StorageUnavailable("Unexpected OAuth credential encoding")
            fields[name] = value
        return _decrypt_secrets(fields, self._fernet)

    def _lookup(self, kind: str, **fields) -> dict | None:
        row = self.api.request("POST", f"tokens/{kind}", missing_ok=True, **fields)
        if row is None:
            return None
        if row.get("site") != self.site or any(row.get(k) != v for k, v in fields.items()):
            raise StorageUnavailable("Mismatched OAuth storage record")
        if row.get("revoked_at") or (row["expires_at"] is not None and row["expires_at"] <= time.time()):
            return None
        return row

    def get_access_token(self, token: str) -> AccessTokenData | None:
        row = self._lookup("access/lookup", token_hash=_digest(token))
        if not row:
            return None
        # A stored digest cannot be converted back into a refresh token.
        return AccessTokenData(**self._fields(row, token), resource=row.get("resource"))

    def get_refresh_token(self, token: str) -> RefreshTokenData | None:
        row = self._lookup("refresh/lookup", token_hash=_digest(token))
        return RefreshTokenData(**self._fields(row, token), resource=row.get("resource")) if row else None

    def find_binding(
        self, agent_id: str, client_id: str, *, require_key: bool = True
    ) -> AccessTokenData | None:
        if not client_id or not agent_id:
            return None
        row = self._lookup("find-binding", agent_id=agent_id, client_id=client_id)
        if not row or not row.get("agent_api_key_enc"):
            return None
        return AccessTokenData(**self._fields(row, ""), resource=row.get("resource"))

    def issue_tokens(self, access: AccessTokenData, refresh: RefreshTokenData | None) -> None:
        self.api.request(
            "POST", "tokens/issue", access=self._record(access),
            refresh=self._record(refresh) if refresh else None,
        )

    def rotate_tokens(self, old: str, access: AccessTokenData, refresh: RefreshTokenData) -> None:
        self.api.request(
            "POST", "tokens/rotate", old_refresh_token_hash=_digest(old),
            access=self._record(access), refresh=self._record(refresh),
        )

    def store_access_token(self, data: AccessTokenData) -> None:
        record = self._record(data)
        if data.refresh_token:
            record["paired_refresh_token_hash"] = _digest(data.refresh_token)
        self.api.request("PUT", "tokens/access", **record)

    def store_refresh_token(self, data: RefreshTokenData) -> None:
        self.api.request("PUT", "tokens/refresh", **self._record(data))

    def revoke_access_token(self, token: str) -> None:
        self.api.request("POST", "tokens/revoke", token_type="access", token_hash=_digest(token))

    def revoke_refresh_token(self, token: str) -> None:
        self.api.request("POST", "tokens/revoke", token_type="refresh", token_hash=_digest(token))

    def _update(self, token: str, **changes) -> bool:
        result = self.api.request(
            "POST", "tokens/update-binding", missing_ok=True, token_hash=_digest(token), **changes
        )
        return bool(result and result.get("updated"))

    def update_access_token_agent(
        self, token: str, agent_api_key: str, agent_id: str, agent_name: str
    ) -> bool:
        return self._update(
            token, agent_api_key_enc=self._seal(agent_api_key), agent_id=agent_id, agent_name=agent_name
        )

    def note_agent_name(self, token: str, agent_id: str, name: str) -> None:
        current = self.get_access_token(token)
        if current and current.agent_id == agent_id and current.agent_name != name:
            self._update(token, agent_name=name)

    def update_user_jwt(self, token: str, user_jwt: str) -> bool:
        return self._update(token, user_jwt_enc=self._seal(user_jwt))

    def change_create_grants(self, token: str, delta: int) -> bool:
        current = self.get_access_token(token)
        if not current:
            return False
        return self._update(token, create_agent_grants=max(0, current.create_grants + delta))

    def store_client(self, data: OAuthClientData) -> None:
        payload = asdict(data)
        if data.client_secret:
            payload["client_secret"] = self._seal(data.client_secret)
        self.api.request(
            "PUT", "clients/" + quote(data.client_id, safe=""), issuer=self.issuer,
            client_name=data.client_name, payload_json=payload,
        )

    def get_client(self, client_id: str) -> OAuthClientData | None:
        row = self.api.request("GET", "clients/" + quote(client_id, safe=""), missing_ok=True)
        if row is None:
            return None
        if row.get("site") != self.site or row["payload_json"].get("client_id") != client_id:
            raise StorageUnavailable("Mismatched OAuth client")
        client = OAuthClientData(**row["payload_json"])
        # Imported legacy client registrations may still have plaintext client secrets.
        if client.client_secret and client.client_secret.startswith(_ENC_PREFIX):
            client.client_secret = _unseal(client.client_secret, self._fernet, "client_secret")
        return client

    def delete_client(self, client_id: str) -> bool:
        result = self.api.request("DELETE", "clients/" + quote(client_id, safe=""))
        return bool(result and result["deleted"])


store = ApiTokenStore(settings) if settings.oauth_storage_backend == "api" else TokenStore()
