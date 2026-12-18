"""ASGI middleware: request IDs, error containment, security headers, CSRF protection and the global API limit.

All pure ASGI rather than BaseHTTPMiddleware: nothing is buffered, no extra task runs per request, and streaming
responses (the data export) pass straight through.

Order, outermost first (see main.py): RequestContext -> TrustedHost -> CanonicalHost -> CSRF -> ApiRateLimit.
RequestContext is outermost so every response, including a 500 it produces itself, carries the security headers.
"""
from __future__ import annotations

import contextvars
import json
import logging
import re
import uuid
from urllib.parse import urlsplit

from starlette.datastructures import Headers, URL
from starlette.types import ASGIApp, Message, Receive, Scope, Send

import ratelimit
from config import settings

log = logging.getLogger("linernotes.security")

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")
_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")  # checked with fullmatch

# Image hosts the app shows pictures from: Spotify's and Deezer's CDNs (artist and album art).
IMAGE_HOSTS = ("https://*.scdn.co", "https://*.spotifycdn.com", "https://*.dzcdn.net")

CONTENT_SECURITY_POLICY = "; ".join((
    "default-src 'self'",
    "script-src 'self'",  # no inline script, no eval, no third-party script (Chart.js is served from /static)
    "style-src 'self'",
    "style-src-attr 'unsafe-inline'",  # style="" attributes the pages generate (bar widths, colors)
    f"img-src 'self' data: blob: {' '.join(IMAGE_HOSTS)}",
    "font-src 'self'",
    "connect-src 'self'",
    "media-src 'none'",
    "object-src 'none'",
    "worker-src 'none'",
    "frame-src 'none'",
    "frame-ancestors 'none'",  # never framed: no clickjacking
    "base-uri 'none'",
    "form-action 'self'",
))

STATIC_HEADERS = (
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),  # reset links and share codes never leak through Referer
    (b"cross-origin-opener-policy", b"same-origin"),
    (b"cross-origin-resource-policy", b"same-origin"),
    (b"permissions-policy",
     b"accelerometer=(), browsing-topics=(), camera=(), geolocation=(), gyroscope=(), magnetometer=(), "
     b"microphone=(), payment=(), usb=()"),
)

# Pages drawn by app.js; their HTML/CSS/JS should be revalidated (cheap 304s) so edits show without a hard refresh.
APP_SECTIONS = {"home", "stats", "habits", "explore", "social", "swipe", "guess"}


def _cache_control(path: str) -> bytes:
    if path.startswith("/api/"):
        return b"no-store"  # personal data: never kept by browsers or shared caches
    return b"no-cache"


async def send_json(send: Send, status: int, detail: str, headers: list[tuple[bytes, bytes]] | None = None) -> None:
    body = json.dumps({"detail": detail}).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                            *(headers or [])]})
    await send({"type": "http.response.body", "body": body})


