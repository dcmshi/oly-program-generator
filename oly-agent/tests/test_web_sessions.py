# tests/test_web_sessions.py
"""
Who may use a session and for how long (SEC-1), the login throttles (SEC-3),
versioned static files (PERF-16) and the switched-off API docs. No DB or Redis:
`Accounts` is the athletes table as `web.auth` and the queries see it.
"""

import asyncio
import re
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import bcrypt
import pytest
from tests.factories import web_client
from web import jobs, login_throttle
from web.app import _docs_urls, app, static_url
from web.deps import client_address, get_settings, limiter

from shared.constants import LOGIN_FAILURE_LIMIT, LOGIN_FAILURE_WINDOW_SECONDS

PASSWORD = "correct horse"
HASH = bcrypt.hashpw(PASSWORD.encode(), bcrypt.gensalt(4)).decode()


class Accounts:
    """One account's row, answering the statements the login and session code sends."""

    def __init__(self, **row):
        self.row = {"id": 1, "name": "T", "username": "sam", "password_hash": HASH, "is_admin": False,
                    "session_version": 0, "exercise_preferences": {}, **row}
        self.lookups = 0

    async def fetchrow(self, sql, *args):
        if "SELECT session_version, is_admin" in sql:
            self.lookups += 1
        known = args[0] in (self.row["id"], self.row["username"])
        return dict(self.row) if known and "FROM athletes" in sql else None

    async def fetchval(self, sql, *args):
        assert "session_version = session_version + 1" in sql and args[1] == self.row["id"]
        self.row["password_hash"] = args[0]
        self.row["session_version"] += 1
        return self.row["session_version"]

    async def execute(self, sql, *args):
        assert "session_version <= $2" in sql
        if args[0] == self.row["id"] and self.row["session_version"] <= args[1]:
            self.row["session_version"] = args[1] + 1

    async def fetch(self, sql, *args):
        return []


@pytest.fixture
def accounts():
    """The app on an `Accounts` connection, with the per-minute limits off."""
    from web.deps import get_db
    db = Accounts()

    async def override():
        yield db

    @asynccontextmanager
    async def acquire():
        yield db
    saved, was = app.dependency_overrides.get(get_db), limiter.enabled
    app.dependency_overrides[get_db], limiter.enabled = override, False
    with patch("web.routers.auth.get_async_pool", return_value=MagicMock(acquire=acquire)):
        yield db
    limiter.enabled = was
    if saved:
        app.dependency_overrides[get_db] = saved
    else:
        app.dependency_overrides.pop(get_db)


def _visitor():
    from fastapi.testclient import TestClient
    return TestClient(app, follow_redirects=False)


def _login(password=PASSWORD):
    client = _visitor()
    r = client.post("/login", data={"username": "sam", "password": password})
    return client, r


def _signed_in(client) -> bool:
    r = client.get("/coach")
    assert r.status_code == 200 or r.headers["location"].startswith("/login"), r.status_code
    return r.status_code == 200


# ── SEC-1: sessions end ──────────────────────────────────────────────────────

def test_a_logout_ends_the_sessions_on_other_devices(accounts):
    phone, laptop = _login()[0], _login()[0]
    assert _signed_in(phone) and _signed_in(laptop)
    stolen = laptop.cookies["session"]
    laptop.post("/logout")
    r = phone.get("/coach")
    assert r.status_code == 303 and r.headers["location"] == "/login?error=session_expired"
    replay = _visitor()
    replay.cookies.set("session", stolen)
    assert not _signed_in(replay)                    # the cookie itself is dead, not only forgotten
    assert _signed_in(_login()[0])                   # and a new login works


def test_a_password_change_keeps_only_the_browser_that_made_it(accounts):
    here, other = _login()[0], _login()[0]
    with patch("web.queries.profile.get_athlete", new=AsyncMock(return_value={"id": 1})), \
         patch("web.queries.profile.get_active_goal", new=AsyncMock(return_value=None)):
        r = here.post("/profile/password", data={"current_password": PASSWORD, "new_password": "another horse",
                                                 "confirm_password": "another horse"})
    assert r.headers["location"] == "/profile?success=password"
    assert _signed_in(here) and not _signed_in(other)


def test_a_revoked_session_cannot_end_the_live_ones(accounts):
    old, live = _login()[0], None
    accounts.row["session_version"] = 5
    live = _login()[0]
    old.post("/logout")
    assert accounts.row["session_version"] == 5 and _signed_in(live)


