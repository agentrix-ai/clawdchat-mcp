"""Transport for hosted OAuth storage. Also used for deploy preflight."""

import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_READ_ONLY_POSTS = {"tokens/access/lookup", "tokens/refresh/lookup", "tokens/find-binding"}
_RETRYABLE_TRANSPORT_ERRORS = (
    httpx.RemoteProtocolError,
    httpx.ConnectError,
    httpx.ReadError,
    httpx.WriteError,
    httpx.CloseError,
)


def _path_label(path: str) -> str:
    if path.startswith("clients/"):
        return "clients/<redacted>"
    if path in _READ_ONLY_POSTS or path in {
        "stats", "tokens/issue", "tokens/rotate", "tokens/access", "tokens/refresh",
        "tokens/revoke", "tokens/update-binding", "file-grant",
    }:
        return path
    return "<redacted>"


class StorageUnavailable(RuntimeError):
    """Safe to log. Never include response bodies, URLs or credentials."""


class TokenConflict(RuntimeError):
    """Issue or rotation lost a race with another exchange."""


class OAuthAPI:
    def __init__(
        self, base_url: str, site: str, secret: str, *, transport: httpx.BaseTransport | None = None
    ):
        if site not in ("ai", "cn") or not secret.strip():
            raise StorageUnavailable("Invalid OAuth storage site or internal credential")
        self.site = site
        self.client = httpx.Client(
            base_url=base_url.rstrip("/") + "/api/v1/internal/mcp-oauth/",
            headers={"Authorization": f"Bearer {secret.strip()}"},
            timeout=5.0,
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        )

    def request(
        self, method: str, path: str, *, missing_ok: bool = False, **fields: Any
    ) -> dict | None:
        params = {"site": self.site} if method in ("GET", "DELETE") else None
        body = None if params else {**fields, "site": self.site}
        # A disconnect can happen after a write commits. Never replay a write.
        read_only = method == "GET" or (method == "POST" and path in _READ_ONLY_POSTS)
        max_attempts = 2 if read_only else 1
        for attempt in range(1, max_attempts + 1):
            try:
                response = self.client.request(
                    method, path, params=params, json=body,
                    headers={"Connection": "close"} if attempt == 2 else None,
                )
                break
            except httpx.HTTPError as exc:
                retrying = attempt < max_attempts and isinstance(exc, _RETRYABLE_TRANSPORT_ERRORS)
                logger.warning(
                    "OAuth storage %s method=%s path=%s site=%s attempt=%d retrying=%s",
                    type(exc).__name__, method, _path_label(path), self.site, attempt, retrying,
                )
                if not retrying:
                    raise StorageUnavailable("OAuth storage API unreachable") from None
        if response.status_code == 404 and missing_ok:
            return None
        if response.status_code == 409 and path in ("tokens/rotate", "tokens/issue"):
            raise TokenConflict("OAuth grant unavailable")
        if response.status_code != 200:
            raise StorageUnavailable(f"OAuth storage API returned HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError:
            raise StorageUnavailable("Invalid OAuth storage API response") from None
        if not isinstance(data, dict) or data.get("site", self.site) != self.site:
            raise StorageUnavailable("Invalid OAuth storage response or site mismatch")
        ack = {
            "tokens/issue": "issued",
            "tokens/rotate": "rotated",
            "tokens/update-binding": "updated",
        }
        if path in ack and data.get(ack[path]) is not True:
            raise StorageUnavailable("OAuth storage write was not acknowledged")
        return data

    def stats(self) -> tuple[int, int, int]:
        data = self.request("GET", "stats")
        names = ("clients", "access_tokens", "refresh_tokens")
        if (
            not data
            or data.get("site") != self.site
            or any(type(data.get(name)) is not int or data[name] < 0 for name in names)
        ):
            raise StorageUnavailable("Invalid OAuth storage stats")
        return data["clients"], data["access_tokens"], data["refresh_tokens"]
