"""The web API's tailnet ingress (9d-5): request checks and response headers.

Serve is the only way in (the web API listens on 127.0.0.1 in the tailnet node's network
namespace), so these checks are about the browser, not the network:

- ``Host`` must be one of ``BFX_WEBAPI_ALLOWED_HOSTS`` (DNS rebinding); the probes on
  /health and /ready, which bfx-deploy sends to 127.0.0.1 from inside the container, are
  exempt.
- A state-changing request must come from one of those origins (``Origin`` required and
  equal, ``Sec-Fetch-Site`` same-origin when sent) and, when it carries a body, carry JSON,
  so a cross-site form or ``no-cors`` fetch cannot reach a handler. A bodiless DELETE needs
  no content type: the Origin check already stops it.
- There are no pages here (the operator's site is a separate project that calls this API):
  every response gets a sandboxing CSP that renders nothing, and /api/ answers are never
  stored by a cache (they are all private).
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.routing import Match

from bfx_funding_bot.core.auth import LOGIN_HEADER
from bfx_funding_bot.core.security_log import REQUEST_REJECTED, clip, security_event
from bfx_funding_bot.core.settings import IngressSettings

PROBE_PATHS = frozenset({"/health", "/ready"})
API_FALLBACK_PATH = "/api/{rest:path}"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
SAME_SITE_FETCH = frozenset({"same-origin", "none"})
# Everything here is JSON, which a browser must never render as a page.
API_CSP = "sandbox; default-src 'none'; frame-ancestors 'none'"
SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Strict-Transport-Security": "max-age=63072000; includeSubDomains",
}

Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


def _refuse(status: int, detail: str) -> Response:
    return JSONResponse({"detail": detail}, status_code=status)


class IngressMiddleware:
    """Host allowlist and same-origin JSON for state changes; security headers on every
    response. Outermost, so no route answers an unchecked request."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        path = request.url.path
        if path not in PROBE_PATHS:
            refusal = self._check(request)
            if refusal is not None:
                await refusal(scope, receive, send)
                return
        api = path.startswith("/api/")

        async def send_with_headers(message: MutableMapping[str, Any]) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                if api:
                    headers = [(k, v) for k, v in headers if k.lower() != b"cache-control"]
                    headers.append((b"cache-control", b"no-store"))
                headers += [(k.lower().encode(), v.encode()) for k, v in SECURITY_HEADERS.items()]
                headers.append((b"content-security-policy", API_CSP.encode()))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_headers)

    def _check(self, request: Request) -> Response | None:  # noqa: PLR0911
        settings = getattr(request.app.state, "ingress", None)
        if not isinstance(settings, IngressSettings):
            return _refuse(503, "ingress_not_configured")
        host = (request.headers.get("host") or "").rsplit(":", 1)[0].strip().lower()
        if host not in settings.allowed_hosts:
            return _reject(request, 400, "host_not_allowed", "host")
        if request.method in SAFE_METHODS:
            return None
        fetch_site = request.headers.get("sec-fetch-site")
        if fetch_site is not None and fetch_site.lower() not in SAME_SITE_FETCH:
            return _reject(request, 403, "cross_site_refused", "sec-fetch-site")
        origin = request.headers.get("origin")
        if origin is None or origin.lower() not in {f"https://{h}" for h in settings.allowed_hosts}:
            return _reject(request, 403, "cross_site_refused", "origin")
        if _has_body(request):
            media = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
            if media != "application/json":
                return _reject(request, 415, "json_required", "content-type")
        return None


def _reject(request: Request, status: int, reason: str, header: str) -> Response:
    """A refusal of the checks above, logged with the request line, the tailnet login Serve
    forwarded (when the caller has one) and the header that failed with its value."""
    security_event(REQUEST_REJECTED, reason=reason, status=status, method=request.method,
                   path=clip(request.url.path), login=clip(request.headers.get(LOGIN_HEADER)),
                   header=header, value=clip(request.headers.get(header)))
    return _refuse(status, reason)


def _has_body(request: Request) -> bool:
    length = request.headers.get("content-length")
    return "transfer-encoding" in request.headers or (length is not None and length.strip() != "0")


def install_ingress(app: FastAPI) -> None:
    """The ingress middleware and the JSON 404 for unknown API paths. Call after every route."""
    app.add_middleware(IngressMiddleware)

    @app.api_route(API_FALLBACK_PATH, methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"],
                   include_in_schema=False)
    async def no_such_api(request: Request, rest: str) -> Response:
        # A real route on this path with another method: 405, as Starlette would answer.
        if any(getattr(route, "path", None) != API_FALLBACK_PATH
               and route.matches(request.scope)[0] is Match.PARTIAL
               for route in request.app.router.routes):
            return _refuse(405, "method_not_allowed")
        return _refuse(404, "not_found")
