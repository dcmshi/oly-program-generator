# oly-agent/tests/test_config.py
"""
Tests for shared/config.py — Settings working-directory behavior (R9).

Run: PYTHONUTF8=1 uv run pytest tests/test_config.py
"""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from shared.config import Settings


def test_init_does_not_create_dirs():
    # R9: constructing Settings must NOT scatter ./sources and ./logs — only the
    # explicit ingestion entry points should create them.
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "src"
        logs = Path(tmp) / "logs"
        Settings(sources_dir=src, logs_dir=logs)
        assert not src.exists(), "Settings() should not create sources_dir"
        assert not logs.exists(), "Settings() should not create logs_dir"


def test_ensure_working_dirs_creates_them():
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "src"
        logs = Path(tmp) / "logs"
        s = Settings(sources_dir=src, logs_dir=logs)
        s.ensure_working_dirs()
        assert src.exists() and logs.exists()


def test_tzdata_available():
    """INF-M1: without the tzdata package, ZoneInfo silently falls back to UTC
    on Windows and the entire per-athlete timezone feature (W-L5) is inert."""
    from zoneinfo import ZoneInfo
    ZoneInfo("America/New_York")  # raises ZoneInfoNotFoundError if tzdata missing


def test_migration_url_rewrites_only_local_hosts():
    """INF-M3: the PgBouncer 5432→5433 rewrite is for the local compose stack —
    a production DB on the standard port must not be silently redirected."""
    import os
    from unittest.mock import patch as _patch

    sys.path.insert(0, str(Path(__file__).parent.parent / "migrations"))
    from db_url import resolve_migration_url

    with _patch.dict(os.environ, {"DATABASE_URL": "postgresql://u:p@db.prod.internal:5432/app",
                                  "ALEMBIC_DATABASE_URL": ""}):
        url = resolve_migration_url()
    assert ":5433/" not in url, f"non-local host must not be rewritten: {url}"

    with _patch.dict(os.environ, {"DATABASE_URL": "postgresql://oly:oly@localhost:5432/oly_programming",
                                  "ALEMBIC_DATABASE_URL": ""}):
        url = resolve_migration_url()
    assert "localhost:5433/" in url, f"local compose URL must hit Postgres directly: {url}"

    with _patch.dict(os.environ, {"ALEMBIC_DATABASE_URL": "postgresql://x@explicit:5432/db"}):
        url = resolve_migration_url()
    assert url == "postgresql://x@explicit:5432/db", "explicit override must pass through untouched"

    # audit2-L4: userinfo-less localhost URLs must also be rewritten
    with _patch.dict(os.environ, {"DATABASE_URL": "postgresql://localhost:5432/oly_programming",
                                  "ALEMBIC_DATABASE_URL": ""}):
        url = resolve_migration_url()
    assert "localhost:5433/" in url, f"no-userinfo local URL must hit Postgres directly: {url}"


def test_log_env_does_not_override_explicit_args():
    """INF-L8: explicit constructor args must beat LOG_FORMAT/LOG_LEVEL env —
    every other Settings field resolves in that order."""
    import os
    from unittest.mock import patch as _patch

    with _patch.dict(os.environ, {"LOG_FORMAT": "json", "LOG_LEVEL": "DEBUG"}):
        s = Settings(log_format="text", log_level="WARNING")
    assert s.log_format == "text", s.log_format
    assert s.log_level == "WARNING", s.log_level

    with _patch.dict(os.environ, {"LOG_FORMAT": "json", "LOG_LEVEL": "DEBUG"}):
        s2 = Settings()
    assert s2.log_format == "json" and s2.log_level == "DEBUG"


def test_placeholder_secret_key_rejected():
    """INF-L9: a copied-but-unedited .env must not sign sessions with the
    committed public placeholder string."""
    s = Settings(secret_key="change_me_to_a_random_64_char_hex_string")
    assert s.secret_key != "change_me_to_a_random_64_char_hex_string"
    assert s.secret_key, "a random key should replace the rejected placeholder"


