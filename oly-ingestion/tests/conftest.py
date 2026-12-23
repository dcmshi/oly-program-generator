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

It also gates the live suites (TEST-24, TEST-1):

    INTEGRATION_DB=1     the ones that need Postgres; the paid APIs are replaced by
                         a local stub, and a database holding a corpus is refused
    INTEGRATION_PAID=1   the ones that call a paid API
    INTEGRATION_TESTS=1  both, as before
"""

import os
from functools import lru_cache
from unittest.mock import patch

import pytest

import shared.config  # noqa: E402,F401  (loads .env once)

os.environ["LLM_PROVIDER"] = "anthropic"
for _var in ("LLM_MODEL", "LIGHT_MODEL", "JUDGE_MODEL", "TEMPLATE_MODEL", "VISION_MODEL", "GENERATION_MODEL", "EXPLANATION_MODEL",
             "GENERATION_THINKING", "GENERATION_EFFORT", "EXPLANATION_THINKING", "EXPLANATION_EFFORT",
             "LLM_BASE_URL", "OPENROUTER_PROVIDER_SORT", "FLEX_FALLBACK", "ALLOW_SIGNUP", "ADJUDICATOR_MODEL",
             "API_DOCS", "TRUSTED_PROXY_HEADER"):
    os.environ.pop(_var, None)


# Suites that write to the real Postgres and call paid APIs (OpenAI embeddings,
# the LLM). Same list as _LIVE_SUITES in oly-agent/tests/test_config.py.
_LIVE_SUITES = {
    "test_pipeline.py": ("live_db", "live_api"),
    "test_principle_extractor.py": ("live_db", "live_api"),
    "test_structured_loader.py": ("live_db",),
    "test_vector_loader.py": ("live_db", "live_api"),
}
# Of those, the ones whose assertions hold on stubbed replies (stub_api.py).
# test_principle_extractor.py judges what the model extracted, so it stays paid.
_STUBBABLE = ("test_pipeline.py", "test_vector_loader.py")
_LIVE_MARKERS = ("live_db", "live_api", "integration")
MAX_CHUNKS_FOR_STUBBED_RUN = 100


def _on(name: str) -> bool:
    return os.environ.get(name, "").lower() in ("1", "true")


def db_enabled() -> bool:
    return _on("INTEGRATION_TESTS") or _on("INTEGRATION_DB")


def paid_enabled() -> bool:
    return _on("INTEGRATION_TESTS") or _on("INTEGRATION_PAID")


def stubbed() -> bool:
    """A database but no permission to pay: the APIs come from stub_api."""
    return db_enabled() and not paid_enabled()


def skip_reason(file_name: str, markers: set[str]) -> str | None:
    """Why a test with these live markers doesn't run, else None."""
    if "live_db" in markers and not db_enabled():
        return "needs a live DB (set INTEGRATION_DB=1, or INTEGRATION_TESTS=1)"
    if "live_api" in markers and not (paid_enabled() or (stubbed() and file_name in _STUBBABLE)):
        return "calls a paid API (set INTEGRATION_PAID=1, or INTEGRATION_TESTS=1)"
    if "integration" in markers and not (db_enabled() and paid_enabled()):
        return "needs a live DB and API keys (set INTEGRATION_TESTS=1)"
    return None


def pytest_collection_modifyitems(items):
    """A bare `pytest` must not reach Postgres or a paid API (TEST-24)."""
    for item in items:
        for marker in _LIVE_SUITES.get(item.path.name, ()):
            item.add_marker(marker)
        reason = skip_reason(item.path.name, {m for m in _LIVE_MARKERS if item.get_closest_marker(m)})
        if reason:
            item.add_marker(pytest.mark.skip(reason=reason))


@lru_cache(maxsize=1)
def _corpus_size() -> int:
    from shared.config import Settings
    from shared.db import fetch_one, get_connection
    conn = get_connection(Settings().database_url)
    try:
        row = fetch_one(conn, "SELECT count(*) AS n FROM knowledge_chunks")
        return int(row["n"]) if row else 0
    finally:
        conn.close()


def refuse_corpus() -> str | None:
    n = _corpus_size()
    if n <= MAX_CHUNKS_FOR_STUBBED_RUN:
        return None
    return (f"INTEGRATION_DB=1 stores stub embeddings, and this database holds {n} chunks — point DATABASE_URL "
            "at a throwaway database")


@pytest.fixture(scope="session")
def _stub_environment():
    from tests.stub_api import stub_api
    with stub_api() as env:
        yield env


@pytest.fixture(autouse=True)
def _stub_paid_apis(request):
    """Under INTEGRATION_DB=1 alone, send a live suite's clients to the stub."""
    if not stubbed() or not request.node.get_closest_marker("live_db"):
        yield
        return
    if reason := refuse_corpus():
        pytest.fail(reason)
    with patch.dict(os.environ, request.getfixturevalue("_stub_environment")):
        yield


@pytest.fixture(autouse=True)
def _close_cli_spend_ledgers():
    """A paid CLI's main() opens a ledger for the rest of the process
    (`spend.track_cli`); close what a test left open so the next one records nothing."""
    from shared import spend
    before = list(spend._active)
    yield
    spend._active[:] = before
