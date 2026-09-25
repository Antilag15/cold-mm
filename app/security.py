"""Request-level protection: CSRF, rate limits, security headers, client IP.

CSRF
    Every state-changing request (POST/PUT/PATCH/DELETE) must carry the
    session's token in an `X-CSRF-Token` header, and when the browser sends an
    `Origin` it must be our own. Pages get the token in a <meta> tag; the JS
    `api()` helper sends it. A cross-site form post can do neither (audit S5).

Rate limits
    Sliding windows kept in memory, keyed by client IP and/or user. The web app
    runs as one process (many threads), so one process's memory is the whole
    picture; behind several processes each would count separately - put the
    limits in Caddy/nginx as well if you scale out.

Headers
    CSP with a per-request nonce, HSTS on https, no framing, no sniffing,
    a strict referrer policy and a minimal permissions policy.
"""
from __future__ import annotations

import hmac
import secrets
import threading
import time
from collections import deque
from functools import wraps
from urllib.parse import urlsplit

from flask import g, request, session

from . import runtime
from .errors import Forbidden, RateLimited

SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
CSRF_EXEMPT = ("/healthz",)


# --------------------------------------------------------------- client IP --
def client_ip() -> str:
    """The caller's address. X-Forwarded-For is only believed for as many hops
    as TRUSTED_PROXIES says sit in front of us (audit S7)."""
    hops = runtime.config.TRUSTED_PROXIES if runtime.config else 0
    if hops:
        forwarded = [p.strip() for p in request.headers.get("X-Forwarded-For", "").split(",")
                     if p.strip()]
        if len(forwarded) >= hops:
            return forwarded[-hops]
    return request.remote_addr or ""


# -------------------------------------------------------------------- CSRF --
def csrf_token() -> str:
    token = session.get("csrf")
    if not token:
        token = session["csrf"] = secrets.token_urlsafe(32)
    return token


def _same_origin(value: str) -> bool:
    base = urlsplit(runtime.config.BASE_URL)
    other = urlsplit(value)
    if (other.scheme, other.netloc) == (base.scheme, base.netloc):
        return True
    # Development convenience: localhost and 127.0.0.1 are the same machine.
    if not runtime.config.IS_PRODUCTION:
        local = {"localhost", "127.0.0.1", "[::1]"}
        return (other.hostname in local and base.hostname in local
                and (other.port or 80) == (base.port or 80))
    return False


def check_csrf() -> None:
    if request.method in SAFE_METHODS or request.path in CSRF_EXEMPT:
        return
    origin = request.headers.get("Origin")
    if origin and origin != "null" and not _same_origin(origin):
        raise Forbidden("Cross-site request refused.", code="bad_origin")
    sent = request.headers.get("X-CSRF-Token", "")
    expected = session.get("csrf", "")
    if not expected or not sent or not hmac.compare_digest(sent, expected):
        raise Forbidden("Your session token is missing or out of date. Refresh the page "
                        "and try again.", code="csrf")


# ------------------------------------------------------------ rate limiting --
class RateLimiter:
    def __init__(self):
        self._hits: dict[tuple, deque] = {}
        self._lock = threading.Lock()
        self._last_prune = time.time()

    def hit(self, key: tuple, limit: int, window: float) -> float:
        """Record a hit; return 0 if allowed, else seconds until it would be."""
        now = time.time()
        with self._lock:
            if now - self._last_prune > 300:
                self._prune(now)
            hits = self._hits.setdefault(key, deque())
            while hits and now - hits[0] >= window:
                hits.popleft()
            if len(hits) >= limit:
                return max(window - (now - hits[0]), 1)
            hits.append(now)
            return 0

    def _prune(self, now: float) -> None:
        self._last_prune = now
        for key in [k for k, v in self._hits.items() if not v or now - v[-1] > 3600]:
            self._hits.pop(key, None)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


limiter = RateLimiter()

# bucket: [(limit, seconds), ...], applied per IP and, when signed in, per user
LIMITS = {
    "auth_request": [(5, 60), (30, 3600)],
    "auth_verify": [(12, 60), (60, 3600)],
    "deal_action": [(40, 60)],
    "deal_create": [(10, 600)],
    "message": [(25, 60)],
    "upload": [(12, 60)],
    "qr": [(60, 60)],
    "read": [(240, 60)],
    "admin": [(240, 60)],
    "admin_chain": [(30, 60)],
    "key_reveal": [(5, 600)],
}


def limit(bucket: str):
    """Decorator: apply LIMITS[bucket] to a view."""
    rules = LIMITS[bucket]

    def decorator(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            if runtime.config and runtime.config.RATE_LIMITS:
                identities = [("ip", client_ip())]
                uid = session.get("uid")
                if uid:
                    identities.append(("user", uid))
                for who in identities:
                    for count, window in rules:
                        wait = limiter.hit((bucket, *who, window), count, window)
                        if wait:
                            raise RateLimited("Too many requests - slow down and try again "
                                              "in a moment.", retry_after=int(wait))
            return view(*args, **kwargs)
        return wrapper
    return decorator


# ----------------------------------------------------------------- headers --
def nonce() -> str:
    if "csp_nonce" not in g:
        g.csp_nonce = secrets.token_urlsafe(18)
    return g.csp_nonce


def apply_headers(response):
    config = runtime.config
    headers = response.headers
    headers.setdefault("X-Content-Type-Options", "nosniff")
    headers.setdefault("X-Frame-Options", "DENY")
    headers.setdefault("Referrer-Policy", "same-origin")
    headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    headers.setdefault("Permissions-Policy",
                       "camera=(), microphone=(), geolocation=(), payment=(), usb=()")
    if config.SECURE_COOKIES:
        headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    if response.mimetype == "text/html":
        # Scripts: our own files plus the one nonce'd config block - no
        # inline handlers anywhere. Styles keep 'unsafe-inline' for style=""
        # attributes, which cannot execute code.
        headers.setdefault("Content-Security-Policy", "; ".join([
            "default-src 'self'",
            f"script-src 'self' 'nonce-{nonce()}'",
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
            "font-src 'self' https://fonts.gstatic.com data:",
            "img-src 'self' data: blob:",
            "connect-src 'self'",
            "frame-ancestors 'none'",
            "base-uri 'self'",
            "form-action 'self'",
            "object-src 'none'",
        ]))
    if request.path.startswith("/api/") and "Cache-Control" not in headers:
        headers["Cache-Control"] = "no-store"
    return response
