# web/queries/trace.py
"""The generation trace (FEAT-36, admin only): a program's runs with their step
timings, every LLM attempt, and one attempt's prompt, chunks and reply.

The page reads no prompt, reply or retrieval set: those are the large columns,
and `get_attempt_detail` loads them for the one attempt that is opened."""

from datetime import datetime, timedelta
from typing import Any

from program_audit import final_attempts_sql
from session_prompt import split_prompt_for_caching
from web.async_db import async_fetch_all, async_fetch_one

# The database's clock may run a little ahead of the app's
_CLOCK_SLACK = timedelta(seconds=5)


async def get_trace_program(conn, program_id: int) -> dict | None:
    """The program's header, with the run trace, audit and repair records."""
    row = await async_fetch_one(
        conn,
        """
        SELECT gp.id, gp.name, gp.phase::text AS phase, gp.status, a.name AS athlete_name,
               gp.generation_params->'trace'  AS trace,
               gp.generation_params->'audit'  AS audit,
               gp.generation_params->'repair' AS repair
        FROM generated_programs gp JOIN athletes a ON a.id = gp.athlete_id
        WHERE gp.id = $1
        """,
        program_id,
    )
    return dict(row) if row else None


async def get_trace_attempts(conn, program_id: int) -> list[dict]:
    """Every generation_log row of the program, in (week, day, id) order.
    `outcome` is set on the attempt the session ended on (`final_attempts_sql`)."""
    rows = await async_fetch_all(
        conn,
        f"""
        WITH final AS ({final_attempts_sql("id", "$1")})
        SELECT gl.id, gl.week_number, gl.day_number, gl.attempt_number, gl.stage, gl.status, gl.model, gl.provider,
               gl.duration_ms, gl.input_tokens, gl.output_tokens, gl.estimated_cost_usd,
               gl.validation_errors, gl.error_message, gl.created_at::timestamptz AS logged_at,
               (gl.parsed_response->>'_cache_read_tokens')::int     AS cache_read_tokens,
               (gl.parsed_response->>'_cache_creation_tokens')::int AS cache_creation_tokens,
               gl.parsed_response->'_validation_warnings'           AS validation_warnings,
               gl.parsed_response->'_dosing_edits'                  AS dosing_edits,
               (gl.parsed_response->>'_kept') IS NOT DISTINCT FROM 'true'       AS kept,
               (gl.parsed_response->>'_superseded') IS NOT DISTINCT FROM 'true' AS superseded,
               final.outcome
        FROM generation_log gl LEFT JOIN final ON final.id = gl.id
        WHERE gl.program_id = $1
        ORDER BY gl.week_number, gl.day_number, gl.id
        """,
        program_id,
    )
    return [dict(r) for r in rows]


async def get_attempt_detail(conn, program_id: int, attempt_id: int) -> dict | None:
    """One attempt's prompt (split where the cached prefix ends), the chunks it
    showed with their source titles, and the raw reply."""
    row = await async_fetch_one(
        conn, "SELECT id, prompt_text, raw_response, retrieval_set FROM generation_log "
              "WHERE id = $1 AND program_id = $2", attempt_id, program_id)
    if row is None:
        return None
    chunks = [dict(c) for c in row["retrieval_set"] or []]
    source_ids = sorted({c["source_id"] for c in chunks if c.get("source_id") is not None})
    titles = {s["id"]: s["title"] for s in await async_fetch_all(
        conn, "SELECT id, title FROM sources WHERE id = ANY($1::int[])", source_ids)} if source_ids else {}
    static, dynamic = split_prompt_for_caching(row["prompt_text"])
    return {
        "id": row["id"], "static": static, "dynamic": dynamic.lstrip("\n"), "raw_response": row["raw_response"],
        "retrieval_recorded": row["retrieval_set"] is not None,
        "chunks": [{**{k: c.get(k) for k in ("label", "id", "chunk_type", "similarity", "score", "population")},
                    "title": titles.get(c.get("source_id"))} for c in chunks],
    }


# ── Laying it out ────────────────────────────────────────────────────────────

def _bar(start_ms: float, duration_ms: float, total_ms: float) -> dict:
    """The bar's left edge and width, in % of the run and inside it."""
    left = min(max(start_ms / total_ms, 0.0), 1.0) * 100
    width = min(max(duration_ms / total_ms, 0.0) * 100, 100 - left)
    return {"left": round(left, 2), "width": round(width, 2)}


def build_runs(trace: list[dict] | None, attempts: list[dict]) -> list[dict]:
    """The program's recorded runs, oldest first, each a list of timeline rows:
    its steps, with the attempts a step made right after it.

    An attempt belongs to the latest run that had started when it was logged. One
    outside every run gets no row: it is older than the trace, or its run was
    killed before saving one or is still going."""
    runs: list[dict[str, Any]] = []
    for run in sorted(trace or [], key=lambda r: datetime.fromisoformat(r["started_at"])):
        start = datetime.fromisoformat(run["started_at"])
        runs.append({"kind": run["kind"], "started": start, "duration_ms": run["duration_ms"],
                     "end": start + timedelta(milliseconds=run["duration_ms"]),
                     "steps": run["steps"], "attempts": []})
    for a in attempts:
        run = next((r for r in reversed(runs) if r["started"] <= a["logged_at"] + _CLOCK_SLACK), None)
        if run is not None and a["logged_at"] <= run["end"] + _CLOCK_SLACK:
            run["attempts"].append(a)

    for run in runs:
        total = max(run["duration_ms"], 1)
        rows: list[dict[str, Any]] = []
        for step in run["steps"]:
            rows.append({"kind": "step", "name": step["step"], "failed": bool(step.get("failed")),
                         "duration_ms": step["duration_ms"], "detail": step,
                         **_bar(step["start_ms"], step["duration_ms"], total)})
            made = [a for a in run["attempts"] if a["stage"] == step["step"]]
            for a in sorted(made, key=lambda a: a["id"]):
                took = a["duration_ms"] or 0
                offset = (a["logged_at"] - run["started"]).total_seconds() * 1000 - took
                rows.append({"kind": "attempt", "attempt": a, "duration_ms": a["duration_ms"],
                             **_bar(offset, took, total)})
        run["rows"] = rows
    return runs


def group_sessions(attempts: list[dict]) -> list[dict]:
    """[{week, day, outcome, attempts}], in (week, day) order."""
    sessions: dict[tuple[int, int], dict[str, Any]] = {}
    for a in attempts:
        key = (a["week_number"], a["day_number"])
        s = sessions.setdefault(key, {"week": key[0], "day": key[1], "outcome": None, "attempts": []})
        s["attempts"].append(a)
        s["outcome"] = a["outcome"] or s["outcome"]
    return list(sessions.values())


def totals(trace: list[dict] | None, attempts: list[dict]) -> dict:
    """Spend and tokens: the session attempts, and EXPLAIN from the runs that recorded it."""
    explains = [s for run in trace or [] for s in run["steps"] if s["step"] == "explain"]
    return {
        "sessions_usd": sum(float(a["estimated_cost_usd"] or 0) for a in attempts),
        "explain_usd": sum(s.get("cost_usd") or 0 for s in explains) if explains else None,
        "input_tokens": sum(a["input_tokens"] or 0 for a in attempts),
        "output_tokens": sum(a["output_tokens"] or 0 for a in attempts),
        "cache_read_tokens": sum(a["cache_read_tokens"] or 0 for a in attempts),
    }
