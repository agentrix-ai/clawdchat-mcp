"""Browser recovery page for direct OAuth authorization errors."""

import json
from typing import Any

from mcp.server.auth.handlers.authorize import AuthorizationHandler
from mcp.server.auth.provider import OAuthAuthorizationServerProvider
from mcp.server.auth.routes import AUTHORIZATION_PATH
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE, RequestBodyLimitMiddleware
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response
from starlette.routing import Route

from .auth_provider import LoginSiteCopy, is_cn_site, jinja_env
from .discovery import mcp_resource_url


def _accepts_html(request: Request) -> bool:
    return any(
        item.partition(";")[0].strip().lower() == "text/html"
        for header in request.headers.getlist("accept")
        for item in header.split(",")
    )


def make_authorize_route(provider: OAuthAuthorizationServerProvider[Any, Any, Any]) -> Route:
    # The SDK route is an ASGI body limiter around AuthorizationHandler. Wrap
    # the public handler inside the same limit so we can reuse its parsed form.
    handler = AuthorizationHandler(provider)

    async def authorize(request: Request) -> Response:
        response = await handler.handle(request)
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
