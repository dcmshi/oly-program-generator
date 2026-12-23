# web/queries/eval_runs.py
"""The eval dashboard's data (FEAT-37): recorded runs, stored audits, coach labels.

The `*_panel` functions are pure: rows in, what `admin_eval.html` prints out.
Each returns None (or no rows) when there is nothing to show. The gate itself
is `eval.run_eval`'s — its metrics, tolerance and comparison are imported.
"""

import json
from pathlib import Path

from eval import runs as kinds
from eval.run_eval import BASELINE_PATH, GATED_METRICS, REGRESSION_TOLERANCE, compare_to_baseline
from web.async_db import async_fetch_all, async_fetch_one

RUNS_PER_KIND = 30
PROGRAMS_SHOWN = 20
CONFIGS_CHARTED = 4
METRIC_LABELS = {"ndcg_at_k": "nDCG", "nrecall_at_k": "nRecall"}
GRADER_LABELS = {"golden_v1_head": "Stored v1 grades", "v1_focused": "Judge v1", "v2_model": "Judge v2 (its grade)",
                 "v2_derived": "Judge v2 (from criteria)"}


# ── Queries ──────────────────────────────────────────────────────────────────

async def runs_table_ready(conn) -> bool:
    """Migration 0030 applied? The page says so instead of failing before it is."""
    row = await async_fetch_one(conn, "SELECT to_regclass('eval_runs') IS NOT NULL AS ok")
    return bool(row and row["ok"])


async def recent_runs(conn, limit: int = RUNS_PER_KIND) -> list[dict]:
    """The last `limit` runs of each kind, oldest first."""
    return await async_fetch_all(
        conn,
        """
        SELECT id, kind, started_at, finished_at, config, metrics, git_sha, models, cost_usd, notes
        FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY kind ORDER BY finished_at DESC, id DESC) AS n
              FROM eval_runs) r
        WHERE n <= $1
        ORDER BY finished_at, id
        """,
        limit,
    )


async def audited_programs(conn, limit: int = PROGRAMS_SHOWN) -> list[dict]:
    """The newest programs with a stored audit: its counts, and its errors and
    warnings per check."""
    return await async_fetch_all(
        conn,
        """
        SELECT gp.id, gp.name, gp.created_at, gp.generation_params->'audit'->'counts' AS counts,
               COALESCE((SELECT jsonb_object_agg(c.name, c.n)
                         FROM (SELECT f->>'check' AS name, COUNT(*) AS n
                               FROM jsonb_array_elements(gp.generation_params->'audit'->'findings') f
                               WHERE f->>'severity' IN ('error', 'warning')
                               GROUP BY 1) c), '{}'::jsonb) AS checks
        FROM generated_programs gp
        WHERE jsonb_typeof(gp.generation_params->'audit'->'findings') = 'array'
        ORDER BY gp.id DESC
        LIMIT $1
        """,
        limit,
    )


async def coach_label_results(conn, limit: int = PROGRAMS_SHOWN) -> list[dict]:
    """Per program: how often a coach preferred it in the pairs they graded."""
    return await async_fetch_all(
        conn,
        """
        SELECT gp.id, gp.name, COUNT(*) AS pairs,
               COUNT(*) FILTER (WHERE side.won) AS wins,
               COUNT(*) FILTER (WHERE cl.preferred = 'tie') AS ties
        FROM coach_labels cl
        CROSS JOIN LATERAL (VALUES (cl.program_a_id, cl.preferred = 'a'), (cl.program_b_id, cl.preferred = 'b'))
            AS side(program_id, won)
        JOIN generated_programs gp ON gp.id = side.program_id
        GROUP BY gp.id, gp.name
        ORDER BY gp.id DESC
        LIMIT $1
        """,
        limit,
    )


