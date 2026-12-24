# web/queries/program.py
"""DB queries for the program view."""

import asyncio
import sys
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

# Module scope, not per-call — request-path sys.path.insert grew sys.path
# unboundedly in the long-lived process (audit5-L4)
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from rationale_markers import RATIONALE_FAILED, is_stopped

from shared.exercise_mapping import is_competition_lift, is_warmup_set

if TYPE_CHECKING:
    from models import ProgramOutcome

# In-memory cache for exercise name → id lookups.
# exercises are static seed data that never change at runtime.
_exercise_id_cache: dict[str, int] = {}  # lower(name) → id


def _representative_reps_per_set(spec) -> float | None:
    """Average reps-per-set implied by a prescription string.

    Handles "3" (single), "3,2,1" (per-set list → average), and "8-10" (range →
    midpoint). Returns None if unparseable. Used so *prescribed* weekly tonnage
    is computed on the same per-set basis as *actual* (which averages the logged
    reps_per_set), instead of the old "first rep only" which made the adherence
    bars inconsistent (W-L6).
    """
    s = str(spec).strip()
    if not s:
        return None
    try:
        if "," in s:
            vals = [float(p) for p in s.split(",") if p.strip()]
            return sum(vals) / len(vals) if vals else None
        if "-" in s:
            lo, hi = s.split("-", 1)
            return (float(lo) + float(hi)) / 2
        return float(s)
    except (ValueError, ZeroDivisionError):
        return None


def is_resumable(program) -> bool:
    """A draft whose generation stopped early and can be continued (RESUME-1):
    it carries generation_params.resume (made after resume support) and either
    has no rationale yet (the run raised, or is still running) or one that
    says it stopped / left sessions empty."""
    if not program or program.get("status") != "draft":
        return False
    params = program.get("generation_params") or {}
    if not isinstance(params, dict) or not params.get("resume"):
        return False
    rationale = (program.get("rationale") or "").strip()
    return not rationale or is_stopped(rationale)


def stopped_reason(program) -> str | None:
    """Why a resumable draft stopped, for the generate page (UX-2): its
    rationale's first heading ("Generation Aborted — Cost Limit"), or a generic
    line when the run raised before writing one. None when it isn't resumable."""
    if not is_resumable(program):
        return None
    first = next((ln.strip() for ln in (program.get("rationale") or "").splitlines() if ln.strip()), "")
    if first.startswith("#"):
        return first.lstrip("#").strip()
    if first.startswith(RATIONALE_FAILED):
        return "The rationale could not be written"
    return "Generation stopped before the end"


# Params: ($1 athlete id, $2 minutes). The worker runs it too, through
# `program_sql.psycopg` (PERF-17).
GENERATION_PROGRESS = """
    SELECT gp.id AS program_id,
           gp.duration_weeks * gp.sessions_per_week AS planned,
           (SELECT COUNT(DISTINCT ps.id) FROM program_sessions ps
              JOIN session_exercises se ON se.session_id = ps.id
             WHERE ps.program_id = gp.id) AS saved,
           (SELECT COALESCE(SUM(estimated_cost_usd), 0) FROM generation_log gl
             WHERE gl.program_id = gp.id) AS spent
    FROM generated_programs gp
    WHERE gp.athlete_id = $1 AND gp.status = 'draft'
      AND GREATEST(gp.created_at, COALESCE(gp.updated_at, gp.created_at))
          > NOW() - make_interval(mins => $2)
    ORDER BY GREATEST(gp.created_at, COALESCE(gp.updated_at, gp.created_at)) DESC
    LIMIT 1"""


async def generation_progress(conn, athlete_id: int, within_minutes: int) -> dict | None:
    """What a running generation has saved so far (UX-1): the athlete's draft
    created or reopened in the last `within_minutes` — a new run inserts it at
    PLAN, a resume bumps updated_at — with its sessions saved with exercises,
    the planned count and the logged spend. None before the draft exists.
    The status poll asks here only when the worker's own report is missing."""
    from web.async_db import async_fetch_one
    return await async_fetch_one(conn, GENERATION_PROGRESS, athlete_id, within_minutes)


