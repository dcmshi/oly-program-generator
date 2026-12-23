# oly-agent/eval/judge_adjudicate.py
"""
JUDGE-1, step 2: who is right when the judges disagree?

κ against the stored Haiku grades only measures similarity to Haiku. This
script (a) builds the inter-judge agreement matrix over every judge whose
grades are on disk (golden.json = Haiku, golden_<model>.json = candidates),
(b) sends every (query, chunk) pair on which the judges do not all agree to a
strong adjudicator — `ADJUDICATOR_MODEL`, Opus 5.5 by default (the September
run in eval/archive/ used Opus 5) — with the same grading prompt and no sight of
the judges' grades, and (c) scores each judge against the adjudication: exact
accuracy, weighted κ, and the binary relevant/not accuracy that recall@k and
MRR depend on. Unanimous pairs are scored as correct for everyone (the
adjudicator is not asked about them).

    PYTHONUTF8=1 uv run python -m eval.judge_adjudicate
    PYTHONUTF8=1 uv run python -m eval.judge_adjudicate --adjudicator anthropic/claude-sonnet-5 --limit 100

Writes eval/judge_adjudication_<adjudicator>.json (adjudicator grades + the
per-judge report); --out overrides. It refuses, before any call, to replace
another adjudicator's file or to write under eval/archive/, whose
judge_adjudication.json is the Opus 5 truth set judge_v2_check and judge_holdout
read. --force lifts both.
"""

import argparse
import json
import logging
import re
from collections import Counter
from pathlib import Path
from typing import Any

from eval.build_golden import grade_candidates
from eval.judge_agreement import weighted_kappa

from shared.config import Settings
from shared.db import fetch_all, get_connection
from shared.llm import canonical_model, create_llm_client

logger = logging.getLogger(__name__)
HERE = Path(__file__).parent
GOLDEN = HERE / "golden.json"
# The judge study (JUDGE-1) lives in eval/archive/ since EVAL-5 (2026-12-10).
ARCHIVE = HERE / "archive"
# An adjudicator that can't turn thinking off (Opus 5.5) spends the grader's
# 512-token budget on it before any grade; unused headroom costs nothing.
ADJUDICATOR_MAX_TOKENS = 4096


def model_key(model: str) -> str:
    """One name per model whichever provider's id names it: Claude ids in their
    canonical form, other models with their vendor."""
    return model if "/" in model and not model.startswith("anthropic/") else canonical_model(model)


def default_out(adjudicator: str) -> Path:
    return HERE / f"judge_adjudication_{re.sub(r'[^A-Za-z0-9.-]+', '_', model_key(adjudicator))}.json"


def refusal(out: Path, adjudicator: str) -> str | None:
    """Why this run must not write `out` (--force aside), or None."""
    if out.resolve().is_relative_to(ARCHIVE.resolve()):
        return f"{out} is under the archive, whose adjudication is the truth set of judge_v2_check / judge_holdout"
    if not out.exists():
        return None
    try:
        written_by = json.loads(out.read_text(encoding="utf-8"))["adjudicator"]
    except (OSError, ValueError, KeyError, TypeError):
        return f"{out} exists and is not an adjudication result"
    if not isinstance(written_by, str) or model_key(written_by) != model_key(adjudicator):
        return f"{out} was written by adjudicator {written_by}, this run uses {adjudicator}"
    return None