async def grades_without_programs(conn) -> int:
    """Grades kept from deleted accounts (migration 0034): in no program's win rate."""
    row = await async_fetch_one(conn, "SELECT COUNT(*) AS without_programs FROM coach_labels "
                                      "WHERE program_a_id IS NULL AND program_b_id IS NULL")
    return row["without_programs"] if row else 0


def load_baseline(path: Path = BASELINE_PATH) -> dict | None:
    """The frozen baseline from disk; None when there is none to read."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# ── Panels ───────────────────────────────────────────────────────────────────

def _of(runs: list[dict], *wanted: str) -> list[dict]:
    return [r for r in runs if r["kind"] in wanted]


def _day(run: dict) -> str:
    return run["finished_at"].date().isoformat()


def _pct(part, whole) -> float | None:
    return round(100 * part / whole, 1) if whole else None


def chart(name: str, title: str, labels: list[str], series: list[tuple[str, list]], *,
          references: list[float | None] | None = None, scores: bool = False, y_max: float | None = None,
          unit: str = "") -> dict | None:
    """A line chart for the page's script; None with fewer than two points.
    `references` draws series i's fixed value as a dashed line in its colour.
    The axis starts at zero unless these are `scores`, where a drop of the
    gate's size would be invisible."""
    if len(labels) < 2:
        return None
    lines = [{"label": label, "data": data, "color": i, "dashed": False} for i, (label, data) in enumerate(series)]
    lines += [{"label": f"{series[i][0]} baseline", "data": [v] * len(labels), "color": i, "dashed": True}
              for i, v in enumerate(references or []) if v is not None]
    return {"id": f"chart-{name}", "title": title, "labels": labels, "zero": not scores, "y_max": y_max,
            "unit": unit, "series": lines}


def _gate_row(name: str, current: dict | None, base: dict | None, n) -> dict:
    cells = []
    for m in GATED_METRICS:
        was, is_now = (base or {}).get(m), (current or {}).get(m)
        cells.append({"baseline": was, "current": is_now,
                      "delta": None if was is None or is_now is None else is_now - was})
    if not current or all(c["delta"] is None for c in cells):
        status = None
    else:
        status = "fail" if compare_to_baseline(current, base) else "pass"
    return {"name": name, "n": n, "cells": cells, "status": status}


def gate_panel(runs: list[dict], baseline: dict | None) -> dict:
    """The latest production run against the baseline on disk: the gate (all the
    baseline's families together, what `run_eval` exits on), then each family."""
    production = [r for r in _of(runs, kinds.RUN_EVAL) if r["config"].get("production")]
    run = production[-1] if production else None
    metrics = run["metrics"] if run else {}
    base_kinds = (baseline or {}).get("by_kind") or {}
    run_kinds = metrics.get("by_kind") or {}
    overall = metrics.get("gate_summary") or {}
    rows = []
    if baseline or run:
        rows.append(_gate_row("Gate (all)", overall, baseline, overall.get("n_queries") or (baseline or {}).get("n_queries")))
    for kind in sorted({*base_kinds, *run_kinds}):
        n = (run_kinds.get(kind) or base_kinds.get(kind) or {}).get("n_queries")
        rows.append(_gate_row(kind, run_kinds.get(kind), base_kinds.get(kind), n))
    golden_of_baseline = ((baseline or {}).get("golden_meta") or {}).get("built_at")
    labels = [_day(r) for r in production]
    series = [(METRIC_LABELS[m], [(r["metrics"].get("gate_summary") or {}).get(m) for r in production])
              for m in GATED_METRICS]
    return {
        "run": run, "rows": rows, "metrics": [METRIC_LABELS[m] for m in GATED_METRICS], "tolerance": REGRESSION_TOLERANCE,
        "has_baseline": baseline is not None, "baseline_built_at": golden_of_baseline,
        "other_golden": bool(run and baseline and run["config"].get("golden_built_at") != golden_of_baseline),
        "chart": chart("gate", "Gated metrics by run", labels, series, scores=True,
                       references=[(baseline or {}).get(m) for m in GATED_METRICS]),
    }


