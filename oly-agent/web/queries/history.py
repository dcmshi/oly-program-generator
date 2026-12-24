# web/queries/history.py
"""DB queries for exercise history view."""


async def list_logged_exercises(conn, athlete_id: int) -> list[dict]:
    """Every exercise the athlete has logged, the most recent first, with how
    often, when last and the heaviest load (UX-23: the history index). An entry
    with every rep missed holds the load tried, which is no best."""
    from web.async_db import async_fetch_all

    from shared.constants import MAX_HISTORY_ROWS

    # grouped the way get_exercise_history matches a name: ignoring case
    return await async_fetch_all(
        conn,
        f"""
        SELECT MIN(tle.exercise_name) AS exercise_name, COUNT(*) AS entries,
               MAX(tl.log_date) AS last_date, MAX(tle.weight_kg) FILTER (WHERE tle.make_rate IS DISTINCT FROM 0) AS best_kg
        FROM training_log_exercises tle
        JOIN training_logs tl ON tl.id = tle.log_id
        WHERE tl.athlete_id = $1 AND tle.exercise_name IS NOT NULL
        GROUP BY LOWER(tle.exercise_name)
        ORDER BY last_date DESC, exercise_name
        LIMIT {MAX_HISTORY_ROWS}
        """,
        athlete_id,
    )


async def get_exercise_history(conn, athlete_id: int, exercise_name: str) -> list[dict]:
    """Logged entries for a given exercise, most recent first (capped at
    MAX_HISTORY_ROWS), each with its `sets` when it was logged set by set."""
    from web.async_db import async_fetch_all
    from web.queries.log_session import SETS_COLUMN
    from web.set_log import stored_sets

    from shared.constants import MAX_HISTORY_ROWS

    rows = await async_fetch_all(
        conn,
        f"""
        SELECT
            tl.log_date,
            COALESCE(gp.name, '(deleted program)') AS program_name,
            ps.week_number,
            ps.day_number,
            tle.sets_completed,
            tle.reps_per_set,
            tle.weight_kg,
            tle.prescribed_weight_kg,
            tle.weight_deviation_kg,
            tle.rpe,
            tle.rpe_deviation,
            tle.make_rate,
            tle.technical_notes,
            tle.video_url,
            {SETS_COLUMN}
        FROM training_log_exercises tle
        JOIN training_logs tl      ON tl.id  = tle.log_id
        -- LEFT: delete_program NULLs tl.session_id but preserves the log —
        -- history must still show those entries (WEB-M6)
        LEFT JOIN program_sessions ps   ON ps.id  = tl.session_id
        LEFT JOIN generated_programs gp ON gp.id  = ps.program_id
        WHERE tl.athlete_id = $1
          AND LOWER(tle.exercise_name) = LOWER($2)
        ORDER BY tl.log_date DESC, tl.id DESC
        LIMIT {MAX_HISTORY_ROWS}
        """,
        athlete_id, exercise_name,
    )
    return [{**row, "sets": stored_sets(row)} for row in rows]


def compute_history_summary(rows: list[dict]) -> dict:
    """Compute summary stats from history rows."""
    weights = [float(r["weight_kg"]) for r in rows if r["weight_kg"] is not None]
    # FEAT-8: the make rate over the logged entries that recorded one (stored
    # as a fraction; optional in the log form, so absent ≠ 0)
    rates = [float(r["make_rate"]) for r in rows if r.get("make_rate") is not None]
    make_rate_pct = round(sum(rates) / len(rates) * 100) if rates else None
    if not weights:
        return {"total": len(rows), "best_kg": None, "latest_kg": None, "trend": None,
                "make_rate_pct": make_rate_pct, "make_rate_n": len(rates)}

    # Trend: compare avg of 3 most recent vs next 3
    trend = None
    if len(weights) >= 4:
        recent = sum(weights[:3]) / 3
        older  = sum(weights[3 : min(6, len(weights))]) / len(weights[3 : min(6, len(weights))])
        diff = recent - older
        if diff > 1.5:
            trend = "up"
        elif diff < -1.5:
            trend = "down"
        else:
            trend = "flat"

    return {
        "total":     len(rows),
        # every rep missed: the load tried, not a best
        "best_kg":   max((float(r["weight_kg"]) for r in rows
                          if r["weight_kg"] is not None and r.get("make_rate") != 0), default=None),
        "latest_kg": weights[0] if weights else None,
        "trend":     trend,
        "make_rate_pct": make_rate_pct,
        "make_rate_n":   len(rates),
    }
