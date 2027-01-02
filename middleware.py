"""
Security headers and rate limiting middleware.

Implements two related concerns that both live in front of every request:

* **Issue #147 - security headers.** ``SecurityHeadersMiddleware`` adds
  ``X-Content-Type-Options``, ``X-Frame-Options``, ``Referrer-Policy`` and a
  ``Content-Security-Policy`` to every response, including streamed
  ``FileResponse`` downloads and the ``429`` bodies produced below.
* **Issue #146 - rate limiting.** ``RateLimitMiddleware`` applies a tight limit
  to ``/upload`` (one request spawns a job that makes one LibreTranslate call
  per trans-unit, with retries, against an HTTP client capped at
  ``MAX_CONNECTIONS``), a looser default to the read endpoints, and exempts
  ``/health`` entirely so the Docker healthcheck can never throttle itself into
  an unhealthy container.

* **Issue #185 - cross-site request guard.** ``CrossSiteRequestGuardMiddleware``
  refuses state-changing requests that a browser sends on behalf of another
  site. See that class for the exact rules.

All are registered by a single call to :func:`install_middleware`.

Issue #147 originally ruled CSRF protection out because the app had no cookies
and nothing to mutate. Both premises have since lapsed: download history (#28)
issues an anonymous session cookie, and the vocabulary endpoints (#142) mutate
shared state -- a plain cross-site ``multipart/form-data`` POST could replace
the whole vocabulary. Rather than tokens (which would need server-side state or
a double-submit cookie plus JS plumbing for every form), the guard relies on the
fetch-metadata and ``Origin`` headers that browsers attach and pages cannot
forge. See issue #185.
"""
from __future__ import annotations

import logging
import math
import time
from typing import Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from limits import RateLimitItem, parse_many
from limits.strategies import RateLimiter
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from settings import settings

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Security headers (issue #147)
# ---------------------------------------------------------------------------

#: Headers that are identical on every response.
STATIC_SECURITY_HEADERS: Dict[str, str] = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
}

#: Strict policy for the application itself.
#:
#: The UI carries no inline script and no inline style: ``templates/index.html``
#: loads ``/static/app.js`` and ``/static/style.css`` and wires its buttons up
#: with ``addEventListener``, so ``script-src``/``style-src`` need no
#: ``'unsafe-inline'``. ``tests/test_middleware.py`` guards that with a
#: regression test over the template, because re-introducing an inline
#: ``onclick=`` would silently break the page under this policy.
#:
#: ``img-src`` is ``'self' data:`` only. The favicon is served from
#: ``/static/favicon.svg``; the previous external BondIT URL 404d on every
#: page load, and allowing that host bought nothing once it was gone.
#: referenced from the template.
APP_CSP = "; ".join(
    [
        "default-src 'self'",
        "script-src 'self'",
        "style-src 'self'",
        "img-src 'self' data:",
        "font-src 'self'",
        "connect-src 'self'",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ]
)

#: Relaxed policy for the auto-generated API documentation only.
#:
#: FastAPI serves Swagger UI and ReDoc from jsDelivr and bootstraps them with an
#: inline ``<script>``; under ``APP_CSP`` both pages render blank. The relaxation
#: is scoped to :data:`DOCS_PATHS` so it can never apply to the application's own
#: HTML, JSON or download responses. Serving the docs assets locally would let
#: this be dropped -- worth a follow-up, but it is a documentation UI, not the
#: user-facing app.
DOCS_CSP = "; ".join(
    [
        "default-src 'self'",
        "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net",
        "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com",
        "img-src 'self' data: https://cdn.jsdelivr.net https://fastapi.tiangolo.com",
        "font-src 'self' data: https://cdn.jsdelivr.net https://fonts.gstatic.com",
        "worker-src 'self' blob:",
        "connect-src 'self'",
        "object-src 'none'",
        "base-uri 'none'",
        "frame-ancestors 'none'",
    ]
)

#: Paths that render the vendored documentation UIs.
DOCS_PATHS: Tuple[str, ...] = ("/docs", "/redoc", "/docs/oauth2-redirect")


def csp_for_path(path: str) -> str:
    """Return the Content-Security-Policy that applies to ``path``."""
    if path in DOCS_PATHS:
        return DOCS_CSP
    return APP_CSP


