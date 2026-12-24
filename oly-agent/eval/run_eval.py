#!/usr/bin/env python3
"""
Score the live retriever against golden.json under production settings (RAG-M6).

    cd oly-agent
    PYTHONUTF8=1 uv run python -m eval.run_eval                    # report + compare with baseline.json
    PYTHONUTF8=1 uv run python -m eval.run_eval --update-baseline  # accept the current numbers
    PYTHONUTF8=1 uv run python -m eval.run_eval --dense-only       # ablation: hybrid off
    PYTHONUTF8=1 uv run python -m eval.run_eval --hybrid --lexical-weight 0.2   # fusion sweep
    PYTHONUTF8=1 uv run python -m eval.run_eval --rerank           # + listwise LLM rerank (~$0.03)
    PYTHONUTF8=1 uv run python -m eval.run_eval --composed         # score what the session prompt sees (EVAL-1)

Needs the corpus DB and OPENAI_API_KEY (query embeddings). Exits 1 when a
gated summary metric (GATED_METRICS: nDCG@k and grade-2 recall normalised by
min(k, relevant)) drops more than REGRESSION_TOLERANCE below the baseline, so it
can gate a change: run it before and after, or in CI under INTEGRATION_TESTS=1.
Plain recall@k and MRR are reported but not gated — the golden set has ~16
relevant chunks per query, which caps recall@5 near 0.3 and pins MRR at 0.93+
(AUD-3), so neither can register a ranking change.

`--composed` (EVAL-1) scores the session-shaped queries the way the prompt
receives them: each program's sessions are replayed in (week, day) order,
each one composed from the production candidate list
(`retrieve.search_session_candidates`) by `compose_session_context` with one
`ContextDiversityState` per program, and the composed MAX_CONTEXT_CHUNKS are
scored, next to the raw top MAX_CONTEXT_CHUNKS of the same search. It is a
report, not a gate: there is no composed baseline yet.

golden.json is produced by eval/build_golden.py (LLM-graded, run once per corpus
change). Without it this script only prints the query set.
"""

import argparse
import json
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent

from eval import runs
from eval.metrics import score_query, summarize

from shared.constants import (
    HYBRID_SEARCH_ENABLED,
    MAX_CONTEXT_CHUNKS,
    RERANK_ENABLED,
    VECTOR_SEARCH_DEFAULT_TOP_K,
    VECTOR_SEARCH_MIN_SIMILARITY,
)

GOLDEN_PATH = _HERE / "golden.json"
BASELINE_PATH = _HERE / "baseline.json"
REGRESSION_TOLERANCE = 0.02          # absolute drop in a gated mean metric that fails the run
GATED_METRICS = ("ndcg_at_k", "nrecall_at_k")
# Reported next to the gate for continuity with older baselines; never fail the run.
INFORMATIONAL_METRICS = ("recall_at_k", "mrr", "hit_at_k", "nrecall_g1_at_k", "max_source_share")


def load_golden(path: Path = GOLDEN_PATH) -> dict:
    """golden.json: {"meta": {...}, "queries": [{"id", "query", "kind",
    "preferred_chunk_types", "grades": {"<chunk_id>": 0|1|2}}]}"""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("queries"), list):
        raise ValueError("golden.json must be {'meta': {...}, 'queries': [...]}")
    for q in data["queries"]:
        for key in ("id", "query", "grades"):
            if key not in q:
                raise ValueError(f"golden query missing {key!r}: {q}")
        q["grades"] = {int(k): int(v) for k, v in q["grades"].items()}
    return data


def compare_to_baseline(summary: dict, baseline: dict | None,
                        tolerance: float = REGRESSION_TOLERANCE) -> list[str]:
    """Gated metrics that regressed more than `tolerance`. A metric missing from
    either side (e.g. a baseline frozen before it existed) is skipped, not failed."""
    if not baseline:
        return []
    regressed = []
    for key in GATED_METRICS:
        cur, base = summary.get(key), baseline.get(key)
        if cur is not None and base is not None and cur < base - tolerance:
            regressed.append(f"{key}: {base:.3f} → {cur:.3f}")
    return regressed


