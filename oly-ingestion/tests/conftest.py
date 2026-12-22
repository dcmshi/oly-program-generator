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
"""

import os

import pytest

import shared.config  # noqa: E402,F401  (loads .env once)

os.environ["LLM_PROVIDER"] = "anthropic"
for _var in ("LLM_MODEL", "LIGHT_MODEL", "JUDGE_MODEL", "TEMPLATE_MODEL", "VISION_MODEL", "GENERATION_MODEL", "EXPLANATION_MODEL",
             "GENERATION_THINKING", "GENERATION_EFFORT", "EXPLANATION_THINKING", "EXPLANATION_EFFORT",
             "LLM_BASE_URL", "OPENROUTER_PROVIDER_SORT", "FLEX_FALLBACK"):
    os.environ.pop(_var, None)


# Suites that write to the real Postgres and call paid APIs (OpenAI embeddings,
# the LLM). Same list as _LIVE_SUITES in oly-agent/tests/test_config.py.
_LIVE_SUITES = {
    "test_pipeline.py": ("live_db", "live_api"),
    "test_principle_extractor.py": ("live_db", "live_api"),
    "test_structured_loader.py": ("live_db",),
    "test_vector_loader.py": ("live_db", "live_api"),
}
_LIVE_MARKERS = ("live_db", "live_api", "integration")


def pytest_collection_modifyitems(items):
    """A bare `pytest` must not reach Postgres or a paid API (TEST-24): tests
    marked live_db / live_api / integration are skipped unless INTEGRATION_TESTS=1."""
    opted_in = os.environ.get("INTEGRATION_TESTS", "").lower() in ("1", "true")
    skip = pytest.mark.skip(reason="needs a live DB or API keys (set INTEGRATION_TESTS=1)")
    for item in items:
        for marker in _LIVE_SUITES.get(item.path.name, ()):
            item.add_marker(marker)
        if not opted_in and any(item.get_closest_marker(m) for m in _LIVE_MARKERS):
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def _close_cli_spend_ledgers():
    """A paid CLI's main() opens a ledger for the rest of the process
    (`spend.track_cli`); close what a test left open so the next one records nothing."""
    from shared import spend
    before = list(spend._active)
    yield
    spend._active[:] = before