def variants_panel(runs: list[dict]) -> list[dict]:
    """Ablations, sweeps and reranks, newest first: what was changed and the scores."""
    out = []
    for r in reversed(_of(runs, kinds.RUN_EVAL, kinds.RUN_EVAL_RERANK)):
        c = r["config"]
        if r["kind"] == kinds.RUN_EVAL and c.get("production"):
            continue
        what = ["hybrid" if c.get("hybrid") else "dense", f"top {c.get('top_k')}"]
        what += [f"{k.replace('_', ' ')} {c[k]}" for k in ("lexical_weight", "rrf_k", "candidates_per_leg") if k in c]
        if c.get("rerank"):
            what.append(f"rerank {c['rerank']}")
        summary = r["metrics"].get("summary") or {}
        out.append({"run": r, "what": ", ".join(what), "scores": [summary.get(m) for m in GATED_METRICS]})
    return out[:10]


def composed_panel(runs: list[dict]) -> dict | None:
    """What the session prompt sees against the raw top of the same search."""
    composed = _of(runs, kinds.RUN_EVAL_COMPOSED)
    if not composed:
        return None
    by_kind = composed[-1]["metrics"].get("by_kind") or {}
    rows = [{"name": kind, "sessions": s.get("sessions"), "ungraded": s.get("ungraded_slots"),
             "raw": s.get("raw") or {}, "composed": s.get("composed") or {}}
            for kind, s in sorted(by_kind.items(), key=lambda kv: (kv[0] != "all", kv[0]))]

    def trend(side):
        return [(((r["metrics"].get("by_kind") or {}).get("all") or {}).get(side) or {}).get("ndcg_at_k")
                for r in composed]
    return {"run": composed[-1], "rows": rows,
            "chart": chart("composed", "nDCG, composed and raw", [_day(r) for r in composed],
                           [("Composed", trend("composed")), ("Raw", trend("raw"))], scores=True)}


def holdout_panel(runs: list[dict]) -> dict | None:
    """The judge's agreement with the adjudicator, over all families."""
    checks = _of(runs, kinds.JUDGE_HOLDOUT)
    if not checks:
        return None
    report = checks[-1]["metrics"].get("report") or {}
    rows = [{"name": GRADER_LABELS.get(g, g), **(families.get("all") or {})} for g, families in report.items()]

    def exact(grader):
        return [((r["metrics"].get("report") or {}).get(grader, {}).get("all") or {}).get("exact") for r in checks]
    return {"run": checks[-1], "rows": [r for r in rows if r.get("n")],
            "chart": chart("holdout", "Exact agreement", [_day(r) for r in checks],
                           [(GRADER_LABELS[g], exact(g)) for g in ("v2_model", "v1_focused")], scores=True)}


def baselines_panel(runs: list[dict]) -> dict | None:
    """One row per (run, model config), newest run first; the trend is per config."""
    recorded = _of(runs, kinds.MODEL_BASELINE)
    if not recorded:
        return None
    rows = [{**row, "date": r["finished_at"], "first_try_pct": _pct(row.get("first_try_ok") or 0, row.get("sessions"))}
            for r in reversed(recorded) for row in r["metrics"].get("rows") or []]
    configs = list(dict.fromkeys(str(row["config"]) for row in rows))[:CONFIGS_CHARTED]

    def first_try(config):
        by_run = [{row["config"]: row for row in r["metrics"].get("rows") or []}.get(config) for r in recorded]
        return [_pct(row.get("first_try_ok") or 0, row.get("sessions")) if row else None for row in by_run]
    return {"rows": rows[:PROGRAMS_SHOWN],
            "chart": chart("baselines", "First-try rate by config", [_day(r) for r in recorded],
                           [(c, first_try(c)) for c in configs], y_max=100, unit="%")}