async def generation_stats(conn, athlete_id: int, program_id: int | None = None) -> dict | None:
    """What generating a program took (UX-32): {"program_id", "sessions", "cost",
    "minutes"}, for `program_id` or else the athlete's newest generated program.
    None when nothing was logged for it (an imported program). `minutes` is the
    span of its attempts, None past an hour: a resume or a later regenerate
    stretches the span far beyond the work."""
    from web.async_db import async_fetch_one
    row = await async_fetch_one(
        conn,
        """
        SELECT gl.program_id, COUNT(DISTINCT (gl.week_number, gl.day_number)) AS sessions,
               COALESCE(SUM(gl.estimated_cost_usd), 0) AS cost,
               EXTRACT(EPOCH FROM MAX(gl.created_at) - MIN(gl.created_at)) AS seconds
        FROM generation_log gl
        JOIN generated_programs gp ON gp.id = gl.program_id
        WHERE gp.athlete_id = $1 AND ($2::int IS NULL OR gp.id = $2)
        GROUP BY gl.program_id
        ORDER BY gl.program_id DESC
        LIMIT 1
        """,
        athlete_id, program_id,
    )
    if not row:
        return None
    seconds = float(row["seconds"] or 0)
    return {"program_id": row["program_id"], "sessions": row["sessions"], "cost": float(row["cost"]),
            "minutes": max(1, round(seconds / 60)) if 0 < seconds <= 3600 else None}


async def latest_stopped_draft(conn, athlete_id: int, within_minutes: int) -> dict | None:
    """The athlete's newest draft created in the last `within_minutes` that a
    failed job left resumable (UX-2), else None."""
    from web.async_db import async_fetch_all
    rows = await async_fetch_all(
        conn,
        f"""
        SELECT {_HEAD_COLUMNS} FROM generated_programs
        WHERE athlete_id = $1 AND status = 'draft'
          AND created_at > NOW() - make_interval(mins => $2)
        ORDER BY created_at DESC
        LIMIT 3
        """,
        athlete_id, within_minutes,
    )
    return next((r for r in rows if is_resumable(r)), None)


# What a route needs to check and act on a program (PERF-11), without the
# snapshots, the plan or the outcome. `generation_params` holds only `resume`,
# as a flag: all that `is_resumable` and the action buttons read of it.
_HEAD_COLUMNS = """
    id, athlete_id, name, status, phase, start_date, duration_weeks, sessions_per_week,
    macrocycle_id, rationale,
    jsonb_build_object('resume', jsonb_typeof(generation_params->'resume') = 'object'
                                 AND generation_params->'resume' <> '{}'::jsonb) AS generation_params"""


async def get_program_head(conn, program_id: int) -> dict | None:
    """The program without its large columns: see `_HEAD_COLUMNS`."""
    from web.async_db import async_fetch_one
    return await async_fetch_one(
        conn, f"SELECT {_HEAD_COLUMNS} FROM generated_programs WHERE id = $1", program_id)


async def get_program(conn, program_id: int) -> dict | None:
    from web.async_db import async_fetch_one
    return await async_fetch_one(
        conn,
        "SELECT * FROM generated_programs WHERE id = $1",
        program_id,
    )


async def get_all_programs(conn, athlete_id: int) -> list[dict]:
    from web.async_db import async_fetch_all

    from shared.constants import MAX_PROGRAM_LIST_ROWS
    return await async_fetch_all(
        conn,
        f"""
        SELECT id, name, phase, status, start_date, duration_weeks, sessions_per_week,
               created_at, outcome_summary
        FROM generated_programs
        WHERE athlete_id = $1
        ORDER BY created_at DESC
        LIMIT {MAX_PROGRAM_LIST_ROWS}
        """,
        athlete_id,
    )


