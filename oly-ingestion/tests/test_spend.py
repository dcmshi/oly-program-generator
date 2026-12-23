# tests/test_spend.py
"""No-key tests for the spend ledger (COST-2): what `shared.spend` records
from LLM and embedding calls, and what an ingest stores of it."""

import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from shared import spend
from shared.llm import (
    BATCH_PRICE_MULTIPLIER,
    create_message_with_retries,
    estimate_cost,
    record_spend,
    response_cost,
    run_message_batch,
)


def _usage(inp=1000, out=200, cost=None, **extra):
    model_extra = {"cost": cost} if cost is not None else {}
    return SimpleNamespace(input_tokens=inp, output_tokens=out, cache_read_input_tokens=0,
                           cache_creation_input_tokens=0, model_extra=model_extra, **extra)


def _message(usage):
    return SimpleNamespace(type="message", content=[], stop_reason="end_turn", usage=usage)


def test_nothing_is_recorded_without_an_open_ledger():
    record_spend("ocr", "moonshotai/kimi-k3", _message(_usage(cost=0.5)))   # no ledger: a no-op
    with spend.track() as ledger:
        pass
    assert ledger.totals()["calls"] == 0 and not spend.recording()


def test_a_wrapped_call_is_filed_under_its_role_at_the_billed_price_and_the_role_is_not_sent():
    client = MagicMock()
    client.messages.create.return_value = _message(_usage(cost=0.0123))
    with spend.track() as ledger:
        create_message_with_retries(client, spend_role="contextualize", model="moonshotai/kimi-k3",
                                    max_tokens=10, messages=[])
    assert "spend_role" not in client.messages.create.call_args.kwargs
    t = ledger.totals()
    assert t["usd"] == pytest.approx(0.0123) and t["calls"] == 1 and t["estimated_calls"] == 0
    assert t["by_role"]["contextualize"]["input_tokens"] == 1000
    assert t["by_model"]["moonshotai/kimi-k3"]["output_tokens"] == 200


def test_without_a_bill_the_rate_table_prices_it_and_says_so():
    model = "claude-haiku-4-5-20251001"
    with spend.track() as ledger:
        record_spend(None, model, _message(_usage()))
    t = ledger.totals()
    assert t["usd"] == pytest.approx(estimate_cost(1000, 200, model), abs=1e-6)
    assert t["estimated_calls"] == 1 and "unlabelled" in t["by_role"]


def test_batch_replies_are_recorded_at_the_batch_price():
    model = "claude-haiku-4-5-20251001"
    client = MagicMock()
    client.messages.batches.create.return_value = SimpleNamespace(id="b1", processing_status="ended")
    ok = SimpleNamespace(type="succeeded", message=_message(_usage()))
    client.messages.batches.results.return_value = [SimpleNamespace(custom_id="a", result=ok)]
    with spend.track() as ledger:
        run_message_batch(client, {"a": {"model": model, "max_tokens": 10, "messages": []}},
                          spend_role="principles", grow=False)
    t = ledger.totals()
    assert t["by_role"]["principles"]["calls"] == 1
    assert t["usd"] == pytest.approx(estimate_cost(1000, 200, model) * BATCH_PRICE_MULTIPLIER, abs=1e-6)


def test_response_cost_prefers_the_bill_then_reads_everything_the_usage_says():
    """UTIL-3: (usd, billed) for one response."""
    sol = "openai/gpt-6.1-sol"
    assert response_cost(_message(_usage(cost=0.5)), sol) == (0.5, True)
    assert response_cost(_message(_usage(cost=0.5)), sol, batch=True) == (0.5, True)      # a bill is already the price
    assert response_cost(SimpleNamespace(), sol) == response_cost(_message(None), sol) == (0.0, False)

    flex, billed = response_cost(_message(_usage()), sol)
    assert not billed and flex == pytest.approx(0.002)
    assert response_cost(_message(_usage(service_tier="standard")), sol)[0] == pytest.approx(2 * flex)
    assert response_cost(_message(_usage()), sol, batch=True)[0] == pytest.approx(flex * BATCH_PRICE_MULTIPLIER)

    cached = SimpleNamespace(input_tokens=0, output_tokens=0, cache_read_input_tokens=1_000_000,
                             cache_creation_input_tokens=1_000_000,
                             cache_creation=SimpleNamespace(ephemeral_1h_input_tokens=1_000_000))
    assert response_cost(_message(cached), "claude-sonnet-5")[0] == pytest.approx(0.2 + 4.0)
    assert response_cost(_message(_usage(inp=100_000, out=0)), "claude-haiku-5-5")[0] == pytest.approx(0.05)   # long prompt