def judge_panel(runs: list[dict]) -> dict | None:
    """The program judge: pairwise verdicts and citation support, newest run first."""
    recorded = _of(runs, kinds.PROGRAM_JUDGE)
    if not recorded:
        return None
    pairs, citations = [], []
    for r in reversed(recorded):
        for p in r["metrics"].get("pairs") or []:
            wins = [v for k, v in p["criteria"].items() if k != "overall"]
            pairs.append({"a": p["program_a_id"], "b": p["program_b_id"], "overall": p["criteria"].get("overall"),
                          "wins_a": wins.count("a"), "ties": wins.count("tie"), "wins_b": wins.count("b"),
                          "consistency": p.get("order_consistency"), "date": r["finished_at"]})
        citations += [{**c, "date": r["finished_at"]} for c in r["metrics"].get("citations") or []]

    def supported(run):
        cited = run["metrics"].get("citations") or []
        return _pct(sum(c["supports"] for c in cited), sum(c["judged"] for c in cited))
    with_citations = [r for r in recorded if r["metrics"].get("citations")]
    return {"pairs": pairs[:PROGRAMS_SHOWN], "citations": citations[:PROGRAMS_SHOWN],
            "chart": chart("judge", "Citations that support the choice", [_day(r) for r in with_citations],
                           [("Supported", [supported(r) for r in with_citations])], y_max=100, unit="%")}


def dosing_panel(runs: list[dict]) -> dict | None:
    """The newest dosing report of each program; the trend runs over the
    programs in id order, which is the order they were generated in."""
    newest = {rep["program_id"]: rep for r in _of(runs, kinds.DOSING_REPORT) for rep in r["metrics"].get("programs") or []}
    if not newest:
        return None
    reports = [{**rep, "first_try_pct": _pct(rep.get("first_try_ok") or 0, rep.get("sessions"))}
               for _, rep in sorted(newest.items())][-PROGRAMS_SHOWN:]
    return {"rows": reports[::-1],
            "chart": chart("dosing", "Dosing edits per session, by program", [f"#{r['program_id']}" for r in reports],
                           [("Edits per session", [r.get("dosing_edits_per_session") for r in reports])])}


def audit_panel(programs: list[dict]) -> dict | None:
    if not programs:
        return None
    rows = [{"id": p["id"], "name": p["name"], "created_at": p["created_at"],
             "errors": (p["counts"] or {}).get("error", 0), "warnings": (p["counts"] or {}).get("warning", 0),
             "checks": sorted((p["checks"] or {}).items(), key=lambda kv: (-kv[1], kv[0]))} for p in programs]
    oldest_first = rows[::-1]
    return {"rows": rows,
            "chart": chart("audit", "Audit findings by program", [f"#{r['id']}" for r in oldest_first],
                           [("Errors", [r["errors"] for r in oldest_first]),
                            ("Warnings", [r["warnings"] for r in oldest_first])])}


def labels_panel(programs: list[dict]) -> list[dict]:
    """Win rate over the pairs a coach decided; a tie is not a loss."""
    return [{**p, "losses": p["pairs"] - p["wins"] - p["ties"], "win_pct": _pct(p["wins"], p["pairs"] - p["ties"])}
            for p in programs]


async def dashboard(conn, baseline: dict | None) -> dict:
    """Everything `admin_eval.html` shows."""
    ready = await runs_table_ready(conn)
    runs = await recent_runs(conn) if ready else []
    panels = {
        "gate": gate_panel(runs, baseline), "variants": variants_panel(runs), "composed": composed_panel(runs),
        "holdout": holdout_panel(runs), "baselines": baselines_panel(runs), "judge": judge_panel(runs),
        "dosing": dosing_panel(runs), "audit": audit_panel(await audited_programs(conn)),
        "labels": labels_panel(await coach_label_results(conn)),
        "grades_without_programs": await grades_without_programs(conn),
    }
    charts = [p["chart"] for p in panels.values() if isinstance(p, dict) and p.get("chart")]
    return {"table_ready": ready, "charts": charts, **panels}