class RequestContextMiddleware:
    """Tags each request with an ID (echoed as X-Request-ID and put on every log line), adds the security headers
    to every response, and turns an unhandled exception into a logged, generic 500 that leaks no internals."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.csp = CONTENT_SECURITY_POLICY.encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        incoming = Headers(scope=scope).get("x-request-id", "")
        request_id = incoming if _REQUEST_ID.fullmatch(incoming) else uuid.uuid4().hex
        token = request_id_var.set(request_id)
        https = scope.get("scheme") == "https" or settings.https_only
        path = scope.get("path", "")
        started = False

        async def send_with_headers(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                present = {k.lower() for k, _ in message.get("headers", [])}
                extra = [(k, v) for k, v in STATIC_HEADERS if k not in present]
                extra.append((b"x-request-id", request_id.encode()))
                if b"content-security-policy" not in present:
                    extra.append((b"content-security-policy", self.csp))
                if b"cache-control" not in present:
                    extra.append((b"cache-control", _cache_control(path)))
                if https and settings.hsts_max_age:
                    extra.append((b"strict-transport-security",
                                  f"max-age={settings.hsts_max_age}; includeSubDomains".encode()))
                message["headers"] = [*message.get("headers", []), *extra]
            await send(message)

        try:
            await self.app(scope, receive, send_with_headers)
        except Exception:
            log.exception("Unhandled error on %s %s", scope.get("method"), path)
            if started:
                raise  # the response is half sent; nothing better to do than drop the connection
            await send_json(send_with_headers, 500,
                            f"Something went wrong on our side. Please try again. (Reference: {request_id})")
        finally:
            request_id_var.reset(token)


def _origin_of(url: str) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    port = parts.port
    default = {"http": 80, "https": 443}.get(parts.scheme)
    return f"{parts.scheme}://{host}" + (f":{port}" if port and port != default else "")


class CSRFMiddleware:
    """Blocks cross-site requests that change state (OWASP CSRF Prevention Cheat Sheet, defense in depth):

    1. The app's own requests carry `X-Requested-With: LinerNotes`. A plain HTML form can't set a custom header,
       and a cross-origin fetch with one needs a CORS preflight, which this app never grants.
    2. A browser-sent `Origin` must be this site's own origin.
    3. A browser-sent `Sec-Fetch-Site` must be same-origin (or "none": typed by the user). "same-site" is not
       enough: a sibling subdomain is a different party.

    Safe methods (GET/HEAD/OPTIONS) change nothing and pass. The Spotify callback is a GET and is protected by its
    own browser-bound, single-use state instead (see spotify.py)."""

    SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
    HEADER, VALUE = "x-requested-with", "LinerNotes"

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in self.SAFE_METHODS:
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        problem = None
        if headers.get(self.HEADER) != self.VALUE:
            problem = "missing X-Requested-With"
        elif (origin := headers.get("origin")) is not None:
            if settings.is_production and settings.public_origin:
                # Only the public address. The request's own URL is built from the Host header and the proxy's
                # idea of the scheme, and neither should decide what counts as this site.
                allowed = {_origin_of(settings.public_origin)}
            else:  # development: whatever address the app is being used at
                allowed = {_origin_of(str(URL(scope=scope)))}
                if settings.public_origin:
                    allowed.add(_origin_of(settings.public_origin))
            if _origin_of(origin) not in allowed:
                problem = f"Origin {origin[:100]!r}"
        if problem is None and headers.get("sec-fetch-site") not in (None, "same-origin", "none"):
            problem = f"Sec-Fetch-Site {headers.get('sec-fetch-site')!r}"
        if problem:
            log.warning("Blocked a cross-site %s %s (%s)", scope["method"], scope.get("path"), problem)
            await send_json(send, 403, "This request didn't come from the Liner Notes app, so it was blocked.")
            return
        await self.app(scope, receive, send)


class ApiRateLimitMiddleware:
    """A per-IP ceiling on all /api requests (ratelimit.LIMITS["api"]), under the stricter per-route limits."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("path", "").startswith("/api/") and settings.rate_limits_enabled:
            ip = ratelimit.ip_key((scope.get("client") or ("unknown", 0))[0])
            wait = ratelimit.limiter.hit(f"api:{ip}", ratelimit.LIMITS["api"])
            if wait:
                await send_json(send, 429, "Too many requests. Please wait a moment and try again.",
                                [(b"retry-after", str(max(1, int(wait) + 1)).encode())])
                return
        await self.app(scope, receive, send)


class CanonicalHostMiddleware:
    """Local development only. Spotify only accepts 127.0.0.1 redirect URIs, and browsers keep localhost and
    127.0.0.1 cookies apart. So pages opened on localhost:<port> are redirected to the redirect URI's host;
    otherwise you'd come back from Spotify looking logged out. (Production has one public host name, enforced by
    TrustedHostMiddleware, so this never applies there.)"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.want = "" if settings.is_production else urlsplit(settings.spotify_redirect_uri or "").netloc

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (self.want and scope["type"] == "http" and scope["method"] == "GET"
                and not scope.get("path", "").startswith("/api/")):
            want = self.want
            host = Headers(scope=scope).get("host", "")
            if (want and host and host != want and host.split(":")[0] == "localhost"
                    and host.split(":")[1:] == want.split(":")[1:]):
                location = str(URL(scope=scope).replace(netloc=want)).encode()
                await send({"type": "http.response.start", "status": 307,
                            "headers": [(b"location", location), (b"content-length", b"0")]})
                await send({"type": "http.response.body", "body": b""})
                return
        await self.app(scope, receive, send)


# ---------- logging ----------
_SENSITIVE_PARAMS = re.compile(r"(?i)([?&](?:code|state|token|reset|key|friend_key|code_verifier)=)[^&\s\"]*")


def redact_url(text: str) -> str:
    """Replace the values of credential-like query parameters with [REDACTED]."""
    return _SENSITIVE_PARAMS.sub(r"\1[REDACTED]", text)


class RedactAccessLog(logging.Filter):
    """Keeps OAuth codes and other one-time secrets in URLs out of uvicorn's access log."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and len(record.args) >= 3 and isinstance(record.args[2], str):
            args = list(record.args)
            args[2] = redact_url(args[2])
            record.args = tuple(args)
        return True


def install_logging() -> None:
    """Request IDs on every log record, and redacted access logs. Safe to call more than once."""
    factory = logging.getLogRecordFactory()
    if not getattr(factory, "_linernotes", False):
        def record_factory(*args, **kwargs):
            record = factory(*args, **kwargs)
            record.request_id = request_id_var.get()
            return record
        record_factory._linernotes = True
        logging.setLogRecordFactory(record_factory)
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, RedactAccessLog) for f in access.filters):
        access.addFilter(RedactAccessLog())
    app_log = logging.getLogger("linernotes")
    app_log.setLevel(logging.INFO)
    # Under uvicorn nothing configures the root logger, so give the app's loggers a handler of their own. (When
    # something else has, e.g. pytest, records propagate to it instead and aren't printed twice.)
    if not app_log.handlers and not logging.getLogger().handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s [%(request_id)s] %(message)s"))
        app_log.addHandler(handler)