def evaluate(loader, golden: dict, top_k: int = VECTOR_SEARCH_DEFAULT_TOP_K,
             hybrid: bool = HYBRID_SEARCH_ENABLED, reranker=None,
             **search_kwargs) -> tuple[list[dict], dict, dict]:
    """Run every golden query through the production search settings.

    `search_kwargs` (lexical_weight, rrf_k, candidates_per_leg) override the
    fusion constants for a sweep. With a `reranker` (rerank.ListwiseReranker)
    the search fetches its top_n candidates and the reranked top_k is scored.
    A query carrying `athlete_populations` (session-shaped, RAGX-7) searches
    under the population-source penalty, as production's session search does.
    Returns (per_query rows, overall summary, summary per kind)."""
    rows = []
    for q in golden["queries"]:
        fetch_k = max(top_k, reranker.top_n) if reranker is not None else top_k
        results = loader.similarity_search(
            query=q["query"],
            top_k=fetch_k,
            preferred_chunk_types=q.get("preferred_chunk_types") or None,
            min_similarity=VECTOR_SEARCH_MIN_SIMILARITY,
            hybrid=hybrid,
            **({"athlete_populations": q["athlete_populations"]} if q.get("athlete_populations") is not None else {}),
            **search_kwargs,
        )
        if reranker is not None:
            results = reranker.rerank(q["query"], results, top_k=top_k)
        scored = score_query(results, q["grades"], top_k)
        rows.append({"id": q["id"], "kind": q.get("kind", "?"), **scored})
    by_kind = {}
    for kind in sorted({r["kind"] for r in rows}):
        by_kind[kind] = summarize([r for r in rows if r["kind"] == kind])
    return rows, summarize(rows), by_kind


# EVAL-1: the eval builds each program's week-1 (and deload-week) queries only;
# a composed replay repeats week 1 this many times before the deload week, so
# the program-level source cap and rotation act as they do across a block.
COMPOSED_REGULAR_WEEKS = 3


def program_schedules(golden: dict, query_meta: dict[str, dict]) -> dict[str, list[tuple[int, dict]]]:
    """{program: [(week, golden query), …]} in the order the orchestrator composes
    (week, day): the program's week-1 queries for COMPOSED_REGULAR_WEEKS weeks,
    then its deload-week queries. Only queries `eval.queries` marks with a
    `program` take part; fault / limiter / legacy queries never reach the
    session composer on their own."""
    by_program: dict[str, dict[int, list[dict]]] = {}
    for q in golden["queries"]:
        meta = query_meta.get(q["id"]) or {}
        if meta.get("program") is None:
            continue
        by_program.setdefault(meta["program"], {}).setdefault(meta["week"], []).append({**q, **{
            k: meta[k] for k in ("program", "week", "day", "athlete_populations") if k in meta}})
    schedules: dict[str, list[tuple[int, dict]]] = {}
    for program, weeks in by_program.items():
        regular = sorted(weeks.get(1, []), key=lambda q: q["day"])
        sched = [(w, q) for w in range(1, COMPOSED_REGULAR_WEEKS + 1) for q in regular]
        for week in sorted(w for w in weeks if w != 1):
            sched += [(week, q) for q in sorted(weeks[week], key=lambda q: q["day"])]
        schedules[program] = sched
    return schedules


def evaluate_composed(loader, golden: dict, query_meta: dict[str, dict],
                      top_k: int = VECTOR_SEARCH_DEFAULT_TOP_K, k: int = MAX_CONTEXT_CHUNKS) -> tuple[list[dict], dict]:
    """Score every session as composed for its prompt (EVAL-1). Returns
    (one row per composed session, {kind: {"raw": summary, "composed": summary,
    "ungraded_slots": n}}). Each kind's summary is over its sessions, so a query
    replayed for three weeks counts three times, as it does in a program."""
    from retrieve import ContextDiversityState, compose_session_context, search_session_candidates

    rows: list[dict] = []
    candidates_cache: dict[str, list[dict]] = {}
    for _program, schedule in program_schedules(golden, query_meta).items():
        state = ContextDiversityState()
        for week, q in schedule:
            if q["query"] not in candidates_cache:      # the orchestrator's per-program query cache
                candidates_cache[q["query"]] = search_session_candidates(
                    loader, q["query"], top_k, populations=q.get("athlete_populations") or ())
            candidates = candidates_cache[q["query"]]
            composed = compose_session_context(candidates, [], has_faults=False, state=state)
            rows.append({
                "id": q["id"], "kind": q.get("kind", "?"), "week": week,
                "raw": score_query(candidates[:k], q["grades"], k),
                "composed": score_query(composed, q["grades"], k),
                "ungraded": sum(1 for c in composed if c.get("id") not in q["grades"]),
                "composed_ids": [c.get("id") for c in composed],
            })
    by_kind: dict[str, dict] = {}
    for kind in sorted({r["kind"] for r in rows}):
        mine = [r for r in rows if r["kind"] == kind]
        by_kind[kind] = {
            "raw": summarize([{"id": r["id"], **r["raw"]} for r in mine]),
            "composed": summarize([{"id": r["id"], **r["composed"]} for r in mine]),
            "ungraded_slots": sum(r["ungraded"] for r in mine),
            "sessions": len(mine),
        }
    if rows:
        by_kind["all"] = {
            "raw": summarize([{"id": r["id"], **r["raw"]} for r in rows]),
            "composed": summarize([{"id": r["id"], **r["composed"]} for r in rows]),
            "ungraded_slots": sum(r["ungraded"] for r in rows),
            "sessions": len(rows),
        }
    return rows, by_kind


