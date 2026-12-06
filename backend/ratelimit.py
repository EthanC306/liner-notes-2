"""Request rate limiting with GCRA (the generic cell rate algorithm).

GCRA is a leaky bucket expressed as one number per client: the "theoretical arrival time" (TAT) at which the
client's bucket would be empty again. A request is allowed while TAT stays within the burst window, and each
allowed request pushes TAT one emission interval further out. So per key it costs O(1) time and O(1) memory
(a float), allows exactly `limit` requests in a burst, then refills smoothly at limit/period, unlike a fixed
window, which lets a client fire 2x the limit across a window boundary, or a sliding log, which stores every
timestamp.

State is in memory, per process. That's the right trade for this app (a single uvicorn process by default):
it adds no infrastructure and nothing touches the database per request. Limits that must hold across processes,
like login lockout, live in the database instead (see auth.py).
"""
from __future__ import annotations

import ipaddress
import math
import threading
import time
from dataclasses import dataclass
from functools import lru_cache

from fastapi import HTTPException, Request

from config import settings


@dataclass(frozen=True, slots=True)
class Limit:
    limit: int  # requests allowed in a burst...
    period: float  # ...and refilled over this many seconds

    @property
    def interval(self) -> float:
        return self.period / self.limit


# Tuned for real use with headroom; each guards a cost (CPU, Claude tokens, upstream APIs, guessing).
LIMITS: dict[str, Limit] = {
    "api": Limit(600, 60),  # every /api request, per IP: a backstop against floods
    "auth": Limit(10, 60),  # login, signup, reset, key exchange, per IP: password guessing, Argon2 CPU/memory
    "auth-email": Limit(3, 3600),  # reset emails per address: no inbox flooding
    "upload": Limit(12, 3600),  # per IP: parsing a big export is the most expensive thing the app does
    "ai": Limit(30, 600),  # Claude calls (notes, summary), per profile: they cost money
    "chat": Limit(20, 300),  # chat questions, per profile
    "spotify": Limit(10, 60),  # starting a Spotify login, per IP
    "lookup": Limit(60, 60),  # artist photo lookups (up to 40 upstream calls each), per profile
    "public": Limit(120, 60),  # unauthenticated reads (shared mixtapes), per IP
    "demo": Limit(20, 60),  # demo sessions, per IP
    "compare": Limit(30, 60),  # share-code lookups, per profile
    "export": Limit(5, 3600),  # full data exports, per profile
    "write": Limit(120, 60),  # saving mixtapes, tags and other small writes, per profile
}


class RateLimiter:
    """Thread-safe GCRA limiter keyed by arbitrary strings."""

    PRUNE_EVERY = 2048  # calls between sweeps of idle keys

    def __init__(self) -> None:
        self._tat: dict[str, float] = {}
        self._lock = threading.Lock()
        self._calls = 0

    def hit(self, key: str, limit: Limit, *, now: float | None = None) -> float:
        """Count one request. Returns 0.0 if it is allowed, else how many seconds until it would be."""
        now = time.monotonic() if now is None else now
        with self._lock:
            tat = max(self._tat.get(key, now), now)
            allow_at = tat + limit.interval - limit.period  # = tat - (limit - 1) * interval
            if now < allow_at:
                return allow_at - now
            self._tat[key] = tat + limit.interval
            self._calls += 1
            if self._calls % self.PRUNE_EVERY == 0:
                self._prune(now)
            return 0.0

    def _prune(self, now: float) -> None:
        # A key whose TAT has passed is indistinguishable from a new one, so it can go.
        for key in [k for k, tat in self._tat.items() if tat <= now]:
            del self._tat[key]

    def reset(self) -> None:
        with self._lock:
            self._tat.clear()

    def __len__(self) -> int:
        return len(self._tat)


limiter = RateLimiter()


def client_ip(request: Request) -> str:
    """The client's address as uvicorn reports it. Behind a reverse proxy, run uvicorn with --proxy-headers and
    FORWARDED_ALLOW_IPS set to the proxy's address so this is the real client, not the proxy."""
    return request.client.host if request.client else "unknown"


@lru_cache(maxsize=8192)
def ip_key(ip: str) -> str:
    """Whom a per-IP limit counts an address against. An IPv6 client is normally handed a whole /64 network, so
    it could rotate through 2^64 addresses and never hit a per-address limit: IPv6 limits apply per /64.
    IPv4 addresses (including IPv4-mapped IPv6 ones) count individually."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip  # "unknown", or a test client's made-up name
    if addr.version == 6:
        if addr.ipv4_mapped is not None:
            return str(addr.ipv4_mapped)
        return str(ipaddress.IPv6Network((addr, 64), strict=False))
    return str(addr)


def client_key(request: Request) -> str:
    return ip_key(client_ip(request))


def check(bucket: str, key: str) -> None:
    """Raise 429 (with Retry-After) if `key` is over the `bucket` limit."""
    if not settings.rate_limits_enabled:
        return
    wait = limiter.hit(f"{bucket}:{key}", LIMITS[bucket])
    if wait:
        retry = max(1, math.ceil(wait))
        raise HTTPException(429, "Too many requests. Please wait a moment and try again.",
                            headers={"Retry-After": str(retry)})


def by_ip(bucket: str):
    """FastAPI dependency: limit this route per client IP."""
    def dependency(request: Request) -> None:
        check(bucket, client_key(request))
    dependency.__name__ = f"rate_limit_{bucket.replace('-', '_')}_by_ip"
    return dependency