class SecurityHeadersMiddleware:
    """
    Pure ASGI middleware that stamps the security headers onto every response.

    Implemented at the ASGI layer rather than as a ``BaseHTTPMiddleware`` so it
    does not buffer or re-wrap streamed responses -- ``/download`` serves files
    through ``FileResponse``, and ``/upload`` hands work to a background task.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        csp = csp_for_path(scope.get("path", ""))

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in STATIC_SECURITY_HEADERS.items():
                    headers[name] = value
                headers["content-security-policy"] = csp
            await send(message)

        await self.app(scope, receive, send_with_headers)


# ---------------------------------------------------------------------------
# Cross-site request guard (issue #185)
# ---------------------------------------------------------------------------

#: Methods that never change state and are therefore never guarded. Every other
#: method (POST, PUT, PATCH, DELETE, ...) is treated as unsafe.
SAFE_METHODS: Tuple[str, ...] = ("GET", "HEAD", "OPTIONS")

#: ``Sec-Fetch-Site`` values that may change state. ``same-origin`` is the app's
#: own UI; ``none`` is a user-initiated navigation (address bar, bookmark), which
#: no other site can trigger. ``same-site`` is deliberately **refused**: it
#: means a different origin on the same registrable domain (a sibling
#: subdomain, or another port), and trusting it would hand write access to
#: every other app under the same domain.
ALLOWED_FETCH_SITES: Tuple[str, ...] = ("same-origin", "none")

_DEFAULT_PORTS: Dict[str, int] = {"http": 80, "https": 443}


def _origin_matches_host(origin: str, host: Optional[str]) -> bool:
    """
    True when ``origin`` names the same host and port the request was sent to.

    Compared on hostname (case-insensitive) and effective port, so an explicit
    default port (``:443`` / ``:80``) on either side matches its omission. The
    scheme is taken from ``Origin``: the ``Host`` header carries none, and
    behind a TLS-terminating proxy the app itself only ever sees ``http``.
    ``Origin: null`` and anything unparsable never match.
    """
    if not host:
        return False
    try:
        parsed_origin = urlsplit(origin)
        parsed_host = urlsplit(f"//{host}")
        scheme = parsed_origin.scheme.lower()
        default_port = _DEFAULT_PORTS.get(scheme)
        origin_port = parsed_origin.port or default_port
        host_port = parsed_host.port or default_port
    except ValueError:
        return False
    if default_port is None or not parsed_origin.hostname:
        return False
    return parsed_origin.hostname == parsed_host.hostname and origin_port == host_port


def is_cross_site_request(method: str, headers: Mapping[str, str]) -> bool:
    """
    Decide whether an unsafe request was sent on behalf of another site.

    ``headers`` must be keyed by lower-case names. In order:

    1. Safe methods are never cross-site for our purposes.
    2. ``Sec-Fetch-Site``, when present, is authoritative. Browsers set it and
       page scripts cannot (it is a forbidden header), and it is unaffected by
       any proxy rewriting ``Host``. Only :data:`ALLOWED_FETCH_SITES` pass.
    3. Without it (older browsers), an ``Origin`` must match the ``Host`` the
       request was sent to.
    4. With neither header the request did not come from a browser page --
       curl, scripts, the test client -- and is allowed. Such callers can set
       any header they like, so there is nothing to defend against there.
    """
    if method.upper() in SAFE_METHODS:
        return False
    fetch_site = headers.get("sec-fetch-site")
    if fetch_site is not None:
        return fetch_site.strip().lower() not in ALLOWED_FETCH_SITES
    origin = headers.get("origin")
    if origin is not None:
        return not _origin_matches_host(origin.strip(), headers.get("host"))
    return False


class CrossSiteRequestGuardMiddleware:
    """
    Pure ASGI middleware that answers ``403`` to cross-site unsafe requests.

    Applies app-wide, so any mutating endpoint added later is covered without
    opting in. Deployment note: the ``Origin`` fallback compares against the
    ``Host`` header as received, so a reverse proxy must preserve it (Caddy does
    by default). Browsers that send ``Sec-Fetch-Site`` -- all current ones --
    never reach that fallback.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        if is_cross_site_request(request.method, request.headers):
            logger.warning(
                "Blocked cross-site %s %s (Sec-Fetch-Site=%s, Origin=%s)",
                request.method,
                request.url.path,
                request.headers.get("sec-fetch-site"),
                request.headers.get("origin"),
            )
            response = JSONResponse(
                status_code=403,
                content={"detail": "Cross-site request blocked"},
            )
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)


# ---------------------------------------------------------------------------
# Rate limiting (issue #146)
# ---------------------------------------------------------------------------

#: Never rate limited. The compose healthcheck polls this every 30s; limiting it
#: would let the container throttle itself into an unhealthy state.
EXEMPT_PATHS: Tuple[str, ...] = ("/health",)

#: The expensive endpoint, limited separately from everything else.
UPLOAD_PATH = "/upload"


def client_identifier(request: Request) -> str:
    """
    Resolve the rate-limit key for a request: the resolved client address.

    Proxy headers are handled **once, by uvicorn**, not here (issue #187).
    uvicorn's ``ProxyHeadersMiddleware`` rewrites ``request.client`` from
    ``X-Forwarded-For`` only when the connecting peer is listed in
    ``FORWARDED_ALLOW_IPS``, and then takes the rightmost *untrusted* hop --
    the address the trusted proxy itself saw. A client-supplied leftmost entry
    therefore never becomes the key, and a peer that is not a trusted proxy is
    keyed on its socket address whatever headers it sends.

    Behind Caddy, set ``FORWARDED_ALLOW_IPS`` to the address Caddy connects
    from; without it every request shares Caddy's address and one bucket.

    This previously parsed ``X-Forwarded-For`` itself when
    ``RATE_LIMIT_TRUST_FORWARDED_FOR`` was set and trusted the leftmost entry,
    which any client can forge. That flag is deprecated and ignored; see
    :func:`install_middleware`.
    """
    return get_remote_address(request)


