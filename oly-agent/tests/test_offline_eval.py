# tests/test_offline_eval.py
"""
TEST-27: the retrieval gate on recorded rankings — no corpus, key or embedding.

What it catches: a change to eval/metrics.py, to the gate, to golden.json's labels
or to `compose_session_context`. What it can't: a change to the search itself
(the ranking is fixed). `python -m eval.run_eval` still decides that.

After golden.json is rebuilt: tools/record_eval_fixture.py.
"""

import json
from pathlib import Path

import pytest
from eval import run_eval
from eval.context_diversity import diversity_report
from eval.context_simulate import mean_session_score, session_queries, simulate
from retrieve import ContextDiversityState, fetch_fault_chunks
from tests.recorded_loader import RecordedLoader

from shared.constants import (
    MAX_CHUNKS_PER_SOURCE_IN_CONTEXT,
    MAX_CONTEXT_CHUNKS,
    MAX_FAULT_CHUNKS_IN_CONTEXT,
    VECTOR_SEARCH_DEFAULT_TOP_K,
)

RECORDED = json.loads((Path(__file__).parent / "fixtures" / "recorded_rankings.json").read_text(encoding="utf-8"))
BASELINE = json.loads(run_eval.BASELINE_PATH.read_text(encoding="utf-8"))
EXPECTED = RECORDED["expected"]


@pytest.fixture(scope="module")
def golden():
    return run_eval.load_golden()


@pytest.fixture
def loader(golden):
    return RecordedLoader(RECORDED, golden)


# ── The gate ─────────────────────────────────────────────────────────────────

def test_the_recording_belongs_to_this_golden_set(golden):
    assert RECORDED["meta"]["golden_built_at"] == golden["meta"]["built_at"], \
        "golden.json was rebuilt: re-run tools/record_eval_fixture.py"
    assert set(RECORDED["rankings"]) == {q["id"] for q in golden["queries"]}


def test_the_recorded_ranking_scores_what_it_did(golden, loader):
    """Exact to 4 decimals: a changed metric definition or a relabelled chunk shows here."""
    _, summary, _ = run_eval.evaluate(loader, golden)
    assert {m: summary[m] for m in EXPECTED if m != "diversity"} == \
        {m: v for m, v in EXPECTED.items() if m != "diversity"}
    assert loader.searches == summary["n_queries"] == len(golden["queries"])


def test_the_recorded_ranking_passes_the_gate_and_a_worse_one_fails(golden, loader):
    rows, summary, _ = run_eval.evaluate(loader, golden)
    gated, _ = run_eval.gated_summary(rows, summary, BASELINE)
    assert run_eval.compare_to_baseline(gated, BASELINE) == []

    flipped = {**RECORDED, "rankings": {q: ids[::-1] for q, ids in RECORDED["rankings"].items()}}
    rows, summary, _ = run_eval.evaluate(RecordedLoader(flipped, golden), golden)
    gated, _ = run_eval.gated_summary(rows, summary, BASELINE)
    assert run_eval.compare_to_baseline(gated, BASELINE), "the gate no longer notices a ranking turned upside down"


# ── The composed context ─────────────────────────────────────────────────────

def test_composing_keeps_the_relevance_of_the_raw_ranking(golden, loader):
    from eval.queries import all_queries
    rows, by_kind = run_eval.evaluate_composed(loader, golden, {q["id"]: q for q in all_queries()})
    assert rows and all(len(r["composed_ids"]) == MAX_CONTEXT_CHUNKS for r in rows)      # the caps never starve one
    raw, composed = by_kind["all"]["raw"], by_kind["all"]["composed"]
    assert composed["ndcg_at_k"] >= raw["ndcg_at_k"] - 0.10
    assert composed["max_source_share"] <= raw["max_source_share"]


def _program(golden, loader, state):
    """A four-week accumulation block for an athlete with two faults."""
    week = [q["query"] for q in golden["queries"] if q["id"].startswith("session:accumulation:")]
    assert len(week) == 4

    def search(query):
        return loader.similarity_search(query, top_k=2 * VECTOR_SEARCH_DEFAULT_TOP_K)
    faults = fetch_fault_chunks(loader, ["early_arm_bend", "slow_turnover"], "intermediate", VECTOR_SEARCH_DEFAULT_TOP_K)
    assert faults
    return simulate(week * 4, search, faults, True, state=state)


def test_the_program_state_rotates_chunks_without_costing_a_slot(golden, loader):
    """AUD-3, on real rankings: more distinct chunks, no source more dominant, every slot filled."""
    without = _program(golden, loader, None)
    with_state = _program(golden, loader, ContextDiversityState())
    before, after = diversity_report(without), diversity_report(with_state)
    assert after["slots"] == before["slots"] == 16 * MAX_CONTEXT_CHUNKS
    assert after["distinct_chunks"] > before["distinct_chunks"]
    assert after["max_source_share"] <= before["max_source_share"]
    assert len(after["repeated_chunks"]) < len(before["repeated_chunks"])
    assert mean_session_score(with_state) >= mean_session_score(without) - 0.05
    for session in with_state:
        assert [c["label"] for c in session] == [f"C{i}" for i in range(1, len(session) + 1)]
        assert len({c["id"] for c in session}) == len(session)
        fault = [c for c in session if "fault" in c]
        assert len(fault) == MAX_FAULT_CHUNKS_IN_CONTEXT and session[:len(fault)] == fault
        for group in (fault, session[len(fault):]):
            sources = [c["source_id"] for c in group]
            assert max(map(sources.count, sources)) <= MAX_CHUNKS_PER_SOURCE_IN_CONTEXT


def test_the_recorded_program_reports_the_same_diversity():
    report = diversity_report(RECORDED["sessions"])
    assert {k: report[k] for k in EXPECTED["diversity"]} == EXPECTED["diversity"]
    assert report["sessions"] == len(RECORDED["sessions"])


def test_session_queries_come_in_program_order_from_text_or_json():
    rows = [{"week_number": 2, "day_number": 1, "retrieval_set": json.dumps([{"id": 1, "session_query": "b"}])},
            {"week_number": 1, "day_number": 2, "retrieval_set": None},
            {"week_number": 1, "day_number": 1, "retrieval_set": [{"id": 2}, {"id": 3, "session_query": "a"}]}]
    assert session_queries(rows) == [(1, 1, "a"), (1, 2, None), (2, 1, "b")]
    [[shown], []] = simulate(["q", None], lambda q: [{"id": 9, "source_id": 1, "similarity": 0.8}], [], False)
    assert shown["label"] == "C1" and mean_session_score([[shown], []]) == 0.8 and mean_session_score([[]]) is None