async def get_program_volume_by_week(conn, program_id: int, weeks: list[dict] | None = None) -> list[dict]:
    """Compute prescribed and actual weekly volume (sets × reps × weight_kg).

    Returns a list of {week, prescribed, actual} dicts sorted by week.
    actual is None for weeks with no logged exercises (renders as a gap in the chart).
    `weeks`: `get_program_weeks`' answer when the caller has it, which already
    holds every prescribed row (PERF-13).
    """
    from web.async_db import async_fetch_all

    if weeks is not None:
        se_rows = [{**ex, "week_number": w["week_number"]} for w in weeks for s in w["sessions"]
                   for ex in s["exercises"] if ex["absolute_weight_kg"] is not None]
    else:
        se_rows = await async_fetch_all(
            conn,
            """
            SELECT ps.week_number, se.sets, se.reps, se.absolute_weight_kg
            FROM program_sessions ps
            JOIN session_exercises se ON se.session_id = ps.id
            WHERE ps.program_id = $1 AND se.absolute_weight_kg IS NOT NULL
            """,
            program_id,
        )

    tle_rows = await async_fetch_all(
        conn,
        """
        SELECT ps.week_number, tle.sets_completed, tle.reps_per_set, tle.weight_kg
        FROM program_sessions ps
        JOIN training_logs tl ON tl.session_id = ps.id
        JOIN training_log_exercises tle ON tle.log_id = tl.id
        WHERE ps.program_id = $1
          AND tle.weight_kg IS NOT NULL
          AND tle.sets_completed IS NOT NULL
        """,
        program_id,
    )

    prescribed: dict[int, float] = {}
    for row in se_rows:
        wk = row["week_number"]
        reps = _representative_reps_per_set(row["reps"])
        if reps is None:
            continue
        prescribed[wk] = prescribed.get(wk, 0.0) + row["sets"] * reps * float(row["absolute_weight_kg"])

    actual: dict[int, float] = {}
    for row in tle_rows:
        wk = row["week_number"]
        rps = row["reps_per_set"]
        if not rps:
            continue
        try:
            avg_reps = sum(int(r) for r in rps) / len(rps)
        except (ValueError, TypeError):
            continue
        actual[wk] = actual.get(wk, 0.0) + row["sets_completed"] * avg_reps * float(row["weight_kg"])

    all_weeks = sorted(set(list(prescribed.keys()) + list(actual.keys())))
    return [
        {
            "week": wk,
            "prescribed": round(prescribed.get(wk, 0.0)),
            "actual": round(actual[wk]) if wk in actual else None,
        }
        for wk in all_weeks
    ]


async def get_program_weeks(conn, program_id: int) -> list[dict]:
    """Return sessions grouped by week, each with their exercises."""
    return (await get_weeks_by_program(conn, [program_id]))[program_id]


async def get_weeks_by_program(conn, program_ids: list[int]) -> dict[int, list[dict]]:
    """`get_program_weeks` for several programs in the same two queries (PERF-12)."""
    from web.async_db import async_fetch_all
    sessions = await async_fetch_all(
        conn,
        """
        SELECT ps.program_id, ps.id, ps.week_number, ps.day_number, ps.session_label,
               ps.estimated_duration_minutes, ps.focus_area,
               tl.id AS log_id
        FROM program_sessions ps
        LEFT JOIN training_logs tl ON tl.session_id = ps.id
        WHERE ps.program_id = ANY($1::int[])
        ORDER BY ps.program_id, ps.week_number, ps.day_number
        """,
        program_ids,
    )

    exercises_by_session: dict[int, list] = {}
    all_session_ids = [s["id"] for s in sessions]
    if all_session_ids:
        exercises = await async_fetch_all(
            conn,
            """
            SELECT id, session_id, exercise_order, exercise_name, sets, reps,
                   intensity_pct, intensity_reference, absolute_weight_kg,
                   rest_seconds, rpe_target, selection_rationale, complex_id, notes
            FROM session_exercises
            WHERE session_id = ANY($1::int[])
            ORDER BY session_id, exercise_order
            """,
            all_session_ids,
        )
        for ex in exercises:
            row = dict(ex)
            # A snatch-grip push press at 60 % of the snatch is assistance, not a warm-up —
            # the badge needs the exercise to be a competition lift (or its variant) too.
            row["is_comp_lift"] = is_competition_lift(ex["exercise_name"], ex["intensity_reference"])
            row["is_warmup"] = (row["is_comp_lift"]
                                and is_warmup_set(ex["intensity_reference"], ex["intensity_pct"]))
            exercises_by_session.setdefault(ex["session_id"], []).append(row)

    # Group sessions by program and week
    by_program: dict[int, dict[int, list]] = {pid: {} for pid in program_ids}
    for s in sessions:
        s["exercises"] = exercises_by_session.get(s["id"], [])
        by_program[s.pop("program_id")].setdefault(s["week_number"], []).append(s)

    return {pid: [{"week_number": wn, "sessions": ws} for wn, ws in sorted(weeks.items())]
            for pid, weeks in by_program.items()}


