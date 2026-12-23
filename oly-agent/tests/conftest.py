# tests/conftest.py
"""
Keep the no-key suite independent of the developer's `.env`.

`shared/config.py` loads `oly-ingestion/.env` once at import (dotenv, no
override of existing variables). The dev `.env` sets LLM_PROVIDER and the
model roles (OpenRouter + Kimi / DeepSeek since 2026-09-20), which rewrites
model ids ("claude-sonnet-5" -> "anthropic/claude-sonnet-5") and broke every
test that builds a real Settings(). Import the config so the file is loaded,
then pin the provider to the first-party default and drop the role
overrides; tests that need a provider set it explicitly.

It also gates the live tests, like oly-ingestion/tests/conftest.py:
INTEGRATION_DB=1 for the ones that only need Postgres, INTEGRATION_PAID=1 for the
ones that call a paid API, INTEGRATION_TESTS=1 for both.
"""

import os
import re
import sys

import pytest

import shared.config  # noqa: E402,F401  (loads .env once)

os.environ["LLM_PROVIDER"] = "anthropic"
for _var in ("LLM_MODEL", "LIGHT_MODEL", "JUDGE_MODEL", "TEMPLATE_MODEL", "VISION_MODEL", "GENERATION_MODEL", "EXPLANATION_MODEL",
             "GENERATION_THINKING", "GENERATION_EFFORT", "EXPLANATION_THINKING", "EXPLANATION_EFFORT",
             "LLM_BASE_URL", "OPENROUTER_PROVIDER_SORT", "FLEX_FALLBACK", "ALLOW_SIGNUP", "ADJUDICATOR_MODEL",
             "API_DOCS", "TRUSTED_PROXY_HEADER"):
    os.environ.pop(_var, None)


def _on(name: str) -> bool:
    return os.environ.get(name, "").lower() in ("1", "true")


def pytest_collection_modifyitems(items):
    """A bare `pytest` must not reach Postgres or a paid API (TEST-24)."""
    both = _on("INTEGRATION_TESTS")
    allowed = {"live_db": both or _on("INTEGRATION_DB"), "live_api": both or _on("INTEGRATION_PAID"),
               "integration": both or (_on("INTEGRATION_DB") and _on("INTEGRATION_PAID"))}
    for item in items:
        blocked = [m for m, ok in allowed.items() if not ok and item.get_closest_marker(m)]
        if blocked:
            item.add_marker(pytest.mark.skip(
                reason=f"{' + '.join(blocked)}: set INTEGRATION_DB=1 (Postgres), INTEGRATION_PAID=1 (paid APIs) "
                       "or INTEGRATION_TESTS=1 (both)"))
    # The web fixtures below patch an app that is already loaded. A test that is
    # the first to import it, inside its own body, would run without them.
    if any(re.search(r"\bweb_client\b|^\s*(from|import) web\b", path.read_text(encoding="utf-8"), re.M)
           for path in {item.path for item in items}):
        import web.app  # noqa: F401


@pytest.fixture(autouse=True)
def _program_head_follows_get_program():
    """The action routes read `get_program_head` (PERF-11): it answers with
    whatever a test patched `get_program` to return. A connection that can
    answer (a fake with rows, a real one) gets the real query."""
    pq = sys.modules.get("web.queries.program")
    if pq is None:
        yield
        return
    from unittest.mock import NonCallableMock, patch
    real = pq.get_program_head

    async def head(conn, program_id):
        return await (pq.get_program if isinstance(conn, NonCallableMock) else real)(conn, program_id)
    with patch.object(pq, "get_program_head", head):
        yield


@pytest.fixture(autouse=True)
def _close_cli_spend_ledgers():
    """A paid CLI's main() opens a ledger for the rest of the process
    (`spend.track_cli`); close what a test left open so the next one records nothing."""
    from shared import spend
    before = list(spend._active)
    yield
    spend._active[:] = before


@pytest.fixture(autouse=True)
def _signed_cookies_are_current():
    """Every request looks its login's `session_version` up (SEC-1). On a mocked
    connection the answer is "still valid, not an admin"; a connection that can
    answer (a fake with rows, a real one) is asked. Patch
    `web.auth.load_account` in a test for anything else — the inner patch wins."""
    auth = sys.modules.get("web.auth")
    if auth is None or not hasattr(auth, "load_account"):
        yield
        return
    from unittest.mock import NonCallableMock, patch
    real = auth.load_account

    async def load_account(conn, account_id):
        if isinstance(conn, NonCallableMock):
            return {"session_version": 0, "is_admin": False}
        return await real(conn, account_id)
    with patch.object(auth, "load_account", load_account):
        yield


@pytest.fixture(autouse=True)
def _undefined_template_values_fail():
    """TEST-13: every page any test renders fails on a variable the route forgot
    to pass, instead of printing nothing. Testing one (`{% if error %}`, `==`,
    `| default`) stays allowed: the templates use that for optional values."""
    app = sys.modules.get("web.app")           # only suites that built the web app pay for this
    if app is None:
        yield
        return
    from tests.factories import printing_undefined
    env = app.templates.env
    before, env.undefined = env.undefined, printing_undefined()
    yield
    env.undefined = before