# Suites that need Postgres or API keys, so they are in no Makefile list. The
# ingestion conftest skips them on a bare `pytest` unless INTEGRATION_TESTS=1.
_LIVE_SUITES = {
    "oly-agent": set(),
    "oly-ingestion": {"test_pipeline.py", "test_principle_extractor.py", "test_structured_loader.py",
                      "test_vector_loader.py"},
}


def _makefile_suites(text: str, variable: str) -> list[str]:
    import re

    m = re.search(rf"^{variable} := \\\n((?:\t.*\n?)+)", text, re.M)
    assert m, f"{variable} not found in the Makefile"
    return re.findall(r"tests/(test_\w+\.py)", m.group(1))


def test_makefile_runs_all_no_key_suites():
    """INF-M2/M6, TEST-3: every tests/test_*.py is in its Makefile list (CI runs
    those) or is a declared live suite, so a new file can't be orphaned; and
    reset must wait for health."""
    root = Path(__file__).parent.parent.parent
    mk = (root / "Makefile").read_text(encoding="utf-8")
    for subsystem, variable in (("oly-agent", "AGENT_TESTS"), ("oly-ingestion", "INGESTION_TESTS")):
        listed, live = _makefile_suites(mk, variable), _LIVE_SUITES[subsystem]
        on_disk = {p.name for p in (root / subsystem / "tests").glob("test_*.py")}
        assert len(listed) == len(set(listed)), f"{variable} lists a suite twice"
        assert not set(listed) & live, f"{variable} lists a suite that needs a DB or keys"
        orphans = on_disk - set(listed) - live
        assert not orphans, f"add to {variable} (or _LIVE_SUITES if it needs a DB / keys): {sorted(orphans)}"
        gone = (set(listed) | live) - on_disk
        assert not gone, f"{variable} / _LIVE_SUITES name missing files: {sorted(gone)}"
    assert "up -d --wait" in mk, "make reset must wait for container health (INF-M6)"


def test_live_suites_are_guarded_on_a_bare_pytest_run():
    """TEST-24: the conftest guard covers exactly the suites no list runs."""
    import re

    conftest = (Path(__file__).parent.parent.parent / "oly-ingestion" / "tests" / "conftest.py").read_text(encoding="utf-8")
    guard = conftest[conftest.index("_LIVE_SUITES"):]
    assert set(re.findall(r'"(test_\w+\.py)"', guard)) == _LIVE_SUITES["oly-ingestion"]


def test_compose_pins_pgvector_image_version():
    """RAG-L6: the pgvector image must carry an explicit extension version (the
    floating :pg16 tag silently changes the minor; >= 0.8 is needed for
    hnsw.iterative_scan, which RAG-H5 relies on)."""
    import re

    compose = (Path(__file__).parent.parent.parent / "oly-ingestion" / "docker-compose.yml").read_text(encoding="utf-8")
    m = re.search(r"image:\s*pgvector/pgvector:(\d+)\.(\d+)\.(\d+)-pg16", compose)
    assert m, "pgvector image is not pinned to a semver tag"
    assert (int(m.group(1)), int(m.group(2))) >= (0, 8), "pgvector >= 0.8 required for hnsw.iterative_scan"

