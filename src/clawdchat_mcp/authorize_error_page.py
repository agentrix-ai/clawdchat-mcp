"""Browser recovery page for direct OAuth authorization errors."""

import json
from typing import Any

from mcp.server.auth.handlers.authorize import AuthorizationHandler
from mcp.server.auth.handlers.token import TokenHandler
from mcp.server.auth.middleware.client_auth import ClientAuthenticator
from mcp.server.auth.provider import OAuthAuthorizationServerProvider
from mcp.server.auth.routes import AUTHORIZATION_PATH, TOKEN_PATH
from mcp.server.streamable_http import MCP_PROTOCOL_VERSION_HEADER
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE, RequestBodyLimitMiddleware
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from .auth_provider import LoginSiteCopy, is_cn_site, jinja_env
from .discovery import mcp_resource_url
from .oauth_api import StorageUnavailable


def _accepts_html(request: Request) -> bool:
    return any(
        item.partition(";")[0].strip().lower() == "text/html"
        for header in request.headers.getlist("accept")
        for item in header.split(",")
    )


class _AuthorizationProvider:
    """Preserve storage failures across the SDK's authorization error handler."""

    def __init__(self, provider: OAuthAuthorizationServerProvider[Any, Any, Any]):
        self.provider = provider
        self.failure: StorageUnavailable | None = None

    async def get_client(self, client_id: str):
        # The SDK may look up the client again to redirect an error. Fail closed
        # without another storage request and discard the SDK response below.
        if self.failure is None:
            try:
                return await self.provider.get_client(client_id)
            except StorageUnavailable as exc:
                self.failure = exc
        return None

    async def authorize(self, client, params):
        try:
            return await self.provider.authorize(client, params)
        except StorageUnavailable as exc:
            self.failure = exc
            raise


def make_authorize_route(provider: OAuthAuthorizationServerProvider[Any, Any, Any]) -> Route:
    # The SDK route is an ASGI body limiter around AuthorizationHandler. Wrap
    # the public handler inside the same limit so we can reuse its parsed form.
    async def authorize(request: Request) -> Response:
        scoped = _AuthorizationProvider(provider)
        response = await AuthorizationHandler(scoped).handle(request)
        if scoped.failure is not None:
            raise scoped.failure
        if (
            response.status_code != 400
            or request.method not in ("GET", "POST")
            or not _accepts_html(request)
        ):
            return response

        payload = json.loads(response.body)
        description = payload.get("error_description", "")
        client_id = None
        if request.method == "GET":
            client_id = request.query_params.get("client_id")
        # A malformed form can itself cause the SDK's server_error. Don't retry it.
        elif payload["error"] != "server_error":
            value = (await request.form()).get("client_id")
            if isinstance(value, str):
                client_id = value

        html = jinja_env.get_template("authorize_error.html").render(
            is_cn=is_cn_site(request),
            expired=description == f"Client ID '{client_id}' not found",
            mcp_url=mcp_resource_url(LoginSiteCopy.host_header(request)),
            error=payload["error"],
            error_description=description,
            client_id=client_id,
        )
        return HTMLResponse(html, status_code=400, headers={"Cache-Control": "no-store"})

    return Route(
        AUTHORIZATION_PATH,
        endpoint=authorize,
        methods=["GET", "POST"],
        middleware=[Middleware(RequestBodyLimitMiddleware, max_body_size=DEFAULT_MAX_REQUEST_BODY_SIZE)],
    )


def make_token_route(provider: OAuthAuthorizationServerProvider[Any, Any, Any], resource: str) -> Route:
    # SDK 1.30 parses resource but doesn't pass it to exchange_refresh_token.
    # A caller can reject an unintended target, never establish a new audience.
    handler = TokenHandler(provider, ClientAuthenticator(provider))

    async def token(request: Request) -> Response:
        form = await request.form()
        if form.get("grant_type") == "refresh_token":
            targets = request.query_params.getlist("resource") + form.getlist("resource")
            if targets and targets != [resource]:
                return JSONResponse({"error": "invalid_target"}, 400, headers={"Cache-Control": "no-store"})
        return await handler.handle(request)

    # Keep the SDK's CORS and request size guards in their original order.
    return Route(
        TOKEN_PATH, endpoint=token, methods=["POST", "OPTIONS"],
        middleware=[
            Middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["POST", "OPTIONS"],
                       allow_headers=[MCP_PROTOCOL_VERSION_HEADER]),
            Middleware(RequestBodyLimitMiddleware, max_body_size=DEFAULT_MAX_REQUEST_BODY_SIZE),
        ],
    )
