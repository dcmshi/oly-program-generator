#!/usr/bin/env python3
"""Rebuild oly-agent/tests/fixtures/recorded_rankings.json (TEST-27).

    cd oly-agent
    PYTHONUTF8=1 uv run python ../tools/record_eval_fixture.py --program 60

The offline retrieval gate scores a *recorded* ranking per golden query, so CI
needs no corpus, key or embedding. The ranking is already in the repo:
`build_golden` stores what the production search returned for each query, in
order (golden.json, `ranking`). A golden set built before that key existed is
read in `snippets` order, which is the search order only in a fresh build:
`--extend` appends new chunks at its end, wherever they ranked. This adds what
golden.json lacks — each chunk's source and type — and one stored program's
retrieval sets, ids only.

Read-only (a READ ONLY transaction, rolled back); no embedding or LLM call. Run
it after golden.json is rebuilt, and read the diff of `expected` before
committing: it is what the test holds the metrics to.
"""

import argparse
import json
import sys
from pathlib import Path

AGENT = Path(__file__).resolve().parents[1] / "oly-agent"
OUT = AGENT / "tests" / "fixtures" / "recorded_rankings.json"
# search_session_candidates fetches top_k × SESSION_CANDIDATES_PER_TOP_K (5 × 2)
DEPTH = 10


def rankings(golden: dict, depth: int = DEPTH) -> dict[str, list[int]]:
    """{query id: its first `depth` candidates, in search order}."""
    return {q["id"]: [int(c) for c in q.get("ranking") or q["snippets"]][:depth] for q in golden["queries"]}


def unranked(golden: dict) -> list[str]:
    """Queries whose search order is not known: an extended set without `ranking`."""
    if not golden["meta"].get("extends"):
        return []
    return [q["id"] for q in golden["queries"] if not q.get("ranking")]


def recorded_sessions(rows: list[dict]) -> list[list[dict]]:
    """A program's retrieval sets in (week, day) order, without queries or scores."""
    return [[{k: e.get(k) for k in ("label", "id", "source_id", "chunk_type")} for e in (r["retrieval_set"] or [])]
            for r in sorted(rows, key=lambda r: (r["week_number"], r["day_number"]))]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--program", type=int, required=True, help="stored program whose context diversity is recorded")
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args(argv)
    sys.path.insert(0, str(AGENT))
    from eval.context_diversity import SESSIONS_SQL, diversity_report
    from eval.run_eval import GATED_METRICS, evaluate, load_golden

    from shared.config import Settings
    from shared.db import fetch_all, get_connection

    golden = load_golden()
    ranked = rankings(golden)
    if unknown := unranked(golden):
        print(f"WARNING: golden.json was extended and {len(unknown)} of {len(ranked)} queries have no stored `ranking`, "
              "so chunks added by --extend count as ranked last. `python -m eval.build_golden --extend eval/golden.json` "
              "stores it (it grades only chunks that have no grade yet); then run this again.")
    ids = sorted({c for cs in ranked.values() for c in cs})
    conn = get_connection(Settings().database_url)
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
        chunks = {r["id"]: [r["source_id"], r["chunk_type"]] for r in fetch_all(
            conn, "SELECT id, source_id, chunk_type::text AS chunk_type FROM knowledge_chunks WHERE id = ANY(%s)", (ids,))}
        sessions = recorded_sessions(fetch_all(conn, SESSIONS_SQL, (args.program,)))
    finally:
        conn.rollback()
        conn.close()
    if missing := [i for i in ids if i not in chunks]:
        print(f"{len(missing)} ranked chunk(s) are no longer in the corpus — rebuild golden.json first")
        return 1

    data = {"rankings": ranked, "chunks": {str(k): v for k, v in chunks.items()}, "sessions": sessions}
    sys.path.insert(0, str(AGENT / "tests"))
    from recorded_loader import RecordedLoader
    _, summary, _ = evaluate(RecordedLoader(data, golden), golden)
    diversity = diversity_report(sessions)
    data = {"meta": {"golden_built_at": golden["meta"].get("built_at"), "program": args.program, "depth": DEPTH},
            "expected": {**{m: summary[m] for m in (*GATED_METRICS, "mrr", "max_source_share")},
                         "diversity": {k: diversity[k] for k in ("slots", "distinct_chunks", "max_source_share")}},
            **data}
    args.out.write_text(json.dumps(data, separators=(",", ":")) + "\n", encoding="utf-8", newline="\n")
    print(f"written {args.out}: {len(ranked)} rankings, {len(chunks)} chunks, {len(sessions)} sessions; "
          f"{json.dumps(data['expected'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
