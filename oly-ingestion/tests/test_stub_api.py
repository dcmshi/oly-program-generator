# tests/test_stub_api.py
"""
The stand-in for the paid APIs that the DB suites use in CI (stub_api.py), driven
by the production clients, and the gate that chooses it. No DB, no keys: the only
socket is a local one.
"""

import math
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from shared.config import Settings
from tests import conftest
from tests.stub_api import MODEL, embed, minimal, stub_api


@pytest.fixture
def settings():
    with stub_api() as env, patch.dict(os.environ, env):
        yield Settings()


def _cos(a, b):
    return sum(x * y for x, y in zip(a, b, strict=True)) / (math.hypot(*a) * math.hypot(*b))


def test_the_production_embedder_talks_to_the_stub(settings):
    from loaders.embedders import make_embedder
    embedder = make_embedder(settings)
    snatch, near, far = embedder.embed_documents(["the snatch pull", "a snatch pull", "bone broth recipe"])
    assert embedder.model_name == MODEL and len(snatch) == settings.embedding_dim
    assert _cos(snatch, near) > _cos(snatch, far) > 0.6        # ranked by shared words, never below the threshold


def test_the_production_llm_client_gets_a_schema_valid_reply(settings):
    from shared.llm import (
        create_llm_client,
        create_message_with_retries,
        json_schema_kwargs,
        message_text,
        parse_llm_json,
    )
    schema = {"type": "object", "additionalProperties": False, "required": ["kind", "items", "n", "note"],
              "properties": {"kind": {"type": "string", "enum": ["prose", "table"]},
                             "items": {"type": "array", "items": {"type": "string"}},
                             "n": {"type": "integer"}, "note": {"type": ["string", "null"]}}}
    client = create_llm_client(settings)
    reply = create_message_with_retries(client, model=settings.light_model, max_tokens=50, spend_role="test",
                                        messages=[{"role": "user", "content": "x"}], **json_schema_kwargs(schema, {}))
    assert parse_llm_json(message_text(reply)) == {"kind": "prose", "items": [], "n": 0, "note": ""}


def test_no_real_key_is_in_reach_of_a_stubbed_run():
    keys = {"OPENAI_API_KEY": "sk-real", "ANTHROPIC_API_KEY": "sk-real", "OPENROUTER_API_KEY": "sk-real",
            "TYPESAFE_API_KEY": "real"}
    with patch.dict(os.environ, keys), stub_api() as env, patch.dict(os.environ, env):
        assert not [k for k in keys if "real" in os.environ[k]]
        s = Settings()
        assert s.llm_base_url.startswith("http://127.0.0.1:") and s.embedding_base_url.startswith("http://127.0.0.1:")


def test_minimal_follows_refs_and_unions():
    schema = {"$defs": {"n": {"type": "number"}}, "type": "object", "required": ["a", "b", "c", "d"],
              "properties": {"a": {"$ref": "#/$defs/n"}, "b": {"anyOf": [{"const": 2}, {"type": "null"}]},
                             "c": {"type": "array", "minItems": 1, "items": {"type": "boolean"}}, "d": {"type": "null"},
                             "optional": {"type": "string"}}}
    assert minimal(schema) == {"a": 0, "b": 2, "c": [False], "d": None}
    assert embed("") == [math.sqrt(2.0), *[0.0] * 255]


# ── The gate ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize(("env", "runs"), [
    ({}, set()),
    ({"INTEGRATION_DB": "1"}, {"structured", "vector"}),               # vector: on the stub
    ({"INTEGRATION_PAID": "1"}, {"classifier"}),
    ({"INTEGRATION_DB": "1", "INTEGRATION_PAID": "1"}, {"structured", "vector", "principle", "classifier"}),
    ({"INTEGRATION_TESTS": "1"}, {"structured", "vector", "principle", "classifier"}),
    ({"INTEGRATION_TESTS": "0"}, set()),
])
def test_what_each_flag_unlocks(monkeypatch, env, runs):
    for flag in ("INTEGRATION_TESTS", "INTEGRATION_DB", "INTEGRATION_PAID"):
        monkeypatch.delenv(flag, raising=False)
    for flag, value in env.items():
        monkeypatch.setenv(flag, value)
    suites = {"structured": ("test_structured_loader.py", {"live_db"}),
              "vector": ("test_vector_loader.py", {"live_db", "live_api"}),
              "principle": ("test_principle_extractor.py", {"live_db", "live_api"}),
              "classifier": ("test_classifier.py", {"live_api"})}
    assert {k for k, (name, markers) in suites.items() if conftest.skip_reason(name, markers) is None} == runs
    assert conftest.stubbed() is (env == {"INTEGRATION_DB": "1"})


def test_a_stubbed_run_refuses_a_database_that_holds_a_corpus(monkeypatch):
    """Its rows would sit beside real embeddings until cleanup, and a crash would leave them there."""
    for chunks, refused in ((0, False), (conftest.MAX_CHUNKS_FOR_STUBBED_RUN + 1, True)):
        conftest._corpus_size.cache_clear()
        monkeypatch.setattr("shared.db.get_connection", lambda url: SimpleNamespace(close=lambda: None))
        monkeypatch.setattr("shared.db.fetch_one", lambda conn, sql, n=chunks: {"n": n})
        assert (conftest.refuse_corpus() is not None) is refused
    conftest._corpus_size.cache_clear()
