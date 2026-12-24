# web/login_throttle.py
"""Failed logins per username, counted in Redis (SEC-3).

The route's rate limit is per address, so a guesser with many addresses was
never slowed down. This counts wrong passwords per username, known or not (an
unknown one behaving differently would tell which usernames exist).

Without Redis nothing is counted and every login is let through, like the
in-flight guard: an outage must not lock people out, and the per-address limit
still applies.
"""

import asyncio
import hashlib
import logging

from shared.constants import LOGIN_FAILURE_LIMIT, LOGIN_FAILURE_WINDOW_SECONDS

logger = logging.getLogger(__name__)

_REDIS_TIMEOUT_SECONDS = 1.0


def _key(username: str) -> str:
    # hashed: people type their password into the username box
    return f"login_failures:{hashlib.sha256(username.encode()).hexdigest()}"


async def _ask(what: str, call):
    """`call(redis)`'s answer, or None when Redis is missing, slow or down."""
    from web import jobs
    redis = jobs._arq_pool
    if redis is None:
        return None
    try:
        return await asyncio.wait_for(call(redis), _REDIS_TIMEOUT_SECONDS)
    except Exception as e:
        logger.warning(f"Login throttle: could not {what} (login allowed): {e!r}")
        return None


async def is_throttled(username: str) -> bool:
    return int(await _ask("read the failures", lambda r: r.get(_key(username))) or 0) >= LOGIN_FAILURE_LIMIT


async def record_failure(username: str) -> None:
    async def count(redis):
        # one transaction, so the counter can never be left without an expiry;
        # INCR keeps the TTL, so the window runs from the first failure
        async with redis.pipeline(transaction=True) as pipe:
            pipe.set(_key(username), 0, nx=True, ex=LOGIN_FAILURE_WINDOW_SECONDS)
            pipe.incr(_key(username))
            await pipe.execute()
    await _ask("count a failure", count)


async def clear_failures(username: str) -> None:
    await _ask("clear the failures", lambda r: r.delete(_key(username)))
