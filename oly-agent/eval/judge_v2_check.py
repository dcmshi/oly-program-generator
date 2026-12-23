# oly-agent/eval/judge_v2_check.py
"""
EVAL-3 gate: does judge v2 agree with the Opus 5 adjudication better than v1?

The truth set is `judge_adjudication.json` (JUDGE-1, 2026-09-21): the 601
(query, chunk) pairs the candidate judges disputed, graded by Opus 5, plus the
pairs every judge on disk agreed on (Haiku's grades from that day are gone, so
"unanimous" here means DeepSeek, Kimi and GLM agreed; a superset of the 546
counted then). v1 GLM is scored on the same pairs from
`golden_z-ai_glm-5.3-flash.json`. On the unanimous pairs v1 GLM is right by
construction, so the comparison that discriminates is the disputed one; v2 is
graded on the unanimous pairs too, which v1 never had to earn.

`judge_adjudication_extra.json` adds Opus 5 grades (same v1 prompt) for the
124 "unanimous" pairs v2's first round disagreed with: Opus sided with the v1
judges on 86 of them. Those pairs are scored against Opus (subset
"unanimous_checked"), the rest of the unanimous pairs against the shared grade.

Both v2 grades are scored: the judge's own `grade` and `derived_grade` from
its criteria. Switch build_golden to v2 only if one of them beats v1 on the
disputed pairs without losing the unanimous ones.

    cd oly-agent
    PYTHONUTF8=1 uv run python -m eval.judge_v2_check --limit 40      # smoke (≈ 40 pairs)
    PYTHONUTF8=1 uv run python -m eval.judge_v2_check [--model z-ai/glm-5.3-flash] [--resume]

Writes eval/judge_v2_check.json (per-pair judgments + the report). Resumable
per query (RESUME-1).

Superseded for choosing a judge by `eval.judge_holdout` (EVAL-6): this truth set
was graded on each chunk's first 1,200 characters, under v1's rubric, and v2 was
tuned on its misses.
"""

import argparse
import json
import logging
import sys
from collections import Counter
from pathlib import Path

from shared.hashing import short_hash

_HERE = Path(__file__).resolve().parent

from eval.judge_agreement import weighted_kappa
from eval.judge_v2 import (
    JUDGE_V2_PROMPT,
    JudgeCost,
    PassageJudgment,
    derived_grade,
    grade_candidates_v2,
)

logger = logging.getLogger(__name__)
# The September judge study lives in eval/archive/ since EVAL-5 (2026-12-10); this
# harness is superseded by judge_holdout, which still reads the truth set to
# exclude it from its sample.
ARCHIVE = _HERE / "archive"
ADJUDICATION = ARCHIVE / "judge_adjudication.json"
ADJUDICATION_EXTRA = ARCHIVE / "judge_adjudication_extra.json"
GOLDEN = _HERE / "golden.json"
CANDIDATE_JUDGES = ("golden_deepseek_deepseek-v4.1-flash.json", "golden_moonshotai_kimi-k3.json",
                    "golden_z-ai_glm-5.3-flash.json")
V1_JUDGE = "golden_z-ai_glm-5.3-flash.json"
OUT = ARCHIVE / "judge_v2_check.json"


