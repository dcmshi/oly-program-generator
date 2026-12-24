"""Mid-block re-dosing of the active program (FEAT-4, GEN-3).

Reads the unlogged sessions, the current maxes and the logs since the last
adaptation; `redose` computes the changes; `apply_changes` writes them. Only
an *active* program's sessions with no training log are ever touched.
"""

from datetime import UTC, datetime

from redose import (
    Adaptation,
    RowChange,
    adaptation_from_logs,
    apply_adaptation,
    redose_for_maxes,
    summarize,
)
from web.async_db import async_execute, async_fetch_all

from shared.exercise_mapping import COMP_LIFT_REFS
from shared.timeutil import today_in_tz

_REMAINING_ROWS = """
    SELECT se.id, se.exercise_name, se.sets, se.reps, se.intensity_pct,
           se.intensity_reference, se.absolute_weight_kg, se.complex_id,
           ps.week_number, ps.day_number
    FROM session_exercises se
    JOIN program_sessions ps ON ps.id = se.session_id
    WHERE ps.program_id = $1
      AND NOT EXISTS (SELECT 1 FROM training_logs tl WHERE tl.session_id = ps.id)
    ORDER BY ps.week_number, ps.day_number, se.exercise_order
"""


async def remaining_rows(conn, program_id: int) -> list[dict]:
    """The unlogged sessions' exercises, each complex with its definition as
    `complex` so `redose.apply_adaptation` judges it by its components (BUG-27)."""
    rows = [dict(r) for r in await async_fetch_all(conn, _REMAINING_ROWS, program_id)]
    complex_ids = sorted({r["complex_id"] for r in rows if r.get("complex_id")})
    if complex_ids:
        defs = {c["id"]: dict(c) for c in await async_fetch_all(
            conn,
            "SELECT id, name, intensity_reference, exercises_ordered"
            " FROM exercise_complexes WHERE id = ANY($1::int[])",
            complex_ids,
        )}
        for r in rows:
            if r.get("complex_id") in defs:
                r["complex"] = defs[r["complex_id"]]
    return rows


async def effective_maxes(conn, athlete_id: int, phase: str | None) -> dict[str, float]:
    """The maxes generation would use today: recorded + estimated, with the
    goal's targets in realization (`weight_resolver.apply_projected_maxes`)."""
    from web.queries.dashboard import get_athlete_timezone
    from web.queries.profile import get_active_goal
    from web.queries.program import get_athlete_maxes
    from weight_resolver import apply_projected_maxes, build_maxes_dict

    rows = await get_athlete_maxes(conn, athlete_id)
    maxes = build_maxes_dict([{"name": r["exercise_name"], "weight_kg": r["weight_kg"]} for r in rows])
    return apply_projected_maxes(maxes, await get_active_goal(conn, athlete_id), phase or "",
                                 today=today_in_tz(await get_athlete_timezone(conn, athlete_id)))


def _last_adapted_log_id(program: dict) -> int:
    adaptations = (program.get("generation_params") or {}).get("adaptations") or []
    return max((int(a.get("through_log_id") or 0) for a in adaptations), default=0)


async def log_metrics(conn, program_id: int, after_log_id: int) -> dict:
    """RPE deviations, comp-lift make rates and the logged-session count of the
    program's logs with id > ``after_log_id`` (same readings as feedback.py)."""
    rows = await async_fetch_all(
        conn,
        """
        SELECT tl.id AS log_id, tl.session_id,
               tle.rpe - se.rpe_target AS deviation,
               CASE WHEN se.intensity_reference = ANY($3::text[]) THEN tle.make_rate END AS make_rate
        FROM training_logs tl
        JOIN program_sessions ps ON ps.id = tl.session_id
        LEFT JOIN training_log_exercises tle ON tle.log_id = tl.id
        LEFT JOIN session_exercises se ON se.id = tle.session_exercise_id
        WHERE ps.program_id = $1 AND tl.id > $2
        """,
        program_id, after_log_id, list(COMP_LIFT_REFS),
    )
    return {
        "rpe_deviations": [float(r["deviation"]) for r in rows if r["deviation"] is not None],
        "make_rates": [float(r["make_rate"]) for r in rows if r["make_rate"] is not None],
        "logged_sessions": len({r["session_id"] for r in rows}),
        "through_log_id": max((r["log_id"] for r in rows), default=after_log_id),
    }


