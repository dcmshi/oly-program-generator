# oly-agent/eval/judge_holdout.py
"""
EVAL-6: a hold-out truth set for choosing the golden-set judge.

`eval.judge_v2_check` scores judges against the September truth set: Opus 5
grades of the pairs the candidate judges disputed, plus the pairs they agreed
on — on which v1 GLM, one of those judges, is right by construction — graded
on each chunk's first 1,200 characters, under v1's rubric. Judge v2's rubric
was then tuned by reading its misses there (EVAL-3). That set can no longer
choose between v1 and v2. This one is drawn fresh:

    build   sample pairs from golden.json that are not in the September truth
            set — queries round-robin across the query families, pairs spread
            over the stored v1 grades — and have a strong adjudicator (Opus 5.5)
            grade them with the v2 rubric on the excerpt the session prompt
            shows (build_golden.passage_excerpt). The rubric is the spec; the
            adjudicator applies it. Nothing is tuned on these pairs.
    check   grade the same pairs with the candidate judge model under v1 and
            under v2 (both on the focused excerpt) and score each, and the
            stored golden grades (v1 on the head excerpt), against the
            adjudicator: exact, weighted κ, binary, over / under, per family.

    PYTHONUTF8=1 uv run python -m eval.judge_holdout build --queries 16 --per-query 10 --max-usd 1.2
    PYTHONUTF8=1 uv run python -m eval.judge_holdout check

Writes eval/judge_holdout.json and eval/judge_holdout_check.json; both
resumable (RESUME-1).
"""

import argparse
import json
import logging
import random
import sys
from collections import defaultdict
from pathlib import Path

from shared.hashing import short_hash

_HERE = Path(__file__).resolve().parent

from eval import runs
from eval.judge_v2 import JUDGE_V2_PROMPT, JudgeCost, derived_grade, grade_candidates_v2
from eval.judge_v2_check import (
    ADJUDICATION,
    ADJUDICATION_EXTRA,
    ARCHIVE,
    CANDIDATE_JUDGES,
    GOLDEN,
    _grades,
    score,
    truth_set,
)

logger = logging.getLogger(__name__)
HOLDOUT = _HERE / "judge_holdout.json"
HOLDOUT_CHECK = _HERE / "judge_holdout_check.json"
# The adjudicator is settings.adjudicator_model (ADJUDICATOR_MODEL). Opus 5.5 can't turn thinking off (adaptive, effort low), and thinking counts
# against max_tokens: a 10-passage batch with rationales needs the headroom.
ADJUDICATOR_MAX_TOKENS = 8192


def family(query_id: str) -> str:
    return query_id.split(":", 1)[0]


def sample_pairs(golden: dict, exclude: dict[str, set[str]], available: set[int], *,
                 n_queries: int, per_query: int, seed: int) -> dict[str, list[str]]:
    """{query id: [chunk id, …]}: queries taken round-robin across families
    (shuffled within each), and per query up to `per_query` graded chunks not
    in `exclude` and still in the corpus, taken round-robin over the stored
    grades 2 / 1 / 0 so the truth spans the scale."""
    rng = random.Random(seed)
    by_family: dict[str, list[dict]] = defaultdict(list)
    for q in golden["queries"]:
        by_family[family(q["id"])].append(q)
    for qs in by_family.values():
        rng.shuffle(qs)
    order = sorted(by_family)
    picked: dict[str, list[str]] = {}
    while len(picked) < n_queries and any(by_family[f] for f in order):
        for f in order:
            if len(picked) >= n_queries or not by_family[f]:
                continue
            q = by_family[f].pop()
            by_grade: dict[int, list[str]] = defaultdict(list)
            for c, g in q["grades"].items():
                if c not in exclude.get(q["id"], set()) and int(c) in available:
                    by_grade[int(g)].append(c)
            for cs in by_grade.values():
                rng.shuffle(cs)
            chosen: list[str] = []
            while len(chosen) < per_query and any(by_grade.values()):
                for g in (2, 1, 0):
                    if by_grade[g] and len(chosen) < per_query:
                        chosen.append(by_grade[g].pop())
            if chosen:
                picked[q["id"]] = sorted(chosen, key=int)
    return picked


def report(truth: dict[str, dict[str, int]], graders: dict[str, dict[str, dict[str, int]]]) -> dict:
    """Each grader scored against the truth over the pairs every grader graded
    (so all rows are on the same pairs), overall and per query family."""
    rows: dict[str, dict] = {}
    common = {(q, c) for q, cs in truth.items() for c in cs
              if all(c in g.get(q, {}) for g in graders.values())}
    for name, grades in graders.items():
        groups: dict[str, list[tuple[int, int]]] = defaultdict(list)
        for q, c in sorted(common):
            pair = (truth[q][c], grades[q][c])
            groups["all"].append(pair)
            groups[family(q)].append(pair)
        rows[name] = {k: score(v) for k, v in sorted(groups.items())}
    return rows