def test_ledgers_nest_and_threads_all_land():
    with spend.track() as outer:
        with spend.track() as inner:
            threads = [threading.Thread(target=record_spend,
                                        args=("ocr", "moonshotai/kimi-k3", _message(_usage(cost=0.001))))
                       for _ in range(20)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        record_spend("judge", "moonshotai/kimi-k3", _message(_usage(cost=0.002)))
    assert inner.totals()["calls"] == 20 and inner.totals()["usd"] == pytest.approx(0.02)
    assert outer.totals()["calls"] == 21 and outer.totals()["usd"] == pytest.approx(0.022)


def test_a_broken_usage_never_fails_the_call():
    with spend.track() as ledger:
        record_spend("ocr", "m", SimpleNamespace(usage=object()))     # no token fields at all
        record_spend("ocr", "m", SimpleNamespace())                     # no usage
    assert ledger.totals()["calls"] <= 1


def test_embeddings_are_priced_from_the_table_billed_or_flagged_unpriced():
    with spend.track() as ledger:
        spend.record_embedding("text-embedding-3-large", SimpleNamespace(prompt_tokens=2_000_000, model_extra={}))
        spend.record_embedding("voyage-x", SimpleNamespace(prompt_tokens=10, model_extra={}))
        spend.record_embedding("cohere-y", SimpleNamespace(prompt_tokens=10, model_extra={"cost": 0.5}))
    t = ledger.totals()
    assert t["by_model"]["text-embedding-3-large"]["usd"] == pytest.approx(0.26)
    assert t["by_model"]["voyage-x"]["unpriced_calls"] == 1 and t["by_model"]["voyage-x"]["usd"] == 0
    assert t["by_model"]["cohere-y"]["usd"] == pytest.approx(0.5)
    assert t["unpriced_calls"] == 1 and t["by_role"]["embed"]["calls"] == 3


def test_the_embedder_records_each_batch():
    from loaders.embedders import _OpenAIStyleEmbedder

    client = MagicMock()
    client.embeddings.create.return_value = SimpleNamespace(
        data=[SimpleNamespace(embedding=[1.0, 0.0])], usage=SimpleNamespace(prompt_tokens=7, model_extra={}))
    emb = _OpenAIStyleEmbedder("text-embedding-3-large", 2, client, send_dimensions=False)
    with spend.track() as ledger:
        emb.embed_documents(["a"])
    assert ledger.totals()["by_role"]["embed"]["input_tokens"] == 7


def test_summary_lists_roles_by_cost():
    with spend.track() as ledger:
        record_spend("ocr", "moonshotai/kimi-k3", _message(_usage(cost=0.3)))
        record_spend("principles", "moonshotai/kimi-k3", _message(_usage(cost=0.6)))
    text = ledger.summary()
    assert text.startswith("Spend: $0.9000 over 2 call(s)")
    assert text.index("principles") < text.index("ocr")
    assert spend.summary({"calls": 0}) == "Spend: no paid calls recorded"


# ── what an ingest stores ────────────────────────────────────────────────────

def _billed_section(section, target, stats, **_kw):
    record_spend("contextualize", "moonshotai/kimi-k3", _message(_usage(cost=0.01)))
    stats["chunks_loaded"] += 1
    return stats


def test_pipeline_ingest_stores_the_run_spend_on_success_and_on_failure(tmp_path):
    from tests.test_pipeline_ingest import _doc, _pipeline, _sections

    p = _pipeline(_sections(3), principle_audit=False, quarantine=False)
    p.sections.process.side_effect = _billed_section
    stats = p.ingest(_doc(tmp_path))
    stored = p.structured_loader.complete_run.call_args.args[1]["spend"]
    assert stored == stats["spend"] and stored["calls"] == 3 and stored["usd"] == pytest.approx(0.03)
    assert not spend.recording()

    p = _pipeline(_sections(1), principle_audit=False, quarantine=False)
    p.sections.process.side_effect = _billed_section
    p.structured_loader.complete_run.side_effect = RuntimeError("db gone")
    with pytest.raises(RuntimeError):
        p.ingest(_doc(tmp_path))
    details = p.structured_loader.fail_run.call_args.kwargs["error_details"]
    assert details["result"]["spend"]["calls"] == 1


def test_web_ingest_stores_each_article_spend():
    from ingest_web import ingest_article

    from tests.test_ingest_web import _ARTICLE, _components, _prose_section, _stats

    comps = _components()
    comps["settings"].validate_chunks = False
    comps["classifier"].classify_sections.return_value = [_prose_section()]
    with patch("ingest_web.SectionProcessor") as sp:
        sp.return_value.process.side_effect = _billed_section
        ingest_article(_ARTICLE, comps, _stats())
    assert comps["structured_loader"].complete_run.call_args.args[1]["spend"]["usd"] == pytest.approx(0.01)


def test_track_cli_records_for_the_rest_of_the_process_and_prints_at_exit(capsys):
    with patch("atexit.register") as register:
        ledger = spend.track_cli()
    try:
        record_spend("relabel", "moonshotai/kimi-k3", _message(_usage(cost=0.25)))
        register.call_args.args[0]()                                    # what atexit would run
        assert "Spend: $0.2500 over 1 call(s)" in capsys.readouterr().out
    finally:
        spend._active.remove(ledger)
