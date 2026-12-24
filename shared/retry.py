# shared/retry.py
"""How long to wait before sending a request again (UTIL-14).

Only the arithmetic: which errors are worth a retry, how many attempts and what
to log stay with each caller (LLM calls, embeddings, web fetches).
"""

import math
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime


def parse_retry_after(headers) -> float | None:
    """Seconds a reply's `Retry-After` asks to wait — delta-seconds or an HTTP
    date — or None when it is absent, unreadable or not in the future. Takes any
    mapping (httpx / requests headers, a plain dict) or None."""
    getter = getattr(headers, "get", None)
    if getter is None:
        return None
    value = getter("retry-after") or getter("Retry-After")     # a plain dict is case-sensitive
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(str(value))
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:            # "-0000": UTC, by RFC 5322
            when = when.replace(tzinfo=UTC)
        seconds = (when - datetime.now(UTC)).total_seconds()
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def backoff_delay(attempt: int, retry_after: float | None = None, *,
                  base: float = 2.0, cap: float | None = None) -> float:
    """Seconds to wait after failed attempt number `attempt` (1-based): `base`
    doubled per attempt, at most `cap`, and never less than the server's
    `retry_after` (a caller that won't wait that long checks it first)."""
    delay = base * 2 ** (attempt - 1)
    if cap is not None:
        delay = min(delay, cap)
    return max(delay, retry_after or 0.0)