def gated_summary(rows: list[dict], summary: dict, baseline: dict | None) -> tuple[dict, list[str]]:
    """The summary the gate compares: over the query kinds the baseline was frozen
    on (its `by_kind`), so a family added since (EVAL-2) is reported but can't move
    the gate until the next --update-baseline. Returns (summary, kinds left out)."""
    kinds = set((baseline or {}).get("by_kind") or {})
    if not kinds:
        return summary, []
    extra = sorted({r["kind"] for r in rows} - kinds)
    if not extra:
        return summary, []
    return summarize([r for r in rows if r["kind"] in kinds]), extra


def _print_composed(by_kind: dict, k: int) -> None:
    print(f"\ncomposed context vs raw top {k} (EVAL-1; sessions = composed prompts, not queries)")
    print(f"{'kind':12s} {'sessions':>8s} {'raw nDCG':>9s} {'comp nDCG':>9s} {'raw nR':>7s} {'comp nR':>7s} "
          f"{'raw src%':>8s} {'comp src%':>9s} {'ungraded':>8s}")
    for kind, s in by_kind.items():
        raw, comp = s["raw"], s["composed"]
        def f(v, w):
            return f"{v:>{w}.3f}" if isinstance(v, float) else f"{'—':>{w}s}"
        print(f"{kind:12s} {s['sessions']:>8d} {f(raw.get('ndcg_at_k'), 9)} {f(comp.get('ndcg_at_k'), 9)} "
              f"{f(raw.get('nrecall_at_k'), 7)} {f(comp.get('nrecall_at_k'), 7)} "
              f"{f(raw.get('max_source_share'), 8)} {f(comp.get('max_source_share'), 9)} {s['ungraded_slots']:>8d}")


