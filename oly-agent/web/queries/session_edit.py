"""Edit one exercise or one session of a stored program (FEAT-1).

Only a draft or the active program, and only a session with no training log.
A swap stays inside the exercise's movement family and the athlete's
catalogue (avoid list, blocks); the regenerate itself runs in the worker
(`session_regen`).
"""

from web.async_db import async_fetch_all, async_fetch_one

from shared.exercise_mapping import EXERCISE_NAME_TO_INTENSITY_REF, needs_blocks
from shared.formulas import round_kg

EDITABLE_STATUSES = ("draft", "active")


async def editable_exercise(conn, program_id: int, session_exercise_id: int) -> dict | None:
    """The row with its program / session context, or None when it isn't in
    that program."""
    return await async_fetch_one(
        conn,
        """
        SELECT se.id, se.exercise_name, se.exercise_id, se.intensity_pct, se.intensity_reference,
               se.absolute_weight_kg, se.complex_id, se.notes,
               ps.id AS session_id, ps.week_number, ps.day_number,
               gp.id AS program_id, gp.athlete_id, gp.status, gp.phase,
               e.movement_family,
               EXISTS (SELECT 1 FROM training_logs tl WHERE tl.session_id = ps.id) AS logged
        FROM session_exercises se
        JOIN program_sessions ps ON ps.id = se.session_id
        JOIN generated_programs gp ON gp.id = ps.program_id
        LEFT JOIN exercises e ON e.id = se.exercise_id
        WHERE se.id = $1 AND gp.id = $2
        """,
        session_exercise_id, program_id,
    )


async def editable_session(conn, program_id: int, week: int, day: int) -> dict | None:
    return await async_fetch_one(
        conn,
        """
        SELECT ps.id, ps.session_label, gp.athlete_id, gp.status,
               gp.generation_params ? 'resume' AS resumable_plan,
               EXISTS (SELECT 1 FROM training_logs tl WHERE tl.session_id = ps.id) AS logged
        FROM program_sessions ps JOIN generated_programs gp ON gp.id = ps.program_id
        WHERE gp.id = $1 AND ps.week_number = $2 AND ps.day_number = $3
        """,
        program_id, week, day,
    )


async def swap_options(conn, athlete_id: int, family: str | None, current: str) -> list[str]:
    """Same-family catalogue names, minus the avoid list, the from-blocks
    lifts for an athlete without blocks (DOG-2n), and the current one."""
    if not family:
        return []
    athlete = await async_fetch_one(
        conn, "SELECT available_equipment, exercise_preferences FROM athletes WHERE id = $1", athlete_id) or {}
    avoid = {str(a).lower() for a in ((athlete.get("exercise_preferences") or {}).get("avoid") or [])}
    has_blocks = "blocks" in (athlete.get("available_equipment") or [])
    rows = await async_fetch_all(
        conn,
        "SELECT name FROM exercises WHERE movement_family = $1 ORDER BY complexity_level NULLS LAST, name",
        family,
    )
    return [r["name"] for r in rows
            if r["name"].lower() != current.lower() and r["name"].lower() not in avoid
            and (has_blocks or not needs_blocks(r["name"]))]


async def apply_swap(conn, row: dict, new_name: str, maxes: dict[str, float]) -> None:
    """The new exercise keeps the prescription (sets, reps, %); its reference
    is the catalogue's for that name, else the old one, and its kg is
    re-resolved (None when no max is known for the reference)."""
    ref = EXERCISE_NAME_TO_INTENSITY_REF.get(new_name, row["intensity_reference"])
    pct = row["intensity_pct"]
    kg = round_kg(maxes[ref] * float(pct) / 100) if pct is not None and ref in maxes else None
    if pct is None:
        kg = row["absolute_weight_kg"]          # an unloaded / coach-set row keeps its load
    note = f"swapped from {row['exercise_name']}"
    await async_fetch_one(
        conn,
        """
        UPDATE session_exercises
           SET exercise_name = $2,
               exercise_id = (SELECT id FROM exercises WHERE LOWER(name) = LOWER($2) LIMIT 1),
               intensity_reference = $3, absolute_weight_kg = $4,
               notes = CASE WHEN COALESCE(notes, '') = '' THEN $5 ELSE notes || '; ' || $5 END
         WHERE id = $1
        RETURNING id
        """,
        row["id"], new_name, ref, kg, note,
    )