async def get_flagged_sessions(conn, program_id: int) -> set[tuple[int, int]]:
    """(week, day) of the sessions saved with unresolved validation errors
    (UX-47). program_sessions has no status: a flagged session is one whose
    final attempt is generation_log's kept candidate."""
    from program_audit import final_attempts_sql
    from web.async_db import async_fetch_all
    rows = await async_fetch_all(conn, final_attempts_sql("week_number, day_number", "$1"), program_id)
    return {(r["week_number"], r["day_number"]) for r in rows if r["outcome"] == "flagged"}


async def complete_program(conn, program_id: int, athlete_id: int) -> "ProgramOutcome":
    """Compute outcome metrics and mark program as completed.

    feedback.py uses psycopg2 internally, so we open a dedicated synchronous
    connection for that work, in a thread so the event loop keeps serving other
    requests (BUG-52), and leave the asyncpg conn untouched.
    Returns the outcome (also persisted to generated_programs.outcome_summary).
    """
    return await asyncio.to_thread(_complete_program_sync, program_id, athlete_id)


def _complete_program_sync(program_id: int, athlete_id: int) -> "ProgramOutcome":
    from feedback import compute_outcome, save_outcome
    from web.deps import get_settings

    from shared.db import get_connection

    sync_conn = get_connection(get_settings().database_url)
    try:
        outcome = compute_outcome(program_id, athlete_id, sync_conn)
        save_outcome(outcome, sync_conn)
        sync_conn.commit()
    finally:
        sync_conn.close()
    return outcome


async def advance_macrocycle(program_id: int, outcome) -> dict | None:
    """Re-flow the completed program's macrocycle (PLAN-3e) on a psycopg2
    connection in a thread, like complete_program. Returns
    macrocycle.reflow_after_completion's dict, or None when the program is not
    a macrocycle block."""
    return await asyncio.to_thread(_advance_macrocycle_sync, program_id, outcome)


def _advance_macrocycle_sync(program_id: int, outcome) -> dict | None:
    from macrocycle import reflow_after_completion
    from web.deps import get_settings

    from shared.db import get_connection

    sync_conn = get_connection(get_settings().database_url)
    try:
        info = reflow_after_completion(sync_conn, program_id, outcome)
        sync_conn.commit()
    finally:
        sync_conn.close()
    return info


async def get_macrocycle_view(conn, athlete_id: int, macrocycle_id: int | None = None) -> dict | None:
    """The macrocycle (by id, else the athlete's active one) with display rows:
    {"id", "status", "competition_date", "total_weeks", "rows", "next"} where
    `next` is the first planned block, and `can_generate` says whether every
    earlier block is completed or abandoned."""
    from macrocycle import block_rows
    from web.async_db import async_fetch_all, async_fetch_one

    if macrocycle_id is not None:
        mc = await async_fetch_one(conn, "SELECT * FROM macrocycles WHERE id = $1 AND athlete_id = $2",
                                   macrocycle_id, athlete_id)
    else:
        mc = await async_fetch_one(
            conn, "SELECT * FROM macrocycles WHERE athlete_id = $1 AND status = 'active' "
                  "ORDER BY created_at DESC LIMIT 1", athlete_id)
    if not mc:
        return None
    programs = await async_fetch_all(
        conn, "SELECT id, status, macrocycle_block_index FROM generated_programs "
              "WHERE macrocycle_id = $1 AND athlete_id = $2", mc["id"], athlete_id)
    rows = block_rows(mc["blocks"], programs)
    nxt = next((r for r in rows if r["status"] == "planned"), None)
    earlier = [r for r in rows if nxt and r["index"] < nxt["index"]]
    return {
        "id": mc["id"], "status": mc["status"], "competition_date": mc["competition_date"],
        "total_weeks": sum(r["weeks"] for r in rows), "rows": rows, "next": nxt,
        "can_generate": nxt is not None and mc["status"] == "active"
                        and all(r["status"] in ("completed", "abandoned") for r in earlier),
    }