def _print_report(rows, summary, by_kind, baseline, regressed):
    print(f"\n{'id':44s} {'nDCG':>6s} {'nR@k':>6s} {'R@k':>6s} {'MRR':>6s} {'src%':>5s} {'n':>3s} {'rel2':>4s}")
    for r in rows:
        def f(v, w=6):
            return f"{v:>{w}.3f}" if isinstance(v, float) else f"{'—':>{w}s}"
        print(f"{r['id'][:44]:44s} {f(r['ndcg_at_k'])} {f(r['nrecall_at_k'])} {f(r['recall_at_k'])} "
              f"{f(r['mrr'])} {f(r['max_source_share'], 5)} {r['n_results']:>3d} {r.get('n_relevant_g2', 0):>4d}")
    print("\nsummary:", json.dumps(summary))
    for kind, s in by_kind.items():
        print(f"  {kind:8s}", json.dumps({k: s.get(k) for k in ("n_queries", *GATED_METRICS, *INFORMATIONAL_METRICS)}))
    if baseline:
        print("baseline (gated):        ", json.dumps({k: baseline.get(k) for k in GATED_METRICS}))
        print("baseline (informational):", json.dumps({k: baseline.get(k) for k in INFORMATIONAL_METRICS}))
        missing = [k for k in GATED_METRICS if baseline.get(k) is None]
        if missing:
            print(f"(baseline has no {', '.join(missing)} — not gated; re-freeze with --update-baseline)")
    if regressed:
        print("\nREGRESSION:", "; ".join(regressed))
    else:
        print("\nno regression against baseline" if baseline else "\n(no baseline.json — run with --update-baseline to create one)")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Retrieval eval against golden.json (RAG-M6)")
    parser.add_argument("--golden", type=Path, default=GOLDEN_PATH)
    parser.add_argument("--baseline", type=Path, default=BASELINE_PATH)
    parser.add_argument("--top-k", type=int, default=VECTOR_SEARCH_DEFAULT_TOP_K)
    parser.add_argument("--dense-only", action="store_true", help="ablation: disable the lexical leg")
    parser.add_argument("--hybrid", action="store_true", help="force the lexical leg on (overrides HYBRID_SEARCH_ENABLED)")
    parser.add_argument("--lexical-weight", type=float, default=None, help="RRF weight on the lexical leg (sweep)")
    parser.add_argument("--rrf-k", type=int, default=None, help="RRF k (sweep)")
    parser.add_argument("--candidates-per-leg", type=int, default=None, help="candidates per fusion leg (sweep)")
    parser.add_argument("--rerank", nargs="?", const="", default=None, metavar="MODEL",
                        help="listwise LLM rerank of the top RERANK_TOP_N (default model: light_model; costs money)")
    parser.add_argument("--update-baseline", action="store_true")
    parser.add_argument("--composed", action="store_true",
                        help="EVAL-1: score session queries as composed for the prompt (report only, no gate)")
    args = parser.parse_args(argv)
    from shared import spend
    ledger = spend.track_cli()           # COST-2: prints what the run paid at exit
    started = runs.now()

    if not args.golden.exists():
        from eval.queries import all_queries
        qs = all_queries()
        print(f"No golden set at {args.golden}. The query set has {len(qs)} queries "
              f"({sum(q['kind'] != 'legacy' for q in qs)} production-shaped + "
              f"{sum(q['kind'] == 'legacy' for q in qs)} legacy). "
              "Build it with: uv run python -m eval.build_golden")
        return 2

    from loaders.vector_loader import VectorLoader

    from shared.config import Settings

    golden = load_golden(args.golden)
    hybrid = False if args.dense_only else (True if args.hybrid else HYBRID_SEARCH_ENABLED)
    search_kwargs = {k: v for k, v in (("lexical_weight", args.lexical_weight), ("rrf_k", args.rrf_k),
                                       ("candidates_per_leg", args.candidates_per_leg)) if v is not None}
    settings = Settings()
    reranker = None
    if args.rerank is not None or RERANK_ENABLED:
        from rerank import ListwiseReranker
        reranker = ListwiseReranker.from_settings(settings, args.rerank or None)
    # what the run searched with; only a `production` run is held to the gate on /admin/eval (FEAT-37)
    config = {
        "production": (args.golden.resolve() == GOLDEN_PATH and args.top_k == VECTOR_SEARCH_DEFAULT_TOP_K and not search_kwargs
                       and hybrid == HYBRID_SEARCH_ENABLED and (reranker is not None) == RERANK_ENABLED),
        "top_k": args.top_k, "hybrid": hybrid, **search_kwargs,
        "rerank": reranker.model if reranker is not None else None,
        "golden_built_at": golden.get("meta", {}).get("built_at"), "embedding_model": settings.embedding_model}
    loader = VectorLoader(settings)
    if args.composed:
        from eval.queries import all_queries
        try:
            _rows, composed_by_kind = evaluate_composed(loader, golden, {q["id"]: q for q in all_queries()},
                                                        top_k=args.top_k)
        finally:
            loader.close()
        _print_composed(composed_by_kind, MAX_CONTEXT_CHUNKS)
        runs.record_run(runs.RUN_EVAL_COMPOSED, {**config, "k": MAX_CONTEXT_CHUNKS}, {"by_kind": composed_by_kind},
                        ledger.totals()["usd"], models=[settings.embedding_model], started_at=started)
        return 0
    try:
        rows, summary, by_kind = evaluate(loader, golden, top_k=args.top_k, hybrid=hybrid,
                                          reranker=reranker, **search_kwargs)
    finally:
        loader.close()
    if reranker is not None:
        print(f"rerank ({reranker.model}): {reranker.calls} calls, {reranker.failures} failures, "
              f"${reranker.cost_usd:.4f}")

    baseline = json.loads(args.baseline.read_text(encoding="utf-8")) if args.baseline.exists() else None
    gate_summary, ungated = gated_summary(rows, summary, baseline)
    regressed = compare_to_baseline(gate_summary, baseline)
    _print_report(rows, summary, by_kind, baseline, regressed)
    if ungated:
        print(f"(gate compared over the baseline's kinds only: {json.dumps({k: gate_summary.get(k) for k in GATED_METRICS})}; "
              f"not gated until the next --update-baseline: {', '.join(ungated)})")

    runs.record_run(runs.RUN_EVAL if reranker is None else runs.RUN_EVAL_RERANK,
                    {**config, "update_baseline": args.update_baseline},
                    {"summary": summary, "gate_summary": gate_summary, "by_kind": by_kind, "regressed": regressed},
                    ledger.totals()["usd"], models=[settings.embedding_model, config["rerank"]], started_at=started)

    if args.update_baseline:
        gate = {"gated_metrics": list(GATED_METRICS), "tolerance": REGRESSION_TOLERANCE,
                "top_k": args.top_k, "hybrid": hybrid, **search_kwargs,
                "rerank": reranker.model if reranker is not None else None}
        args.baseline.write_text(json.dumps({**summary, "by_kind": by_kind, "gate": gate,
                                             "golden_meta": golden.get("meta", {})}, indent=2), encoding="utf-8")
        print(f"baseline written to {args.baseline}")
        return 0
    return 1 if regressed else 0


if __name__ == "__main__":
    sys.exit(main())
