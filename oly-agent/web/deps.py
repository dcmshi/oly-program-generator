# web/deps.py
"""FastAPI shared dependencies."""

import ipaddress
import logging

from fastapi import Request
from slowapi import Limiter
from slowapi.util import get_remote_address
from web.async_db import get_async_pool

from shared.config import Settings

logger = logging.getLogger(__name__)

# Singleton — parsed once at startup, not on every request
_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings


def client_address(request: Request) -> str:
    """The rate-limit key: the socket's address, or the client address from
    TRUSTED_PROXY_HEADER when the app sits behind a proxy that sets it (SEC-3).

    Of a list, only the last entry is read: that is the one the proxy itself
    added, everything before it came from the client. Anything that isn't an
    IP address falls back to the socket's."""
    header = get_settings().trusted_proxy_header
    values = request.headers.getlist(header) if header else []
    if values:
        try:
            return str(ipaddress.ip_address(values[-1].rsplit(",", 1)[-1].strip()))
        except ValueError:
            pass
    return get_remote_address(request)


def _init_limiter() -> Limiter:
    """Create rate limiter, using Redis storage if REDIS_URL is configured.

    `in_memory_fallback_enabled` is what actually survives a Redis outage
    (WEB-M9). slowapi and redis-py both connect lazily, so the constructor
    never touches Redis and the try/except below can only catch a malformed
    URI — with REDIS_URL set and Redis down, the first request to ANY limited
    route (login included) raised ConnectionError → 500, even though only
    background generation genuinely needs Redis. With the flag, slowapi marks
    the storage dead on the first error, re-evaluates the same limits against
    per-process in-memory counters, and periodically re-checks the backend so
    it returns to shared counting on its own once Redis is back.
    """
    s = get_settings()
    if s.redis_url:
        try:
            return Limiter(
                key_func=client_address,
                storage_uri=s.redis_url,
                in_memory_fallback_enabled=True,
            )
        except Exception as e:
            logger.warning(f"Redis rate limiter unavailable ({e}), falling back to in-memory")
    return Limiter(key_func=client_address)


limiter = _init_limiter()


async def get_db():
    pool = get_async_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            yield conn