def _grades(path: Path) -> dict[str, dict[str, int]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return {q["id"]: {str(c): int(g) for c, g in q["grades"].items()} for q in data["queries"]}


def truth_set(adjudication: dict, judges: list[dict[str, dict[str, int]]],
              extra: dict | None = None) -> dict[str, dict[str, tuple[int, str]]]:
    """{query: {chunk: (true grade, "disputed" | "unanimous" | "unanimous_checked")}}.
    `extra` (judge_adjudication_extra.json) replaces a unanimous grade with the
    adjudicator's where it has one."""
    truth: dict[str, dict[str, tuple[int, str]]] = {}
    for q, grades in adjudication["adjudicated"].items():
        for c, g in grades.items():
            truth.setdefault(q, {})[str(c)] = (int(g), "disputed")
    for q in judges[0]:
        common = set.intersection(*(set(j.get(q, {})) for j in judges))
        for c in common:
            if c in truth.get(q, {}):
                continue
            values = {j[q][c] for j in judges}
            if len(values) == 1:
                truth.setdefault(q, {})[c] = (values.pop(), "unanimous")
    for q, grades in ((extra or {}).get("adjudicated") or {}).items():
        for c, g in grades.items():
            if g is not None and truth.get(q, {}).get(str(c), (None, ""))[1] == "unanimous":
                truth[q][str(c)] = (int(g), "unanimous_checked")
    return truth


def score(pairs: list[tuple[int, int]]) -> dict:
    """pairs of (truth, predicted) → exact, weighted κ, binary (≥ 1) accuracy, over / under."""
    if not pairs:
        return {"n": 0}
    truth = [t for t, _ in pairs]
    pred = [p for _, p in pairs]
    n = len(pairs)
    return {
        "n": n,
        "exact": round(sum(t == p for t, p in pairs) / n, 3),
        "kappa": round(weighted_kappa(truth, pred), 3),
        "binary": round(sum((t >= 1) == (p >= 1) for t, p in pairs) / n, 3),
        "over": sum(p > t for t, p in pairs),
        "under": sum(p < t for t, p in pairs),
        "confusion": {f"{t}->{p}": c for (t, p), c in sorted(Counter(pairs).items())},
    }


def report(truth, v1: dict[str, dict[str, int]], judged: dict[str, dict[str, dict]]) -> dict:
    """Scores for v1 GLM and both v2 grades, per subset (disputed / unanimous / all),
    over the pairs v2 actually judged (so all three are compared on the same pairs)."""
    rows = {"v1_glm": {}, "v2_model": {}, "v2_derived": {}}
    for subset in ("disputed", "unanimous", "unanimous_checked", "all"):
        acc: dict[str, list[tuple[int, int]]] = {k: [] for k in rows}
        for q, chunks in truth.items():
            for c, (t, kind) in chunks.items():
                if subset != "all" and kind != subset:
                    continue
                j = judged.get(q, {}).get(c)
                if j is None or c not in v1.get(q, {}):
                    continue
                acc["v1_glm"].append((t, v1[q][c]))
                acc["v2_model"].append((t, int(j["grade"])))
                acc["v2_derived"].append((t, int(j["derived_grade"])))
        for k in rows:
            rows[k][subset] = score(acc[k])
    return rows


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", default=None, help="judge model (default: settings.judge_model)")
    ap.add_argument("--limit", type=int, default=0, help="stop after about this many pairs (smoke)")
    ap.add_argument("--max-usd", type=float, default=1.0, help="stop when the judge's spend passes this")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args(argv)
    from shared import spend
    spend.track_cli()                    # COST-2: prints what the run paid at exit
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    for noisy in ("httpx", "httpx2", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    from shared.checkpoint import Checkpoint
    from shared.config import Settings
    from shared.db import fetch_all, get_connection
    from shared.llm import create_llm_client, light_model_for

    settings = Settings()
    model = args.model or settings.judge_model or light_model_for(settings, None)
    adjudication = json.loads(ADJUDICATION.read_text(encoding="utf-8"))
    judges = [_grades(ARCHIVE / name) for name in CANDIDATE_JUDGES]
    v1 = _grades(ARCHIVE / V1_JUDGE)
    extra = json.loads(ADJUDICATION_EXTRA.read_text(encoding="utf-8")) if ADJUDICATION_EXTRA.exists() else None
    truth = truth_set(adjudication, judges, extra)
    query_text = {q["id"]: q["query"] for q in json.loads(GOLDEN.read_text(encoding="utf-8"))["queries"]}
    n_disputed = sum(1 for g in truth.values() for _, k in g.values() if k == "disputed")
    n_unanimous = sum(1 for g in truth.values() for _, k in g.values() if k.startswith("unanimous"))
    n_checked = sum(1 for g in truth.values() for _, k in g.values() if k == "unanimous_checked")
    print(f"truth set: {n_disputed} disputed (Opus 5) + {n_unanimous} unanimous pairs ({n_checked} of them "
          f"re-checked by the adjudicator) over {len(truth)} queries; judge {model}")

    conn = get_connection(settings.database_url)
    ids = sorted({int(c) for g in truth.values() for c in g})
    text = {r["id"]: r["raw_content"] for r in fetch_all(
        conn, "SELECT id, raw_content FROM knowledge_chunks WHERE id = ANY(%s)", (ids,))}
    conn.close()
    missing = [i for i in ids if i not in text]
    if missing:
        print(f"  {len(missing)} chunk(s) no longer in the corpus — their pairs are skipped")

    prompt_hash = short_hash(JUDGE_V2_PROMPT)
    checkpoint = Checkpoint(args.out, resume=args.resume, signature={"model": model, "prompt": prompt_hash})
    client = create_llm_client(settings)
    cost = JudgeCost()
    judged: dict[str, dict[str, dict]] = {}
    done_pairs = 0
    stopped = False
    for q, chunks in truth.items():
        if q not in query_text:
            continue
        if q in checkpoint:
            judged[q] = checkpoint.get(q)
            done_pairs += len(judged[q])
            continue
        if args.limit and done_pairs >= args.limit:
            break
        judged[q] = dict(checkpoint.partial(q, {}))      # BUG-81: the batches an earlier leg did pay for
        if cost.usd > args.max_usd:
            if not stopped:
                print(f"stopping: judge spend ${cost.usd:.3f} passed --max-usd {args.max_usd}; --resume goes on from here")
            stopped = True
            checkpoint.failed(q)           # not done, so finish() keeps the partial
            done_pairs += len(judged[q])
            continue                       # later queries may be in the checkpoint already
        cands = [{"id": int(c), "raw_content": text[int(c)]} for c in sorted(chunks, key=int) if int(c) in text]
        got: dict[int, PassageJudgment] = grade_candidates_v2(
            client, model, query_text[q], [c for c in cands if str(c["id"]) not in judged[q]], cost=cost)
        judged[q].update({str(cid): {**j.model_dump(exclude={"id"}), "derived_grade": derived_grade(j)}
                          for cid, j in got.items()})
        if all(str(c["id"]) in judged[q] for c in cands):
            checkpoint.put(q, judged[q])
        else:                              # a batch failed: --resume asks for the rest
            checkpoint.failed(q, judged[q])
        done_pairs += len(judged[q])
        logger.info(f"{q:<44} {len(got)}/{len(cands)} judged · ${cost.usd:.3f}")

    rep = report(truth, v1, judged)
    print(f"\njudge v2 ({model}) vs Opus 5 adjudication — {done_pairs} pairs judged, ${cost.usd:.3f} this run")
    print(f"  {'grader':<12}{'subset':<11}{'n':>5}{'exact':>8}{'κ':>8}{'binary':>8}{'over':>6}{'under':>6}")
    for name, subsets in rep.items():
        for subset, s in subsets.items():
            if s.get("n"):
                print(f"  {name:<12}{subset:<11}{s['n']:>5}{s['exact']:>8.3f}{s['kappa']:>8.3f}{s['binary']:>8.3f}"
                      f"{s['over']:>6}{s['under']:>6}")
    args.out.write_text(json.dumps({"model": model, "prompt_sha": prompt_hash, "cost_usd": round(cost.usd, 4),
                                    "report": rep, "judged": judged}, indent=1), encoding="utf-8")
    print(f"  written {args.out}")
    return 0 if checkpoint.finish() else 1


if __name__ == "__main__":
    sys.exit(main())