def test_model_roles_resolve_arg_env_default():
    """Model roles resolve explicit arg > env > default; light_model defaults to a
    Haiku-class model so classifier/context/relabel/grading stop defaulting to Sonnet."""
    import os

    from shared.config import DEFAULT_GENERATION_MODEL, DEFAULT_LIGHT_MODEL, DEFAULT_LLM_MODEL

    saved = {k: os.environ.pop(k, None) for k in ("LLM_MODEL", "LIGHT_MODEL", "GENERATION_MODEL", "EXPLANATION_MODEL", "JUDGE_MODEL")}
    try:
        s = Settings()                          # conftest pins LLM_PROVIDER=anthropic → the Claude defaults
        assert s.llm_model == DEFAULT_LLM_MODEL == "claude-sonnet-5"      # MODEL-1b (2026-09-20)
        assert s.light_model == DEFAULT_LIGHT_MODEL == "claude-haiku-4-5-20251001"
        assert s.judge_model == s.light_model                              # JUDGE-1: blank judge = light model
        # MODEL-1 (2026-09-16 baseline): the agent roles moved to Sonnet 5
        assert s.generation_model == DEFAULT_GENERATION_MODEL == "claude-sonnet-5"
        assert s.explanation_model == DEFAULT_GENERATION_MODEL

        os.environ["LIGHT_MODEL"] = "light-from-env"
        os.environ["GENERATION_MODEL"] = "gen-from-env"
        os.environ["JUDGE_MODEL"] = "judge-from-env"
        s = Settings()
        assert s.light_model == "light-from-env" and s.generation_model == "gen-from-env"
        assert s.judge_model == "judge-from-env"
        assert s.explanation_model == DEFAULT_GENERATION_MODEL  # untouched role keeps its default

        s = Settings(light_model="explicit", generation_model="explicit-gen")
        assert s.light_model == "explicit" and s.generation_model == "explicit-gen"
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v

def test_thinking_and_effort_settings_resolve_arg_env_default():
    import os
    keys = ("GENERATION_THINKING", "GENERATION_EFFORT", "EXPLANATION_THINKING", "EXPLANATION_EFFORT")
    saved = {k: os.environ.pop(k, None) for k in keys}
    try:
        s = Settings()
        # thinking defaults to disabled on both agent roles (MODEL-1): adaptive
        # thinking on Sonnet 5 spent the whole 4,096 budget before any text
        assert (s.generation_thinking, s.generation_effort) == ("disabled", "")
        assert (s.explanation_thinking, s.explanation_effort) == ("disabled", "")
        assert s.explanation_max_tokens == 2048

        os.environ["GENERATION_THINKING"] = "disabled"
        os.environ["GENERATION_EFFORT"] = "low"
        s = Settings()
        assert (s.generation_thinking, s.generation_effort) == ("disabled", "low")
        assert s.explanation_thinking == "disabled"    # untouched role keeps its default

        s = Settings(generation_thinking="adaptive")
        assert s.generation_thinking == "adaptive"      # explicit arg beats env
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v


