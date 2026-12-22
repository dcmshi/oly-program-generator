# tests/test_web_wiring.py
"""
The web app's wiring, with no Postgres or Redis: the asyncpg pool options
PgBouncer needs (TEST-4), the middleware order (TEST-16) and that every
template compiles in the app's own Jinja environment (TEST-13).
"""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from jinja2 import meta, nodes
from starlette.middleware.sessions import SessionMiddleware
from web import async_db
from web.app import AuthMiddleware, app, templates

# ── TEST-4: pool config ──────────────────────────────────────────────────────


@pytest.fixture
def no_pool(monkeypatch):
    monkeypatch.setattr(async_db, "_pool", None)
    monkeypatch.delenv("DB_COMMAND_TIMEOUT", raising=False)


def test_pool_options_survive_pgbouncer(no_pool):
    pool = AsyncMock()
    with patch("web.async_db.asyncpg.create_pool", new=AsyncMock(return_value=pool)) as create:
        assert asyncio.run(async_db.init_async_pool("postgresql://x", 2, 5)) is pool
        # idempotent: a second call returns the same pool and opens nothing
        assert asyncio.run(async_db.init_async_pool("postgresql://y")) is pool
    assert create.await_count == 1
    kwargs = create.await_args.kwargs
    assert kwargs["statement_cache_size"] == 0        # prepared statements don't survive transaction pooling
    assert kwargs["init"] is async_db._init_connection
    assert kwargs["command_timeout"] == 30
    assert (kwargs["min_size"], kwargs["max_size"]) == (2, 5)
    assert async_db.get_async_pool() is pool

    asyncio.run(async_db.close_async_pool())
    pool.close.assert_awaited_once()
    with pytest.raises(RuntimeError, match="not initialised"):
        async_db.get_async_pool()


def test_command_timeout_is_overridable(no_pool, monkeypatch):
    monkeypatch.setenv("DB_COMMAND_TIMEOUT", "7.5")
    with patch("web.async_db.asyncpg.create_pool", new=AsyncMock()) as create:
        asyncio.run(async_db.init_async_pool("postgresql://x"))
    assert create.await_args.kwargs["command_timeout"] == 7.5


def test_every_connection_registers_the_json_codecs():
    """Without them JSONB arrives as a string ('str' has no attribute 'adherence_pct')."""
    conn = AsyncMock()
    asyncio.run(async_db._init_connection(conn))
    codecs = {c.args[0]: c.kwargs for c in conn.set_type_codec.await_args_list}
    assert set(codecs) == {"json", "jsonb"}
    value = {"adherence_pct": 91.5, "maxes_delta": {"snatch": 2}}
    for kw in codecs.values():
        assert kw["schema"] == "pg_catalog" and kw["format"] == "text"
        assert kw["decoder"](kw["encoder"](value)) == value
        assert json.loads(kw["encoder"](value)) == value


# ── TEST-16: middleware order ────────────────────────────────────────────────

def test_session_middleware_wraps_the_auth_guard():
    """user_middleware is outermost first. The guard reads request.session, so
    SessionMiddleware has to run before it."""
    order = [m.cls for m in app.user_middleware]
    assert order.count(SessionMiddleware) == order.count(AuthMiddleware) == 1
    assert order.index(SessionMiddleware) < order.index(AuthMiddleware), [c.__name__ for c in order]


# ── TEST-13: every template compiles ─────────────────────────────────────────

_TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "web" / "templates"
_TEMPLATES = sorted(p.relative_to(_TEMPLATE_DIR).as_posix() for p in _TEMPLATE_DIR.rglob("*.html"))


def test_the_template_list_is_not_empty():
    assert "base.html" in _TEMPLATES and any(t.startswith("partials/") for t in _TEMPLATES)


@pytest.mark.parametrize("name", _TEMPLATES)
def test_template_compiles(name):
    """Syntax, unknown filters / tests, and includes / extends of missing
    files. Nothing is rendered."""
    env = templates.env
    env.get_template(name)
    source = (_TEMPLATE_DIR / name).read_text(encoding="utf-8")
    tree = env.parse(source)
    refs = {r for r in meta.find_referenced_templates(tree) if r}
    assert refs <= set(_TEMPLATES), f"{name} refers to missing {sorted(refs - set(_TEMPLATES))}"
    # inside an {% if %} Jinja reports an unknown filter only when the branch renders
    unknown = {f.name for f in tree.find_all(nodes.Filter)} - set(env.filters)
    assert not unknown, f"{name} uses unregistered filters {sorted(unknown)}"