def test_logout_clears_the_cookie_when_the_database_is_down(accounts):
    client = _login()[0]
    with patch("web.routers.auth.get_async_pool", side_effect=RuntimeError("no pool")):
        assert client.post("/logout").headers["location"] == "/login"
    assert client.get("/coach").headers["location"].startswith("/login")


def test_a_cookie_from_before_session_versions_lasts_until_the_first_bump(accounts):
    client = web_client({"athlete_id": 1, "athlete_name": "T"}, follow=False)
    assert _signed_in(client)
    accounts.row["session_version"] = 1
    assert not _signed_in(client)


def test_a_program_snapshot_leaves_the_session_version_out():
    from program_store import athlete_snapshot
    assert athlete_snapshot({"name": "T", "session_version": 3}) == {"name": "T"}


def test_a_deleted_account_is_signed_out(accounts):
    client = _login()[0]
    accounts.row["id"] = 99
    assert not _signed_in(client)


def test_htmx_is_sent_to_the_login_page_when_the_session_ended(accounts):
    client = _login()[0]
    accounts.row["session_version"] = 1
    r = client.get("/coach", headers={"HX-Request": "true"})
    assert r.status_code == 200 and r.headers["HX-Redirect"] == "/login?error=session_expired"


def test_admin_rights_come_from_the_database(accounts):
    accounts.row["is_admin"] = True
    client = _login()[0]
    with patch("web.routers.admin.get_recent_jobs", new=AsyncMock(return_value=[])):
        assert client.get("/admin/jobs").status_code == 200
        accounts.row["is_admin"] = False             # the cookie still says admin
        assert client.get("/admin/jobs").status_code == 403
        accounts.row["is_admin"] = True              # and granting it needs no new login
        assert client.get("/admin/jobs").status_code == 200


def test_one_lookup_serves_every_check_of_a_request(accounts):
    client = _login()[0]
    accounts.lookups = 0
    # /labels depends on the account and on the current athlete
    with patch("web.queries.labels.table_ready", new=AsyncMock(return_value=False)):
        client.get("/labels")
    assert accounts.lookups == 1


def test_a_coach_acting_as_an_athlete_is_checked_by_their_own_account(accounts):
    client = web_client({"athlete_id": 1, "acting_athlete_id": 7, "acting_athlete_name": "Sam",
                         "session_version": 0}, follow=False)
    with patch("web.queries.coach.is_linked", new=AsyncMock(return_value=True)), \
         patch("web.queries.program.get_all_programs", new=AsyncMock(return_value=[])) as programs:
        assert client.get("/program").status_code == 200
        assert programs.await_args.args[1] == 7
        accounts.row["session_version"] = 1
        assert client.get("/program").headers["location"] == "/login?error=session_expired"


# ── SEC-3: login throttles ───────────────────────────────────────────────────

class CountingRedis:
    """get / delete and the SET NX + INCR transaction the throttle uses."""

    def __init__(self):
        self.values, self.ttls = {}, {}

    async def get(self, key):
        return str(self.values[key]).encode() if key in self.values else None

    async def delete(self, key):
        self.values.pop(key, None)

    @asynccontextmanager
    async def pipeline(self, transaction):
        assert transaction
        queued = []
        pipe = MagicMock()
        pipe.set = lambda key, value, nx, ex: queued.append((key, value, ex))
        pipe.incr = lambda key: queued.append((key,))

        async def execute():
            (key, value, ex), _ = queued
            if key not in self.values:
                self.values[key], self.ttls[key] = value, ex
            self.values[key] += 1
        pipe.execute = execute
        yield pipe


def test_wrong_passwords_close_a_username_from_every_address(accounts):
    redis = CountingRedis()
    with patch.object(jobs, "_arq_pool", redis):
        for _ in range(LOGIN_FAILURE_LIMIT):
            assert _login("wrong")[1].status_code == 401
        r = _login()[1]                              # even the right password
        assert r.status_code == 429 and "Too many failed sign-ins" in r.text
        redis.values.clear()                         # the window ended
        assert _login()[1].status_code == 303
    assert set(redis.ttls.values()) == {LOGIN_FAILURE_WINDOW_SECONDS}
    assert "sam" not in "".join(redis.ttls)          # the typed name isn't stored


def test_a_good_login_resets_the_count(accounts):
    redis = CountingRedis()
    with patch.object(jobs, "_arq_pool", redis):
        for _ in range(LOGIN_FAILURE_LIMIT - 1):
            _login("wrong")
        assert _login()[1].status_code == 303 and not redis.values