def test_openrouter_provider_rewrites_model_ids_and_picks_the_key():
    """LLM_PROVIDER=openrouter routes the same Anthropic-SDK calls through
    OpenRouter: model roles become OpenRouter ids, the client uses
    OPENROUTER_API_KEY + the OpenRouter base URL, and Message Batches are off."""
    import os
    from unittest.mock import patch

    from shared.llm import OPENROUTER_BASE_URL, create_llm_client, supports_batches

    saved = {k: os.environ.pop(k, None) for k in ("LLM_PROVIDER", "OPENROUTER_API_KEY", "LLM_BASE_URL", "TEMPLATE_MODEL",
                                                  "VISION_MODEL", "LLM_MODEL", "LIGHT_MODEL", "GENERATION_MODEL", "EXPLANATION_MODEL")}
    try:
        s = Settings()
        # OpenRouter is the default provider (2026-09-22), with the open-model roles
        assert s.llm_provider == "openrouter" and not supports_batches(s)
        # templates on GPT-6.1 Sol since 2026-10-12, principles stay on Kimi K3
        assert s.llm_model == "moonshotai/kimi-k3" and s.template_model == "openai/gpt-6.1-sol"
        # generation + explanation on GPT-6.1 Sol since 2026-10-11 (MODEL-3): generates
        # at adaptive + medium; explains "disabled" (→ adaptive + low in thinking_kwargs)
        assert s.generation_model == s.explanation_model == "openai/gpt-6.1-sol"
        assert (s.generation_thinking, s.generation_effort) == ("adaptive", "medium")
        assert (s.explanation_thinking, s.explanation_effort) == ("disabled", "")
        assert s.light_model == "deepseek/deepseek-v4.1-flash" and s.judge_model == "z-ai/glm-5.3-flash"
        # vision OCR on Sol since 2026-10-12 (OCR-ROLE), independent of LLM_MODEL
        assert s.vision_model == "openai/gpt-6.1-sol"
        os.environ["LLM_MODEL"] = "z-ai/glm-5.3"
        assert Settings().vision_model == "openai/gpt-6.1-sol"
        os.environ["VISION_MODEL"] = "claude-sonnet-5"
        assert Settings().vision_model == "anthropic/claude-sonnet-5"
        assert Settings(vision_model="google/gemini-3.8-flash").vision_model == "google/gemini-3.8-flash"
        os.environ.pop("VISION_MODEL")
        os.environ.pop("LLM_MODEL")

        os.environ["LLM_PROVIDER"] = "anthropic"
        s = Settings()
        assert s.llm_provider == "anthropic" and supports_batches(s)
        assert s.llm_model == "claude-sonnet-5" and s.judge_model == s.light_model   # Claude defaults kept
        assert s.vision_model == s.llm_model                         # no OpenRouter → OCR stays on llm_model
        assert s.template_model == s.llm_model                       # … and so do templates

        os.environ["LLM_PROVIDER"] = "openrouter"
        os.environ["OPENROUTER_API_KEY"] = "sk-or-test"
        os.environ["LLM_MODEL"] = "claude-sonnet-5"
        os.environ["LIGHT_MODEL"] = "claude-haiku-4-5-20251001"
        os.environ["GENERATION_MODEL"] = os.environ["EXPLANATION_MODEL"] = "claude-sonnet-5"
        s = Settings()
        assert s.llm_model == "anthropic/claude-sonnet-5"             # Claude ids rewritten to OpenRouter's
        assert s.light_model == "anthropic/claude-haiku-4.5"          # dated snapshot dropped, dotted minor
        assert s.generation_model == s.explanation_model == "anthropic/claude-sonnet-5"
        assert s.template_model == "openai/gpt-6.1-sol"             # blank TEMPLATE_MODEL → Sol under openrouter
        os.environ["TEMPLATE_MODEL"] = "claude-sonnet-5"
        os.environ["LLM_MODEL"] = "moonshotai/kimi-k3"
        s = Settings()
        assert s.llm_model == "moonshotai/kimi-k3" and s.template_model == "anthropic/claude-sonnet-5"
        os.environ.pop("TEMPLATE_MODEL")
        os.environ.pop("LLM_MODEL")
        with patch("anthropic.Anthropic") as client_cls:
            create_llm_client(s)
        assert client_cls.call_args.kwargs == {"api_key": "sk-or-test", "base_url": OPENROUTER_BASE_URL,
                                           "timeout": 300.0, "max_retries": 0}   # our wrapper owns retries

        os.environ["LLM_BASE_URL"] = "https://proxy.example/api"
        with patch("anthropic.Anthropic") as client_cls:
            create_llm_client(Settings())
        assert client_cls.call_args.kwargs["base_url"] == "https://proxy.example/api"

        os.environ.pop("OPENROUTER_API_KEY")
        try:
            create_llm_client(Settings())
            raise AssertionError("expected ValueError without OPENROUTER_API_KEY")
        except ValueError as e:
            assert "OPENROUTER_API_KEY" in str(e)

        os.environ["LLM_PROVIDER"] = "bogus"
        try:
            Settings()
            raise AssertionError("expected ValueError for an unknown provider")
        except ValueError:
            pass
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v


