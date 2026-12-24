"""Transport for hosted OAuth storage. Also used for deploy preflight."""

from typing import Any

import httpx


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
        try:
            response = self.client.request(method, path, params=params, json=body)
        except httpx.HTTPError:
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