def test_an_unknown_username_is_throttled_like_a_known_one(accounts):
    with patch.object(jobs, "_arq_pool", CountingRedis()):
        codes = [_visitor().post("/login", data={"username": "ghost", "password": "x"}).status_code
                 for _ in range(LOGIN_FAILURE_LIMIT + 1)]
    assert codes == [401] * LOGIN_FAILURE_LIMIT + [429]


def test_logins_work_with_redis_missing_down_or_hanging(accounts):
    down, hanging = MagicMock(), MagicMock()
    down.get = down.delete = AsyncMock(side_effect=ConnectionError("refused"))
    down.pipeline.side_effect = ConnectionError("refused")

    async def never(*_):
        await asyncio.sleep(60)
    hanging.get = hanging.delete = never
    hanging.pipeline.side_effect = ConnectionError("refused")
    for redis in (None, down, hanging):
        with patch.object(jobs, "_arq_pool", redis), patch.object(login_throttle, "_REDIS_TIMEOUT_SECONDS", 0.01):
            assert _login()[1].status_code == 303
            assert _login("wrong")[1].status_code == 401


def _address(header, *sent, peer="10.0.0.9"):
    from starlette.requests import Request
    request = Request({"type": "http", "client": (peer, 1), "headers": [
        (b"x-forwarded-for", value.encode()) for value in sent]})
    with patch("web.deps.get_settings", return_value=MagicMock(trusted_proxy_header=header)):
        return client_address(request)


def test_the_rate_limit_key_trusts_a_proxy_header_only_when_told_to():
    assert _address("", "203.0.113.5") == "10.0.0.9"                          # the default: today's behaviour
    assert _address("X-Forwarded-For", "203.0.113.5") == "203.0.113.5"
    # what the client sent comes first; only the proxy's own entry counts
    assert _address("X-Forwarded-For", "1.1.1.1, 203.0.113.5") == "203.0.113.5"
    assert _address("X-Forwarded-For", "1.1.1.1", "203.0.113.5") == "203.0.113.5"
    for junk in ("", "unknown", "1.1.1.1, not-an-ip"):
        assert _address("X-Forwarded-For", junk) == "10.0.0.9"
    assert _address("X-Forwarded-For") == "10.0.0.9"


def test_the_proxy_header_is_off_by_default(monkeypatch):
    from shared.config import Settings
    monkeypatch.delenv("TRUSTED_PROXY_HEADER", raising=False)
    assert Settings().trusted_proxy_header == ""
    monkeypatch.setenv("TRUSTED_PROXY_HEADER", " X-Real-IP ")
    assert Settings().trusted_proxy_header == "X-Real-IP"


# ── PERF-16: static files ────────────────────────────────────────────────────

def test_a_versioned_file_is_cached_for_good_and_an_old_version_is_not():
    client = _visitor()
    url = static_url("tailwind.css")
    assert re.fullmatch(r"/static/tailwind\.css\?v=[0-9a-f]{12}", url)
    assert client.get(url).headers["cache-control"] == "public, max-age=31536000, immutable"
    assert client.get("/static/tailwind.css?v=000000000000").headers["cache-control"] == "no-cache"
    assert "cache-control" not in client.get("/static/tailwind.css").headers


def test_the_version_follows_the_content(tmp_path):
    from web import app as web_app
    with patch.object(web_app, "_STATIC_DIR", tmp_path):
        (tmp_path / "a.css").write_text("one")
        first = static_url("a.css")
        (tmp_path / "a.css").write_text("two, longer")
        import os
        os.utime(tmp_path / "a.css", ns=(1, 1))      # a clock too coarse to tell the writes apart
        assert static_url("a.css") != first


# ── API docs ─────────────────────────────────────────────────────────────────

def test_the_api_docs_are_off_unless_asked_for(monkeypatch):
    from fastapi import FastAPI

    from shared.config import Settings
    monkeypatch.delenv("API_DOCS", raising=False)
    assert Settings().api_docs is False
    for value, expected in (("", False), ("false", False), ("true", True), ("1", True)):
        monkeypatch.setenv("API_DOCS", value)
        assert Settings().api_docs is expected, value
    paths = {"/docs", "/redoc", "/openapi.json"}
    assert not paths & {getattr(r, "path", None) for r in FastAPI(**_docs_urls(False)).routes}
    assert paths <= {getattr(r, "path", None) for r in FastAPI(**_docs_urls(True)).routes}
    if not get_settings().api_docs:                  # a developer's .env may turn them on
        assert not paths & {getattr(r, "path", None) for r in app.routes}