def build_rate_limit_response(retry_after: int, limit: str) -> JSONResponse:
    """Build the 429 response, always carrying ``Retry-After`` (seconds)."""
    return JSONResponse(
        status_code=429,
        content={"detail": f"Rate limit exceeded: {limit}"},
        headers={"Retry-After": str(retry_after)},
    )


def retry_after_seconds(
    strategy: RateLimiter, item: RateLimitItem, *identifiers: str
) -> int:
    """Seconds until ``item`` lets ``identifiers`` through again (at least 1)."""
    reset_time = strategy.get_window_stats(item, *identifiers).reset_time
    return max(1, math.ceil(reset_time - time.time()))


async def rate_limit_exceeded_handler(
    _request: Request, exc: RateLimitExceeded
) -> JSONResponse:
    """
    Handle ``RateLimitExceeded``.

    :class:`RateLimitMiddleware` returns its 429 directly -- an exception raised
    from middleware never reaches the app's handlers. This exists so that any
    future ``@limiter.limit(...)`` decorator on a route produces the same 429
    shape instead of a 500. Falls back to the full window length, which is the
    conservative answer when the offending key is not in hand.
    """
    item = exc.limit.limit
    return build_rate_limit_response(max(1, item.get_expiry()), str(item))


class RateLimitMiddleware:
    """
    Path-based rate limiting on top of a slowapi :class:`~slowapi.Limiter`.

    slowapi's usual entry point is the ``@limiter.limit(...)`` decorator, which
    requires adding a ``request: Request`` parameter to each route. Matching on
    the path instead keeps the limits declared in one place and leaves the route
    signatures in ``app.py`` untouched, while still using slowapi's configured
    storage and strategy to do the counting.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        rate_limiter: Limiter,
        default_limit: str,
        upload_limit: str,
        exempt_paths: Sequence[str] = EXEMPT_PATHS,
    ) -> None:
        self.app = app
        self.limiter = rate_limiter
        self.exempt_paths = tuple(exempt_paths)
        self.default_items: List[RateLimitItem] = parse_many(default_limit)
        self.upload_items: List[RateLimitItem] = parse_many(upload_limit)

    def rule_for(self, path: str) -> Optional[Tuple[List[RateLimitItem], str]]:
        """Return the limits and bucket name for ``path``, or ``None`` if exempt."""
        if path in self.exempt_paths:
            return None
        if path == UPLOAD_PATH:
            return self.upload_items, "upload"
        return self.default_items, "default"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not settings.rate_limit_enabled:
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        rule = self.rule_for(path)
        if rule is None:
            await self.app(scope, receive, send)
            return

        items, bucket = rule
        key = client_identifier(Request(scope))
        strategy = self.limiter.limiter

        for item in items:
            if not strategy.hit(item, key, bucket):
                retry_after = retry_after_seconds(strategy, item, key, bucket)
                logger.warning(
                    "Rate limit %s exceeded for %s on %s (retry after %ss)",
                    item,
                    key,
                    path,
                    retry_after,
                )
                response = build_rate_limit_response(retry_after, str(item))
                await response(scope, receive, send)
                return

        await self.app(scope, receive, send)


def create_limiter() -> Limiter:
    """Build the slowapi limiter from settings."""
    return Limiter(
        key_func=client_identifier,
        default_limits=[settings.rate_limit_default],
        storage_uri=settings.rate_limit_storage_uri,
        strategy="moving-window",
        headers_enabled=True,
    )


#: Shared limiter. Module level so tests (and any future decorator use) address
#: the same storage the middleware counts into.
limiter = create_limiter()


def reset_rate_limits() -> None:
    """Drop every recorded hit. Used by the test suite to isolate tests."""
    limiter.reset()


def install_middleware(app) -> Limiter:
    """
    Register the security headers and rate limiting middleware on ``app``.

    Starlette runs the most recently added middleware outermost, so the rate
    limiter is added first and the header middleware second: a 429 short-circuits
    the app but still passes back out through the header middleware.
    """
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)
    app.add_middleware(
        RateLimitMiddleware,
        rate_limiter=limiter,
        default_limit=settings.rate_limit_default,
        upload_limit=settings.rate_limit_upload,
    )
    # Inside the header middleware, so a 403 still carries the security headers.
    app.add_middleware(CrossSiteRequestGuardMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)
    if settings.rate_limit_trust_forwarded_for:
        logger.warning(
            "RATE_LIMIT_TRUST_FORWARDED_FOR is deprecated and ignored: it trusted a "
            "client-supplied X-Forwarded-For entry. Set FORWARDED_ALLOW_IPS to your "
            "reverse proxy's address instead so uvicorn resolves the real client."
        )
    logger.info(
        "Middleware installed (rate limiting %s: %s default, %s on %s; %s exempt)",
        "enabled" if settings.rate_limit_enabled else "disabled",
        settings.rate_limit_default,
        settings.rate_limit_upload,
        UPLOAD_PATH,
        ", ".join(EXEMPT_PATHS),
    )
    return limiter
