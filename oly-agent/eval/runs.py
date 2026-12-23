# oly-agent/eval/runs.py
"""
One `eval_runs` row per finished eval run, for /admin/eval (FEAT-37).

The harnesses call `record_run` after their report is written. Recording never
fails or holds up a run that was paid for: no database, no table (migration
0030) or a slow answer is one log line, and the harness's own JSON report still
has everything. A run that stopped short (`--max-usd`, an item with no answer)
records nothing; the `--resume` that completes it does, and its cost is then
that last leg's only. EVAL_RUNS_RECORD=0 turns recording off.

    cd oly-agent
    PYTHONUTF8=1 uv run python -m eval.runs --import-baseline --dry-run   # show the row
    PYTHONUTF8=1 uv run python -m eval.runs --import-baseline             # insert it, once

`--import-baseline` stores the frozen baseline.json and the golden set's grade
counts as a first `run_eval` row, so the trend starts at the baseline.
"""

import argparse
import json
import logging
import math
import os
import subprocess
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

_HERE = Path(__file__).resolve().parent

logger = logging.getLogger(__name__)

RUN_EVAL = "run_eval"
RUN_EVAL_COMPOSED = "run_eval_composed"
RUN_EVAL_RERANK = "run_eval_rerank"
JUDGE_HOLDOUT = "judge_holdout"
MODEL_BASELINE = "model_baseline"
PROGRAM_JUDGE = "program_judge"
DOSING_REPORT = "dosing_report"
KINDS = (RUN_EVAL, RUN_EVAL_COMPOSED, RUN_EVAL_RERANK, JUDGE_HOLDOUT, MODEL_BASELINE, PROGRAM_JUDGE, DOSING_REPORT)

CONNECT_TIMEOUT_S = 3
STATEMENT_TIMEOUT_MS = 5000


def now() -> datetime:
    return datetime.now(UTC)


def finite(value):
    """NaN and ±inf as None: κ over a one-grade family is NaN, which JSONB refuses."""
    if isinstance(value, dict):
        return {k: finite(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [finite(v) for v in value]
    return None if isinstance(value, float) and not math.isfinite(value) else value


def git_sha() -> str | None:
    """HEAD of the repo the harness ran from; None outside one, or without git."""
    try:
        done = subprocess.run(["git", "rev-parse", "HEAD"], cwd=_HERE, capture_output=True, text=True,
                              timeout=5, check=True)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() or None


def _connect(database_url: str | None):
    import psycopg2

    from shared.config import Settings
    return psycopg2.connect(database_url or Settings().database_url, connect_timeout=CONNECT_TIMEOUT_S)


def _insert(conn, kind: str, config: dict, metrics: dict, *, sha: str | None, cost_usd, models, started_at,
            finished_at, notes) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT set_config('statement_timeout', %s, true)", (str(STATEMENT_TIMEOUT_MS),))
        cur.execute(
            """
            INSERT INTO eval_runs (kind, started_at, finished_at, config, metrics, git_sha, models, cost_usd, notes)
            VALUES (%s, %s, %s, %s::jsonb, %s::jsonb, %s, %s::text[], %s, %s)
            RETURNING id
            """,
            (kind, started_at, finished_at, json.dumps(finite(config), default=str), json.dumps(finite(metrics), default=str),
             sha, sorted({m for m in models if m}), cost_usd, notes))
        return cur.fetchone()[0]


def record_run(kind: str, config: dict, metrics: dict, cost_usd: float | None = None, *, models=(),
               started_at: datetime | None = None, notes: str | None = None,
               database_url: str | None = None) -> int | None:
    """Store one finished run; returns its id, or None when it wasn't stored."""
    if os.environ.get("EVAL_RUNS_RECORD", "").strip() == "0":
        return None
    try:
        if kind not in KINDS:
            raise ValueError(f"unknown eval run kind {kind!r}")
        finished = now()
        conn = _connect(database_url)
        try:
            run_id = _insert(conn, kind, config, metrics, sha=git_sha(), cost_usd=cost_usd, models=models,
                             started_at=started_at or finished, finished_at=finished, notes=notes)
            conn.commit()
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001 — bookkeeping never fails a run that was paid for
        logger.warning(f"eval_runs: the {kind} run was not recorded ({type(e).__name__}: {str(e).strip()})")
        return None
    logger.info(f"eval_runs: recorded {kind} run {run_id}")
    return run_id


# ── The first row: the frozen baseline ───────────────────────────────────────

def golden_stats(golden: dict) -> dict:
    """The size and grade spread of a golden set."""
    grades = Counter(int(g) for q in golden["queries"] for g in q["grades"].values())
    return {"built_at": (golden.get("meta") or {}).get("built_at"), "n_queries": len(golden["queries"]),
            "graded_pairs": sum(grades.values()), "grades": {str(g): grades[g] for g in (0, 1, 2)}}


def baseline_run(baseline: dict, golden: dict) -> tuple[dict, dict]:
    """(config, metrics) of the frozen baseline, in the shape run_eval records."""
    gate, meta = dict(baseline.get("gate") or {}), baseline.get("golden_meta") or {}
    summary = {k: v for k, v in baseline.items() if k not in ("by_kind", "gate", "golden_meta")}
    config = {"production": True, "imported_baseline": True, **gate, "golden_built_at": meta.get("built_at"),
              "embedding_model": meta.get("embedding_model")}
    return config, {"summary": summary, "gate_summary": summary, "by_kind": baseline.get("by_kind") or {},
                    "regressed": [], "golden": golden_stats(golden)}


def import_baseline(baseline_path: Path, golden_path: Path, *, dry_run: bool = False,
                    database_url: str | None = None) -> int:
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    config, metrics = baseline_run(baseline, json.loads(golden_path.read_text(encoding="utf-8")))
    built = config["golden_built_at"]
    # baseline.json has no freeze time; its golden set's build time is the closest one it carries
    when = datetime.fromisoformat(built) if built else now()
    if dry_run:
        print(json.dumps({"kind": RUN_EVAL, "finished_at": str(when), "config": config, "metrics": metrics}, indent=2))
        return 0
    conn = _connect(database_url)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM eval_runs WHERE kind = %s AND config->>'imported_baseline' = 'true' "
                        "AND config->>'golden_built_at' IS NOT DISTINCT FROM %s", (RUN_EVAL, built))
            if row := cur.fetchone():
                print(f"already imported as run {row[0]}")
                return 0
        # no sha: today's HEAD isn't the code that froze it
        run_id = _insert(conn, RUN_EVAL, config, metrics, sha=None, cost_usd=None,
                         models=[config["embedding_model"]], started_at=when, finished_at=when,
                         notes="imported from eval/baseline.json")
        conn.commit()
    finally:
        conn.close()
    print(f"baseline imported as run {run_id}")
    return 0


def main(argv=None) -> int:
    from eval.run_eval import BASELINE_PATH, GOLDEN_PATH
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--import-baseline", action="store_true", required=True,
                    help="insert baseline.json and the golden-set statistics as a run_eval row (once per golden set)")
    ap.add_argument("--baseline", type=Path, default=BASELINE_PATH)
    ap.add_argument("--golden", type=Path, default=GOLDEN_PATH)
    ap.add_argument("--dry-run", action="store_true", help="print the row; write nothing")
    args = ap.parse_args(argv)
    return import_baseline(args.baseline, args.golden, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