async def delete_program(conn, program_id: int, athlete_id: int):
    """Permanently delete a program and all its sessions/exercises.

    Nulls out the back-references from training_logs and training_log_exercises
    first (those FKs have no ON DELETE CASCADE), then deletes the program row
    which cascades to program_sessions → session_exercises → generation_log.
    Coach grades that compare the program are deleted with it.
    Training log entries themselves are preserved (just unlinked from the program).
    """
    from web.async_db import async_execute

    from shared.program_sql import DELETE_STATEMENTS
    # One SQL text with eval/model_baseline (CLEAN-3); every statement is
    # scoped to this athlete's programs.
    for sql in DELETE_STATEMENTS:
        await async_execute(conn, sql, [program_id], athlete_id)


async def abandon_program(conn, program_id: int, athlete_id: int):
    from web.async_db import async_execute
    await async_execute(
        conn,
        "UPDATE generated_programs SET status = 'abandoned', updated_at = NOW() WHERE id = $1 AND athlete_id = $2",
        program_id, athlete_id,
    )


async def get_athlete_maxes(conn, athlete_id: int) -> list[dict]:
    """Return recorded maxes plus estimated maxes for any missing exercises.

    Each row includes is_estimated=True/False so the template can style them differently.
    """
    from assess import estimate_missing_maxes
    from web.async_db import async_fetch_all
    from weight_resolver import build_maxes_dict

    from shared.exercise_mapping import EXERCISE_NAME_TO_INTENSITY_REF

    rows = await async_fetch_all(
        conn,
        """
        SELECT e.name AS exercise_name, am.weight_kg, am.date_achieved
        FROM athlete_maxes am
        JOIN exercises e ON am.exercise_id = e.id
        WHERE am.athlete_id = $1 AND am.max_type = 'current'
        ORDER BY e.name
        """,
        athlete_id,
    )
    result = [dict(r, is_estimated=False) for r in rows]

    known = build_maxes_dict([{"name": r["exercise_name"], "weight_kg": r["weight_kg"]} for r in rows])
    estimated = estimate_missing_maxes(known)
    ref_to_name = {v: k for k, v in EXERCISE_NAME_TO_INTENSITY_REF.items()}
    # {ref: kg} floats since A-R8 — the old (kg, source) tuple unpack TypeError'd
    # the dashboard for any athlete with a snatch/C&J max (audit5-H1)
    for ref, kg in sorted(estimated.items()):
        name = ref_to_name.get(ref, ref.replace("_", " ").title())
        result.append({
            "exercise_name": name,
            "weight_kg": kg,
            "date_achieved": None,
            "is_estimated": True,
        })

    result.sort(key=lambda r: r["exercise_name"])
    return result


async def delete_athlete_max(conn, athlete_id: int, exercise_name: str):
    from web.async_db import async_execute
    exercise_id = await _get_exercise_id(conn, exercise_name)
    if exercise_id is None:
        raise ValueError(f"Exercise '{exercise_name}' not found")
    await async_execute(
        conn,
        """
        DELETE FROM athlete_maxes
        WHERE athlete_id = $1 AND exercise_id = $2 AND max_type = 'current'
        """,
        athlete_id, exercise_id,
    )