async def preview(conn, program: dict) -> dict:
    """What the two re-doses would change now, for the program page.

    ``{"maxes": {"changes", "lines", "sessions"} | None,
       "adapt": {"adaptation", "changes", "lines", "sessions"} | None}``.
    """
    out: dict = {"maxes": None, "adapt": None}
    if program.get("status") != "active":
        return out
    rows = await remaining_rows(conn, program["id"])
    if not rows:
        return out
    maxes = await effective_maxes(conn, program["athlete_id"], program.get("phase"))

    def pack(changes: list[RowChange]) -> dict:
        return {"changes": changes, "lines": summarize(changes),
                "sessions": len({(c.week_number, c.day_number) for c in changes})}

    by_max = redose_for_maxes(rows, maxes)
    if by_max:
        out["maxes"] = pack(by_max)
    metrics = await log_metrics(conn, program["id"], _last_adapted_log_id(program))
    adaptation = adaptation_from_logs(metrics["rpe_deviations"], metrics["make_rates"],
                                      metrics["logged_sessions"])
    if adaptation is not None:
        changes = apply_adaptation(rows, maxes, adaptation)
        if changes:
            out["adapt"] = {**pack(changes), "adaptation": adaptation,
                            "through_log_id": metrics["through_log_id"]}
    return out


async def apply_changes(conn, program_id: int, changes: list[RowChange]) -> int:
    """Write the changes, each only while its session is still unlogged and
    the program still active. Returns the number of rows written."""
    if not changes:
        return 0
    rows = await async_fetch_all(
        conn,
        """
        UPDATE session_exercises se
           SET intensity_pct = c.pct, sets = c.sets, absolute_weight_kg = c.kg
          FROM unnest($2::int[], $3::numeric[], $4::int[], $5::numeric[]) AS c(id, pct, sets, kg),
               program_sessions ps, generated_programs gp
         WHERE se.id = c.id AND ps.id = se.session_id AND gp.id = ps.program_id
           AND gp.id = $1 AND gp.status = 'active'
           AND NOT EXISTS (SELECT 1 FROM training_logs tl WHERE tl.session_id = ps.id)
        RETURNING se.id
        """,
        program_id, [c.id for c in changes], [c.new_pct for c in changes],
        [c.new_sets for c in changes], [c.new_kg for c in changes],
    )
    return len(rows)


async def record(conn, program_id: int, changes: list[RowChange],
                 adaptation: Adaptation | None = None, through_log_id: int | None = None) -> None:
    """Append the re-dose to `generation_params` (`maxes_updates` / `adaptations`),
    so the page can say what changed and a used-up set of logs is not
    offered again."""
    entry: dict = {"at": datetime.now(UTC).isoformat(timespec="seconds"), "rows": len(changes),
                   "sessions": len({(c.week_number, c.day_number) for c in changes})}
    key = "maxes_updates"
    if adaptation is not None:
        key = "adaptations"
        entry.update(intensity_delta=adaptation.intensity_delta, volume_delta=adaptation.volume_delta,
                     labels=adaptation.labels, avg_rpe_deviation=adaptation.avg_rpe_deviation,
                     avg_make_rate=adaptation.avg_make_rate, through_log_id=through_log_id)
    await async_execute(
        conn,
        f"""
        UPDATE generated_programs
           SET generation_params = jsonb_set(
                   COALESCE(generation_params, '{{}}'::jsonb), '{{{key}}}',
                   COALESCE(generation_params->'{key}', '[]'::jsonb) || $2::jsonb),
               updated_at = now()
         WHERE id = $1
        """,
        program_id, [entry],               # the jsonb codec encodes it
    )