def _excluded() -> dict[str, set[str]]:
    """Every pair of the September truth set (disputed, unanimous, re-checked)."""
    adjudication = json.loads(ADJUDICATION.read_text(encoding="utf-8"))
    extra = json.loads(ADJUDICATION_EXTRA.read_text(encoding="utf-8")) if ADJUDICATION_EXTRA.exists() else None
    truth = truth_set(adjudication, [_grades(ARCHIVE / name) for name in CANDIDATE_JUDGES], extra)
    return {q: set(cs) for q, cs in truth.items()}


def _chunk_text(settings, ids: list[int]) -> dict[int, str]:
    from shared.db import fetch_all, get_connection
    conn = get_connection(settings.database_url)
    try:
        return {r["id"]: r["raw_content"] for r in fetch_all(
            conn, "SELECT id, raw_content FROM knowledge_chunks WHERE id = ANY(%s) AND NOT quarantined", (ids,))}
    finally:
        conn.close()


def _print_report(rep: dict) -> None:
    print(f"  {'grader':<20}{'family':<12}{'n':>5}{'exact':>8}{'κ':>8}{'binary':>8}{'over':>6}{'under':>6}")
    for name, groups in rep.items():
        for fam, s in groups.items():
            if s.get("n"):
                print(f"  {name:<20}{fam:<12}{s['n']:>5}{s['exact']:>8.3f}{s['kappa']:>8.3f}{s['binary']:>8.3f}"
                      f"{s['over']:>6}{s['under']:>6}")


def build(args, settings, client) -> int:
    from shared.checkpoint import Checkpoint
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    all_ids = sorted({int(c) for q in golden["queries"] for c in q["grades"]})
    text = _chunk_text(settings, all_ids)
    picked = sample_pairs(golden, _excluded(), set(text), n_queries=args.queries,
                          per_query=args.per_query, seed=args.seed)
    query_text = {q["id"]: q["query"] for q in golden["queries"]}
    stored = {q["id"]: q["grades"] for q in golden["queries"]}
    prompt_sha = short_hash(JUDGE_V2_PROMPT)
    print(f"hold-out: {sum(map(len, picked.values()))} pairs over {len(picked)} queries "
          f"({', '.join(sorted({family(q) for q in picked}))}); adjudicator {args.adjudicator}, rubric {prompt_sha}")
    checkpoint = Checkpoint(args.out, resume=args.resume, signature={
        "adjudicator": args.adjudicator, "prompt": prompt_sha, "seed": args.seed,
        "queries": args.queries, "per_query": args.per_query})
    cost = JudgeCost()
    pairs: dict[str, dict[str, dict]] = {}
    stopped = False
    for q, chunks in picked.items():
        if q in checkpoint:
            pairs[q] = checkpoint.get(q)
            continue
        earlier = dict(checkpoint.partial(q, {}))        # BUG-81: the passages an earlier leg did pay for
        if cost.usd > args.max_usd:
            if not stopped:
                print(f"stopping: adjudicator spend ${cost.usd:.3f} passed --max-usd {args.max_usd}; "
                      "--resume goes on from here")
            stopped = True
            checkpoint.failed(q)           # not done, so finish() keeps the partial
            if earlier:
                pairs[q] = earlier
            continue                       # later queries may be in the checkpoint already
        cands = [{"id": int(c), "raw_content": text[int(c)]} for c in chunks]
        got = grade_candidates_v2(client, args.adjudicator, query_text[q],
                                  [c for c in cands if str(c["id"]) not in earlier], cost=cost,
                                  batch_size=args.per_query, max_tokens=ADJUDICATOR_MAX_TOKENS)
        pairs[q] = {**earlier, **{str(cid): {**j.model_dump(exclude={"id"}), "golden_v1": int(stored[q][str(cid)])}
                                  for cid, j in got.items()}}
        if all(str(c["id"]) in pairs[q] for c in cands):
            checkpoint.put(q, pairs[q])
        else:                              # some or all failed: --resume asks for the rest
            checkpoint.failed(q, pairs[q])
        logger.info(f"{q:<44} {len(got)}/{len(cands)} graded · ${cost.usd:.3f}")
    out = {"meta": {"adjudicator": args.adjudicator, "rubric": "v2", "prompt_sha": prompt_sha,
                    "excerpt": "focused", "seed": args.seed, "cost_usd": round(cost.usd, 4),
                    "note": "EVAL-6 hold-out: fresh pairs (none from the September truth set), "
                            "graded once by the adjudicator; never tune a judge on them"},
           "queries": {q: query_text[q] for q in pairs}, "pairs": pairs}
    args.out.write_text(json.dumps(out, indent=1), encoding="utf-8")
    print(f"written {args.out}: {sum(map(len, pairs.values()))} pairs, ${cost.usd:.3f}")
    return 0 if checkpoint.finish() else 1


