# tests/factories.py
"""
Builders shared by the suites (TEST-25, TEST-35): a signed-in web client, an
exercise row, a fake Redis, a connection that records SQL, and a fixed clock.

Plain functions and classes, not fixtures, so a test can call them with
arguments. Nothing here imports the web app at module scope: suites for the
pipeline alone use `exercise` without paying for FastAPI.
"""

import base64
import json
from contextlib import contextmanager
from datetime import UTC, date, datetime
from unittest.mock import MagicMock, patch

# ── Web ──────────────────────────────────────────────────────────────────────


def signed_cookie(session: dict) -> str:
    """A session cookie signed as Starlette's SessionMiddleware signs it.

    Real cookies, not a patched middleware: BaseHTTPMiddleware captures its
    `dispatch` when the app is built, so patching AuthMiddleware does nothing."""
    from itsdangerous import TimestampSigner
    from web.deps import get_settings

    payload = base64.b64encode(json.dumps(session).encode("utf-8"))
    return TimestampSigner(get_settings().secret_key).sign(payload).decode("utf-8")


def web_client(session: dict | None = None, *, follow: bool = True, conn=None, **kwargs):
    """A TestClient signed in as `session` (None: a visitor). With no override in
    place `get_db` yields `conn` (a MagicMock), so no route reaches Postgres."""
    from fastapi.testclient import TestClient
    from web.app import app
    from web.deps import get_db

    if conn is not None or get_db not in app.dependency_overrides:
        db = conn if conn is not None else MagicMock()

        async def _db_override():      # must be an async generator to satisfy the dependency
            yield db

        app.dependency_overrides[get_db] = _db_override
    client = TestClient(app, follow_redirects=follow, **kwargs)
    if session is not None:
        client.cookies.set("session", signed_cookie(session))
    return client


def printing_undefined() -> type:
    """A Jinja `Undefined` that may be tested (truth, ==, `default`) but not
    printed, iterated or read into: what `StrictUndefined` is, minus its ban on
    `{% if optional %}`, which the templates rely on."""
    from jinja2 import StrictUndefined, Undefined

    allowed = ("__bool__", "__eq__", "__ne__", "__hash__")
    return type("PrintingUndefined", (StrictUndefined,), {"__slots__": (), **{n: getattr(Undefined, n) for n in allowed}})


# ── Exercises ────────────────────────────────────────────────────────────────


def exercise(name, sets, reps, pct, ref=None, **extra) -> dict:
    """One prescribed exercise as the pipeline passes it around; `extra` adds or
    replaces keys (exercise_order, rpe_target, selection_rationale, complex …)."""
    return {"exercise_name": name, "sets": sets, "reps": reps, "intensity_pct": pct,
            "intensity_reference": ref, **extra}


# ── Redis / SQL doubles ──────────────────────────────────────────────────────


class FakeRedis:
    """The Redis commands the job guard uses, with the TTL each key was set with,
    plus arq's `enqueue_job` (`enqueue_error` / `next_job_id=None` to make it fail)."""

    def __init__(self, **keys):
        self.store = dict(keys)
        self.ttl: dict[str, int | None] = {}
        self.enqueued: list[tuple] = []
        self.next_job_id: str | None = "j2"
        self.enqueue_error: BaseException | None = None
        self.stamp_error: Exception | None = None       # raised by a non-NX `set`

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            return None
        if self.stamp_error is not None and not nx:
            raise self.stamp_error
        self.store[key], self.ttl[key] = value, ex
        return True

    async def get(self, key):
        value = self.store.get(key)
        return value.encode() if isinstance(value, str) else value

    async def delete(self, key):
        return 1 if self.store.pop(key, None) is not None else 0

    async def enqueue_job(self, *args, **kwargs):
        if self.enqueue_error is not None:
            raise self.enqueue_error
        self.enqueued.append((args, kwargs))
        return None if self.next_job_id is None else MagicMock(job_id=self.next_job_id)


class FakeConn:
    """An asyncpg-shaped connection. Rows come from `rules`, [(regex, rows)]: the
    first regex found in the statement answers it (`rows` may be a callable taking
    the arguments). A statement no rule matches returns nothing. Every statement
    is kept in `calls` as (sql, args)."""

    def __init__(self, *rules):
        self.rules = rules
        self.calls: list[tuple[str, tuple]] = []

    def _rows(self, sql, args) -> list[dict]:
        import re
        self.calls.append((sql, args))
        for pattern, rows in self.rules:
            if re.search(pattern, sql, re.S):
                return [dict(r) for r in (rows(*args) if callable(rows) else rows)]
        return []

    async def fetch(self, sql, *args):
        return self._rows(sql, args)

    async def fetchrow(self, sql, *args):
        return next(iter(self._rows(sql, args)), None)

    async def fetchval(self, sql, *args):
        row = next(iter(self._rows(sql, args)), None)
        return next(iter(row.values())) if row else None

    async def execute(self, sql, *args):
        self._rows(sql, args)
        return "OK"

    async def executemany(self, sql, args):
        for a in args:
            self._rows(sql, tuple(a))

    def sent(self, pattern: str) -> list[tuple[str, tuple]]:
        """The recorded statements matching `pattern`."""
        import re
        return [c for c in self.calls if re.search(pattern, c[0], re.S)]


# ── Clock ────────────────────────────────────────────────────────────────────


def _fixed_types(instant: datetime):
    class _DateMeta(type(date)):
        def __instancecheck__(cls, obj):          # a real date is still a date
            return isinstance(obj, date)

    class FixedDate(date, metaclass=_DateMeta):
        @classmethod
        def today(cls):
            return instant.date()                 # the server's clock, in UTC

    class _DatetimeMeta(type(datetime)):
        def __instancecheck__(cls, obj):
            return isinstance(obj, datetime)

    class FixedDatetime(datetime, metaclass=_DatetimeMeta):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

    return FixedDate, FixedDatetime


@contextmanager
def fixed_clock(utc: str, *modules):
    """Stop the clock at `utc` ("2026-03-01T23:30"), on a server running in UTC.

    `shared.timeutil` is always patched, so `today_in_tz` answers each zone's date
    at that instant. `modules` are those whose own module-level `date` / `datetime`
    should read it too: pass the modules under test, to show that a server-clock
    `date.today()` left in one of them gives the wrong day."""
    import shared.timeutil
    instant = datetime.fromisoformat(utc).replace(tzinfo=UTC)
    fixed_date, fixed_datetime = _fixed_types(instant)
    patches = []
    for module in (shared.timeutil, *modules):
        for name, fixed in (("date", fixed_date), ("datetime", fixed_datetime)):
            if isinstance(getattr(module, name, None), type):
                patches.append(patch.object(module, name, fixed))
    for p in patches:
        p.start()
    try:
        yield instant
    finally:
        for p in reversed(patches):
            p.stop()