def load_judges()-> dict[str, dict[str, dict[str, int]]]:
    """{judge: {query_id: {chunk_id: grade}}} — Haiku from golden.json, the rest from golden_*.json."""
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    judges = {golden["meta"].get("model", "haiku"): {q["id"]: {str(k): int(v) for k, v in q["grades"].items()} for q in golden["queries"]}}
    for f in sorted(ARCHIVE.glob("golden_*-*.json")):
        data = json.loads(f.read_text(encoding="utf-8"))
        judges[data["model"]] = {q["id"]: {str(k): int(v) for k, v in q["grades"].items()} for q in data["queries"]}
    return judges


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--adjudicator", default=None, help="model id (default: settings.adjudicator_model)")
    ap.add_argument("--limit", type=int, default=0, help="only the first N disputed pairs (smoke)")
    ap.add_argument("--resume", action="store_true",
                    help="continue an aborted run: queries in <out>.partial.jsonl are not re-adjudicated")
    ap.add_argument("--out", type=Path, default=None,
                    help="result file (default: eval/judge_adjudication_<adjudicator>.json)")
    ap.add_argument("--force", action="store_true",
                    help="write --out even over another adjudicator's result or under eval/archive/")
    args = ap.parse_args(argv)
    settings = Settings()
    args.adjudicator = args.adjudicator or settings.adjudicator_model
    out = args.out or default_out(args.adjudicator)
    if not args.force and (why := refusal(out, args.adjudicator)):
        ap.error(f"{why}. Pass another --out, or --force to write it anyway.")      # exit 2, nothing written
    from shared import spend
    spend.track_cli()                    # COST-2: prints what the run paid at exit
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    judges = load_judges()
    names = list(judges)
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    query_text = {q["id"]: q["query"] for q in golden["queries"]}

    # ── (a) inter-judge agreement matrix ──────────────────────────────────
    print(f"judges: {names}\n\ninter-judge weighted κ (pairs graded by both):")
    print("  " + " " * 30 + "".join(f"{n[-14:]:>16}" for n in names))
    for a in names:
        row = []
        for b in names:
            pairs = [(judges[a][q][c], judges[b][q][c]) for q in judges[a] for c in judges[a][q] if c in judges.get(b, {}).get(q, {})]
            row.append(weighted_kappa([x for x, _ in pairs], [y for _, y in pairs]) if a != b else 1.0)
        print(f"  {a[-30:]:<32}" + "".join(f"{v:16.3f}" for v in row))

    # ── (b) disputed pairs → adjudicator ─────────────────────────────────
    disputed: list[tuple[str, str]] = []
    unanimous = 0
    for q in query_text:
        chunk_ids = set.intersection(*(set(judges[n].get(q, {})) for n in names))
        for c in sorted(chunk_ids, key=int):
            grades = {judges[n][q][c] for n in names}
            if len(grades) > 1:
                disputed.append((q, c))
            else:
                unanimous += 1
    if args.limit:
        disputed = disputed[: args.limit]
    print(f"\n{unanimous} unanimous pairs, {len(disputed)} disputed → adjudicating with {args.adjudicator}")

    conn = get_connection(settings.database_url)
    ids = sorted({int(c) for _, c in disputed})
    text = {r["id"]: r["raw_content"] for r in fetch_all(conn, "SELECT id, raw_content FROM knowledge_chunks WHERE id = ANY(%s)", (ids,))}
    client = create_llm_client(settings)
    adjudicated: dict[str, dict[str, int]] = {}
    by_query: dict[str, list[str]] = {}
    for q, c in disputed:
        by_query.setdefault(q, []).append(c)
    from shared.checkpoint import Checkpoint
    checkpoint = Checkpoint(out, resume=args.resume, signature={"adjudicator": args.adjudicator})
    for q, chunks in by_query.items():
        key = f"{q}|{','.join(sorted(chunks, key=int))}"   # a changed disputed set is re-adjudicated
        if key in checkpoint:                              # RESUME-1
            adjudicated[q] = checkpoint.get(key)
            continue
        cands: list[dict[str, Any]] = [{"id": int(c), "raw_content": text.get(int(c), "")} for c in chunks]
        earlier = checkpoint.partial(key, {})              # BUG-81: already paid for
        got = grade_candidates(client, args.adjudicator, query_text[q],
                               [c for c in cands if str(c["id"]) not in earlier], max_tokens=ADJUDICATOR_MAX_TOKENS)
        adjudicated[q] = {**earlier, **{str(k): int(v) for k, v in got.items()}}
        save = checkpoint.put if len(adjudicated[q]) == len(cands) else checkpoint.failed
        save(key, adjudicated[q])                          # failed: --resume asks for the rest
        logger.info(f"{q:<42} adjudicated {len(adjudicated[q])}/{len(cands)}")

    # ── (c) score every judge against the adjudication ───────────────────
    report = {}
    print(f"\njudge vs {args.adjudicator} on {sum(len(v) for v in adjudicated.values())} disputed pairs (+{unanimous} unanimous scored as agree):")
    print(f"  {'judge':<32}{'exact':>8}{'κ':>8}{'binary':>8}{'over':>8}{'under':>8}")
    for n in names:
        a, b = [], []
        over = under = 0
        for q, grades in adjudicated.items():
            for c, truth in grades.items():
                mine = judges[n][q][c]
                a.append(truth)
                b.append(mine)
                over += mine > truth
                under += mine < truth
        exact = (sum(1 for x, y in zip(a, b, strict=True) if x == y) + unanimous) / max(1, len(a) + unanimous)
        binary = (sum(1 for x, y in zip(a, b, strict=True) if (x >= 1) == (y >= 1)) + unanimous) / max(1, len(a) + unanimous)
        kappa = weighted_kappa(a, b)
        report[n] = {"exact_incl_unanimous": round(exact, 3), "kappa_disputed": round(kappa, 3),
                     "binary_incl_unanimous": round(binary, 3), "over": over, "under": under}
        print(f"  {n[-30:]:<32}{exact:8.3f}{kappa:8.3f}{binary:8.3f}{over:8d}{under:8d}")
    dist = Counter(v for g in adjudicated.values() for v in g.values())
    print(f"  adjudicator grade distribution on disputed pairs: {dict(sorted(dist.items()))}")
    out.write_text(json.dumps({"adjudicator": args.adjudicator, "unanimous": unanimous, "adjudicated": adjudicated,
                               "report": report}, indent=1), encoding="utf-8")
    print(f"  written {out}")
    return 0 if checkpoint.finish() else 1


if __name__ == "__main__":
    raise SystemExit(main())