def check(args, settings, client) -> int:
    from eval.build_golden import grade_candidates

    from shared.checkpoint import Checkpoint
    from shared.llm import light_model_for
    holdout = json.loads(args.holdout.read_text(encoding="utf-8"))
    model = args.model or settings.judge_model or light_model_for(settings, None)
    pairs = holdout["pairs"]
    text = _chunk_text(settings, sorted({int(c) for cs in pairs.values() for c in cs}))
    prompt_sha = short_hash(JUDGE_V2_PROMPT)
    checkpoint = Checkpoint(args.out, resume=args.resume, signature={"model": model, "prompt": prompt_sha})
    cost = JudgeCost()
    graded: dict[str, dict] = {}
    for q, chunks in pairs.items():
        if q in checkpoint:
            graded[q] = checkpoint.get(q)
            continue
        cands = [{"id": int(c), "raw_content": text[int(c)]} for c in sorted(chunks, key=int) if int(c) in text]
        earlier = checkpoint.partial(q, {"v1": {}, "v2": {}})      # BUG-81: what an earlier leg did pay for
        ask_v1, ask_v2 = ([c for c in cands if str(c["id"]) not in earlier[k]] for k in ("v1", "v2"))
        v1 = grade_candidates(client, model, holdout["queries"][q], ask_v1) if ask_v1 else {}
        v2 = grade_candidates_v2(client, model, holdout["queries"][q], ask_v2, cost=cost) if ask_v2 else {}
        graded[q] = {"v1": {**earlier["v1"], **{str(c): g for c, g in v1.items()}},
                     "v2": {**earlier["v2"], **{str(c): {**j.model_dump(exclude={"id"}), "derived_grade": derived_grade(j)}
                                                for c, j in v2.items()}}}
        if len(v1) == len(ask_v1) and len(v2) == len(ask_v2):
            checkpoint.put(q, graded[q])
        else:                              # a judge left passages out: --resume asks it for those
            checkpoint.failed(q, graded[q])
        logger.info(f"{q:<44} v1 {len(graded[q]['v1'])} · v2 {len(graded[q]['v2'])} of {len(cands)}")
    truth = {q: {c: int(j["grade"]) for c, j in cs.items()} for q, cs in pairs.items()}
    graders = {
        "golden_v1_head": {q: {c: int(j["golden_v1"]) for c, j in cs.items()} for q, cs in pairs.items()},
        "v1_focused": {q: g["v1"] for q, g in graded.items()},
        "v2_model": {q: {c: int(j["grade"]) for c, j in g["v2"].items()} for q, g in graded.items()},
        "v2_derived": {q: {c: int(j["derived_grade"]) for c, j in g["v2"].items()} for q, g in graded.items()},
    }
    rep = report(truth, graders)
    print(f"\n{model} vs {holdout['meta']['adjudicator']} on the EVAL-6 hold-out "
          f"(v2 spend ${cost.usd:.3f} this run; v1 is not billed per call here)")
    _print_report(rep)
    args.out.write_text(json.dumps({"model": model, "prompt_sha": prompt_sha, "report": rep, "graded": graded},
                                   indent=1), encoding="utf-8")
    print(f"  written {args.out}")
    if not checkpoint.finish():
        return 1
    meta = holdout["meta"]
    runs.record_run(runs.JUDGE_HOLDOUT, {"model": model, "adjudicator": meta["adjudicator"], "prompt_sha": prompt_sha,
                                         "holdout_seed": meta.get("seed"), "resumed": args.resume},
                    {"report": rep}, args.ledger.totals()["usd"], models=[model], started_at=args.started)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="sample fresh pairs and have the adjudicator grade them")
    b.add_argument("--adjudicator", default=None, help="model id (default: settings.adjudicator_model)")
    b.add_argument("--queries", type=int, default=16)
    b.add_argument("--per-query", type=int, default=10)
    b.add_argument("--seed", type=int, default=6)
    b.add_argument("--max-usd", type=float, default=1.2, help="stop when the adjudicator's spend passes this")
    b.add_argument("--out", type=Path, default=HOLDOUT)
    b.add_argument("--resume", action="store_true")
    c = sub.add_parser("check", help="score v1 and v2 (the judge model) against the hold-out")
    c.add_argument("--model", default=None, help="judge model (default: settings.judge_model)")
    c.add_argument("--holdout", type=Path, default=HOLDOUT)
    c.add_argument("--out", type=Path, default=HOLDOUT_CHECK)
    c.add_argument("--resume", action="store_true")
    args = ap.parse_args(argv)
    from shared import spend
    args.ledger = spend.track_cli()      # COST-2: prints what the run paid at exit
    args.started = runs.now()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    for noisy in ("httpx", "httpx2", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    from shared.config import Settings
    from shared.llm import create_llm_client
    settings = Settings()
    client = create_llm_client(settings)
    if args.cmd == "build":
        args.adjudicator = args.adjudicator or settings.adjudicator_model
    return build(args, settings, client) if args.cmd == "build" else check(args, settings, client)


if __name__ == "__main__":
    sys.exit(main())