async def _get_exercise_id(conn, exercise_name: str) -> int | None:
    """Look up exercise_id by name (case-insensitive), with in-process cache."""
    from web.async_db import async_fetch_all, async_fetch_one
    key = exercise_name.lower()
    if key in _exercise_id_cache:
        return _exercise_id_cache[key]
    # Cache miss: populate the full exercise name→id map in one query
    if not _exercise_id_cache:
        rows = await async_fetch_all(conn, "SELECT id, name FROM exercises")
        for row in rows:
            _exercise_id_cache[row["name"].lower()] = row["id"]
        if key in _exercise_id_cache:
            return _exercise_id_cache[key]
    # Fall back to single lookup (handles exercises added after cache was populated)
    row = await async_fetch_one(conn, "SELECT id FROM exercises WHERE LOWER(name) = LOWER($1)", exercise_name)
    if row:
        _exercise_id_cache[key] = row["id"]
        return row["id"]
    return None


async def _write_athlete_max(
    conn, athlete_id: int, exercise_id: int, weight_kg: float, date_achieved, notes: str | None = None,
    source: str = "manual",
):
    """Upsert the 'current' max row for (athlete_id, exercise_id) and append the
    value to `athlete_max_history` (FEAT-13), on the caller's transaction. The
    only writer of `athlete_maxes` in the web app; `source` is one of
    `schema_enums.MAX_SOURCES`.

    When notes is None the existing notes value is preserved (COALESCE).
    """
    from web.async_db import async_execute
    from web.queries.max_history import record_max_history
    await async_execute(
        conn,
        """
        INSERT INTO athlete_maxes (athlete_id, exercise_id, weight_kg, max_type, date_achieved, notes)
        VALUES ($1, $2, $3, 'current', $4, $5)
        ON CONFLICT (athlete_id, exercise_id) WHERE max_type = 'current'
        DO UPDATE SET weight_kg     = EXCLUDED.weight_kg,
                      date_achieved = EXCLUDED.date_achieved,
                      notes         = COALESCE(EXCLUDED.notes, athlete_maxes.notes)
        """,
        athlete_id, exercise_id, weight_kg, date_achieved, notes,
    )
    await record_max_history(conn, athlete_id, exercise_id, weight_kg, date_achieved, source)


async def upsert_athlete_max(
    conn, athlete_id: int, exercise_name: str, weight_kg: float, date_achieved, source: str = "manual"
) -> tuple[bool, float | None]:
    """Insert or update the 'current' max for a given exercise name.

    Looks up exercise_id from the exercises table by name (case-insensitive).
    Raises ValueError if the exercise name is not found.
    Returns (is_pr, previous_kg) — is_pr is True when weight_kg beats the previous record.
    """
    from web.async_db import async_fetch_one
    exercise_id = await _get_exercise_id(conn, exercise_name)
    if exercise_id is None:
        raise ValueError(f"Exercise '{exercise_name}' not found in exercises table")

    existing = await async_fetch_one(
        conn,
        "SELECT weight_kg FROM athlete_maxes WHERE athlete_id = $1 AND exercise_id = $2 AND max_type = 'current'",
        athlete_id, exercise_id,
    )
    prev_kg = float(existing["weight_kg"]) if existing else None
    is_pr = prev_kg is None or weight_kg > prev_kg

    await _write_athlete_max(conn, athlete_id, exercise_id, weight_kg, date_achieved, source=source)
    return is_pr, prev_kg


async def activate_program(conn, program_id: int, athlete_id: int, start_date: date):
    """Supersede the athlete's active program, then activate this one — only
    if it is a draft: defense-in-depth behind the router's 409 so a concurrent
    transition can't flip a non-draft program to active (audit5 web-L1). One
    SQL text with import_program_md.activate (CLEAN-3). `start_date` is the
    athlete's local today: week 1 starts on activation, not on the day the
    draft was generated (BUG-13). The athlete's row is locked first, so two
    activations at once can't both end up active (BUG-45)."""
    from web.async_db import async_execute

    from shared.program_sql import ACTIVATE_DRAFT, LOCK_ATHLETE, SUPERSEDE_OTHER_ACTIVE
    await async_execute(conn, LOCK_ATHLETE, athlete_id)
    await async_execute(conn, SUPERSEDE_OTHER_ACTIVE, athlete_id, program_id)
    await async_execute(conn, ACTIVATE_DRAFT, athlete_id, program_id, start_date)
