"""HTTP middleware: correlation-ID (NFR-OBS-1) and security headers (issue #635).

Honors an inbound ``X-Correlation-ID`` (so a request can be traced across the
reverse proxy and the Worker control plane) and otherwise mints one. The value
is bound to the logging context while the app handles the request and while the
server writes its access line or logs an exception that escaped the app, and
echoed back on the response.

The security-headers middleware stamps defence-in-depth headers (CSP,
X-Frame-Options, nosniff, Referrer-Policy, Permissions-Policy) on every response,
and HSTS when the request arrived over HTTPS. ``Cache-Control: no-store`` is not
among them: it is declared by the routes that need it, so it is method-granular
and a rename carries it along (issues #2491, #2587).

The forwarded-scheme middleware sets the request scheme from a trusted proxy's
``X-Forwarded-Proto`` before routing, under ``auth.proxy.*`` (issue #4909).
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable

from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from mc_server_dashboard_api.config import ProxySettings
from mc_server_dashboard_api.docs import SWAGGER_INIT_SCRIPT_CSP_HASH
from mc_server_dashboard_api.http_problem import unhandled_exception_handler
from mc_server_dashboard_api.identity.adapters.client_ip import resolve_scheme
from mc_server_dashboard_api.logging import correlation_id

_HEADER = "X-Correlation-ID"


class CorrelationIdMiddleware:
    """Bind the request's correlation ID for the app and the access line.

    The outermost of the app's own middleware, and pure ASGI: uvicorn writes the
    access line inside the ``send`` of the response start, which leaves through
    this middleware while the ID is bound (issue #4766). A ``BaseHTTPMiddleware``
    unbinds it before the response is sent.

    Every other ``send`` and every ``receive`` reaches uvicorn with the ID
    unbound: finishing a response or resuming the read there schedules the
    connection's next request, which would inherit this request's ID otherwise.

    An exception that leaves the app is logged under the ID too (issue #4907).
    Before the response starts, this middleware answers it with the app's
    catch-all handler, and its answer leaves like any other response. Any other
    exception, a response already started or a client disconnect (issue #2161),
    leaves with the ID still bound, so the server logs it under the ID. The
    server then closes the connection, and its own 500 says ``Connection:
    close``, so no later request on it can inherit the ID.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        cid = Headers(scope=scope).get(_HEADER) or uuid.uuid4().hex
        started = False

        async def receive_unbound() -> Message:
            token = correlation_id.set(None)
            try:
                return await receive()
            finally:
                correlation_id.reset(token)

        async def send_with_id(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                MutableHeaders(scope=message)[_HEADER] = cid
                await send(message)
                return
            token = correlation_id.set(None)
            try:
                await send(message)
            finally:
                correlation_id.reset(token)

        token = correlation_id.set(cid)
        try:
            await self.app(scope, receive_unbound, send_with_id)
        except Exception as exc:
            if started:
                raise
            # Re-raises a client disconnect.
            response = await unhandled_exception_handler(Request(scope), exc)
            await response(scope, receive_unbound, send_with_id)
        correlation_id.reset(token)


class ForwardedSchemeMiddleware:
    """Take the request scheme from a trusted proxy (issue #4909).

    uvicorn reads no proxy header (issue #4767), so behind a TLS proxy the scheme
    is the proxy's ``http`` unless the app takes it from ``X-Forwarded-Proto``.
    The trust is the client IP's (``auth.proxy.*``, SECURITY.md Section 4), and
    the scheme is set in the scope before routing, so a redirect and
    ``request.url`` both see it. HTTP only: nothing reads a websocket's scheme.
    """

    def __init__(self, app: ASGIApp, proxy: ProxySettings) -> None:
        self.app = app
        self.proxy = proxy

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            client = scope.get("client")
            scheme = scope.get("scheme", "http")
            forwarded = resolve_scheme(
                peer_ip=client[0] if client else None,
                scheme=scheme,
                # Every header line, in order: the right-most value counts.
                forwarded_proto=",".join(
                    Headers(scope=scope).getlist("x-forwarded-proto")
                ),
                trust_forwarded_headers=self.proxy.trust_forwarded_headers,
                trusted_proxies=self.proxy.trusted_proxies,
            )
            if forwarded != scheme:
                scope = {**scope, "scheme": forwarded}
        await self.app(scope, receive, send)


async def strip_no_content_body_headers_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Drop the entity-body headers from ``204 No Content`` responses (issue #633).

    A handler that declares ``status_code=204`` and returns ``None`` is rendered
    by the default ``JSONResponse``, which still stamps ``Content-Type:
    application/json`` (and a ``Content-Length``) onto an empty body. A 204 must
    not advertise a representation, so strip both here — centrally, for every
    such route — rather than per handler. Deleting an absent header is a no-op,
    so this is harmless for routes that already return a bare ``Response``.
    """

    response = await call_next(request)
    if response.status_code == 204:
        del response.headers["content-type"]
        del response.headers["content-length"]
    return response


# -- Security headers (issue #635) --

_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: https://cdn.modrinth.com; "
    "frame-ancestors 'none'"
)

# Docs pages (issue #1990): the self-hosted swagger-ui init HTML emitted by
# ``get_swagger_ui_html`` contains a fixed inline ``<script>`` block, which the
# strict ``script-src 'self'`` blocks. A path-scoped relaxation allows exactly
# that one script via its SHA-256 hash source (issue #2154) — narrower than
# ``'unsafe-inline'`` — only on the two docs pages; every other path keeps the
# strict policy. ``img-src`` drops the docs-irrelevant cdn.modrinth.com entry;
# the ``data:`` source permits the inline-SVG favicon.
_DOCS_PATHS = frozenset({"/api/docs", "/api/redoc"})
_DOCS_CSP = (
    "default-src 'self'; "
    f"script-src 'self' '{SWAGGER_INIT_SCRIPT_CSP_HASH}'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "worker-src 'self' blob:; "
    "frame-ancestors 'none'"
)

_PERMISSIONS_POLICY = "camera=(), microphone=(), geolocation=()"


async def security_headers_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Stamp defence-in-depth security headers on every response (issue #635)."""

    response = await call_next(request)

    if request.url.path in _DOCS_PATHS:
        response.headers["Content-Security-Policy"] = _DOCS_CSP
    else:
        response.headers["Content-Security-Policy"] = _CSP
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = _PERMISSIONS_POLICY

    # HSTS only when the request arrived over TLS (directly or via a reverse
    # proxy advertising X-Forwarded-Proto).
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    if proto == "https":
        response.headers["Strict-Transport-Security"] = (
            "max-age=31536000; includeSubDomains"
        )

    return response