def test_openrouter_provider_sort_routes_every_call():
    """OPENROUTER_PROVIDER_SORT (default "price", MODEL-3) becomes OpenRouter's
    `provider` body field with require_parameters on every create; "none" and
    the anthropic provider send nothing extra; an unknown sort is rejected."""
    import os
    from unittest.mock import MagicMock, patch

    from shared.llm import create_llm_client, create_message_with_retries, openrouter_routing, request_extras

    assert Settings(llm_provider="openrouter", openrouter_api_key="k").openrouter_provider_sort == "price"
    assert openrouter_routing("price") == {"provider": {"sort": "price", "require_parameters": True}}
    assert openrouter_routing("none") == openrouter_routing("") == {}
    try:
        Settings(openrouter_provider_sort="cheapest")
        raise AssertionError("expected ValueError for an unknown sort")
    except ValueError:
        pass

    with patch("anthropic.Anthropic"):
        client = create_llm_client(Settings(llm_provider="openrouter", openrouter_api_key="k",
                                            openrouter_provider_sort="throughput"))
    assert request_extras(client) == {"extra_body": {"provider": {"sort": "throughput", "require_parameters": True,
                                                                  "ignore": ["inference-net"]}}}
    create_message_with_retries(client, model="m", max_tokens=1, messages=[])
    assert client.messages.create.call_args.kwargs["extra_body"]["provider"]["sort"] == "throughput"

    saved = os.environ.get("OPENROUTER_PROVIDER_SORT")
    os.environ["OPENROUTER_PROVIDER_SORT"] = "none"
    try:
        with patch("anthropic.Anthropic"):
            client = create_llm_client(Settings(llm_provider="openrouter", openrouter_api_key="k"))
        # no sort, but the ignore list still applies
        assert request_extras(client) == {"extra_body": {"provider": {"ignore": ["inference-net"]}}}
    finally:
        os.environ.pop("OPENROUTER_PROVIDER_SORT")
        if saved is not None:
            os.environ["OPENROUTER_PROVIDER_SORT"] = saved

    with patch("anthropic.Anthropic"):
        client = create_llm_client(Settings(llm_provider="anthropic", anthropic_api_key="k"))
    create_message_with_retries(client, model="m", max_tokens=1, messages=[])
    assert "extra_body" not in client.messages.create.call_args.kwargs
    assert request_extras(MagicMock()) == {}          # test doubles never grow an extra_body


def test_openrouter_provider_ignore_keeps_a_broken_endpoint_out():
    """OPENROUTER_PROVIDER_IGNORE (default inference-net: its fp4 Kimi K3 answered
    template sections with an empty program on 2026-10-12) rides on every
    OpenRouter call as provider.ignore; a comma list, "none" clears it."""
    import os

    from shared.llm import openrouter_routing

    assert openrouter_routing("price", "a, b,") == {"provider": {"sort": "price", "require_parameters": True,
                                                                 "ignore": ["a", "b"]}}
    assert openrouter_routing("none", ["x"]) == {"provider": {"ignore": ["x"]}}
    assert openrouter_routing("price", "none") == openrouter_routing("price")
    assert openrouter_routing("none", "") == {}
    saved = os.environ.pop("OPENROUTER_PROVIDER_IGNORE", None)
    try:
        assert Settings(llm_provider="openrouter", openrouter_api_key="k").openrouter_provider_ignore == "inference-net"
        os.environ["OPENROUTER_PROVIDER_IGNORE"] = "none"
        assert Settings(llm_provider="openrouter", openrouter_api_key="k").openrouter_provider_ignore == "none"
    finally:
        os.environ.pop("OPENROUTER_PROVIDER_IGNORE", None)
        if saved is not None:
            os.environ["OPENROUTER_PROVIDER_IGNORE"] = saved


def test_reasoning_defaults_follow_the_default_model_only():
    """Sol's adaptive + medium comes with the default generation model; a model
    picked by env keeps thinking disabled, and an explicit setting wins."""
    s = Settings(llm_provider="openrouter", openrouter_api_key="k", generation_model="moonshotai/kimi-k3")
    assert (s.generation_thinking, s.generation_effort) == ("disabled", "")
    s = Settings(llm_provider="openrouter", openrouter_api_key="k", generation_effort="high")
    assert (s.generation_thinking, s.generation_effort) == ("adaptive", "high")
    s = Settings(llm_provider="anthropic", anthropic_api_key="k")
    assert s.generation_model == "claude-sonnet-5" and s.generation_thinking == "disabled"


def test_blank_env_vars_fall_back_to_the_defaults():
    """BUG-65: a `LLM_MODEL=` line resolved to "" and the model id became "anthropic/"."""
    import os
    from unittest.mock import patch

    names = ("EMBEDDING_PROVIDER", "EMBEDDING_MODEL", "LLM_PROVIDER", "LLM_MODEL", "LIGHT_MODEL", "JUDGE_MODEL",
             "TEMPLATE_MODEL", "VISION_MODEL", "GENERATION_MODEL", "EXPLANATION_MODEL", "GENERATION_THINKING",
             "GENERATION_EFFORT", "EXPLANATION_THINKING", "OPENROUTER_PROVIDER_SORT", "OPENROUTER_PROVIDER_IGNORE",
             "FLEX_FALLBACK", "LOG_FORMAT", "LOG_LEVEL", "ADJUDICATOR_MODEL")
    with patch.dict(os.environ):
        for name in names:
            os.environ.pop(name, None)
        unset = Settings(secret_key="k")
        for blank in ("", "  "):
            os.environ.update(dict.fromkeys(names, blank))
            assert Settings(secret_key="k") == unset
    assert unset.llm_model == "moonshotai/kimi-k3" and unset.embedding_model == "text-embedding-3-large"


def test_adjudicator_model_resolves_under_both_providers():
    """REFAC-50: the harness defaults were OpenRouter ids, which fail on the first-party API."""
    import os
    from unittest.mock import patch

    with patch.dict(os.environ):
        os.environ.pop("ADJUDICATOR_MODEL", None)
        assert Settings(llm_provider="anthropic").adjudicator_model == "claude-opus-5-5"
        assert Settings(llm_provider="openrouter").adjudicator_model == "anthropic/claude-opus-5.5"
        os.environ["ADJUDICATOR_MODEL"] = "claude-opus-5-6"
        assert Settings(llm_provider="openrouter").adjudicator_model == "anthropic/claude-opus-5.6"
        assert Settings(adjudicator_model="x/y").adjudicator_model == "x/y"


def test_llm_client_wraps_the_sdk_with_its_routing_and_flex_policy():
    """REFAC-11: typed fields, not attributes hung on the SDK client."""
    from unittest.mock import patch

    from shared.llm import LLMClient, create_llm_client

    with patch("anthropic.Anthropic") as sdk:
        client = create_llm_client(Settings(llm_provider="openrouter", openrouter_api_key="k", flex_fallback="fail"))
    assert isinstance(client, LLMClient) and client.sdk is sdk.return_value
    assert client.messages is sdk.return_value.messages
    assert client.flex_fallback == "fail" and client.openrouter_routing["provider"]["sort"] == "price"
    with patch("anthropic.Anthropic"):
        assert create_llm_client(Settings(llm_provider="anthropic", anthropic_api_key="k")).openrouter_routing == {}


def test_importing_the_llm_helpers_does_not_load_the_sdk():
    """PERF-23: Settings pulls shared.llm into the web process, which never calls an LLM."""
    import subprocess
    import sys

    code = "import sys, shared.config, shared.llm; shared.config.Settings(); print('anthropic' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"


def test_flex_fallback_policy_resolves_and_validates():
    import os
    saved = os.environ.pop("FLEX_FALLBACK", None)
    try:
        assert Settings().flex_fallback == "ask"                     # confirm before paying standard (2026-10-12)
        os.environ["FLEX_FALLBACK"] = "Standard"
        assert Settings().flex_fallback == "standard"
        assert Settings(flex_fallback="fail").flex_fallback == "fail"
        try:
            Settings(flex_fallback="maybe")
            raise AssertionError("expected ValueError")
        except ValueError as e:
            assert "FLEX_FALLBACK" in str(e)
    finally:
        os.environ.pop("FLEX_FALLBACK", None)
        if saved is not None:
            os.environ["FLEX_FALLBACK"] = saved
