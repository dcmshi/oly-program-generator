# web/queries/coach.py
"""DB queries for coach ↔ athlete links (COACH-2, migration 0021), the roster
(FEAT-18) and saved briefs (FEAT-21, migration 0032).

A link is made one of two ways: an athlete with a login grants a coach's
username access ('granted'), or a coach adds an athlete who has no login of
their own ('created'). Only the coach side of a link may act as the athlete.
"""

from program_audit import final_attempts_sql
from web.async_db import async_execute, async_execute_returning, async_fetch_all, async_fetch_one
from web.queries.program import _HEAD_COLUMNS

from shared.program_sql import DELETE_GRADES


async def is_linked(conn, coach_id: int, athlete_id: int) -> bool:
    row = await async_fetch_one(
        conn, "SELECT 1 AS ok FROM coach_athletes WHERE coach_id = $1 AND athlete_id = $2", coach_id, athlete_id)
    return row is not None


async def list_coached_athletes(conn, coach_id: int) -> list[dict]:
    """The athletes this account coaches, with their active program (if any)."""
    return await async_fetch_all(conn, """
        SELECT a.id, a.name, a.level, a.sessions_per_week, ca.origin,
               (a.username IS NOT NULL AND a.password_hash IS NOT NULL) AS has_login,
               (SELECT g.name FROM generated_programs g
                 WHERE g.athlete_id = a.id AND g.status = 'active'
                 ORDER BY g.id DESC LIMIT 1) AS active_program
        FROM coach_athletes ca
        JOIN athletes a ON a.id = ca.athlete_id
        WHERE ca.coach_id = $1
        ORDER BY lower(a.name), a.id
    """, coach_id)


async def list_coaches(conn, athlete_id: int) -> list[dict]:
    """The accounts this athlete has given access to."""
    return await async_fetch_all(conn, """
        SELECT a.id, a.name, a.username, ca.origin, ca.created_at
        FROM coach_athletes ca
        JOIN athletes a ON a.id = ca.coach_id
        WHERE ca.athlete_id = $1
        ORDER BY lower(a.name), a.id
    """, athlete_id)


async def create_managed_athlete(conn, coach_id: int, *, name: str, level: str,
                                 sessions_per_week: int, bodyweight_kg: float | None,
                                 biological_sex: str | None) -> int:
    """An athlete without a login, coached by `coach_id`. The rest of the
    profile (maxes, faults, goals …) is filled in on the profile page while
    acting as them."""
    athlete_id = await async_execute_returning(conn, """
        INSERT INTO athletes (name, level, sessions_per_week, bodyweight_kg, biological_sex, timezone)
        VALUES ($1, $2, $3, $4, $5, (SELECT timezone FROM athletes WHERE id = $6))
        RETURNING id
    """, name, level, sessions_per_week, bodyweight_kg, biological_sex, coach_id)
    await async_execute(conn, "INSERT INTO coach_athletes (coach_id, athlete_id, origin) VALUES ($1, $2, 'created')",
                        coach_id, athlete_id)
    return athlete_id


async def find_account_by_username(conn, username: str) -> dict | None:
    """An account that can log in (a coach must be able to sign in to act)."""
    return await async_fetch_one(conn, """
        SELECT id, name, username FROM athletes
        WHERE username = $1 AND password_hash IS NOT NULL
    """, username)


async def grant(conn, athlete_id: int, coach_id: int) -> bool:
    """The athlete gives `coach_id` access. False when it already existed."""
    row = await async_fetch_one(conn, """
        INSERT INTO coach_athletes (coach_id, athlete_id, origin) VALUES ($1, $2, 'granted')
        ON CONFLICT (coach_id, athlete_id) DO NOTHING
        RETURNING coach_id
    """, coach_id, athlete_id)
    return row is not None


async def revoke(conn, coach_id: int, athlete_id: int) -> None:
    await async_execute(conn, "DELETE FROM coach_athletes WHERE coach_id = $1 AND athlete_id = $2",
                        coach_id, athlete_id)


async def remove_athlete(conn, coach_id: int, athlete_id: int) -> str | None:
    """A coach drops an athlete. One they created, with no login and no other
    coach, is deleted with all their data (nobody could reach it again);
    otherwise only the link goes. Returns "deleted", "unlinked" or None when
    there was no link."""
    row = await async_fetch_one(conn, """
        SELECT ca.origin,
               (a.username IS NOT NULL AND a.password_hash IS NOT NULL) AS has_login,
               (SELECT count(*) FROM coach_athletes o WHERE o.athlete_id = a.id AND o.coach_id <> $1) AS other_coaches
        FROM coach_athletes ca JOIN athletes a ON a.id = ca.athlete_id
        WHERE ca.coach_id = $1 AND ca.athlete_id = $2
    """, coach_id, athlete_id)
    if row is None:
        return None
    if row["origin"] == "created" and not row["has_login"] and row["other_coaches"] == 0:
        # not an account deletion: the grades of their programs go too (FEAT-17)
        programs = await async_fetch_all(conn, "SELECT id FROM generated_programs WHERE athlete_id = $1", athlete_id)
        await async_execute(conn, DELETE_GRADES, [p["id"] for p in programs], athlete_id)
        await async_execute(conn, "DELETE FROM athletes WHERE id = $1", athlete_id)
        return "deleted"
    await revoke(conn, coach_id, athlete_id)
    return "unlinked"


async def get_roster_data(conn, athlete_ids: list[int]) -> dict[str, list[dict]]:
    """What the roster shows of these athletes (FEAT-18; `web.roster` turns it
    into rows), in five queries however many there are. The caller takes the ids
    from `list_coached_athletes`, which is what limits them to linked ones."""
    # the goal is the one `dashboard.get_goal_progress` shows
    people = await async_fetch_all(conn, """
        SELECT a.id, a.timezone, a.exercise_preferences -> 'prefs' -> 'training_weekdays' AS training_weekdays,
               (SELECT MAX(tl.log_date) FROM training_logs tl WHERE tl.athlete_id = a.id) AS last_log,
               g.competition_date, g.competition_name
        FROM athletes a
        LEFT JOIN LATERAL (SELECT competition_date, competition_name FROM athlete_goals
                            WHERE athlete_id = a.id AND is_active = TRUE
                            ORDER BY priority DESC, id DESC LIMIT 1) g ON TRUE
        WHERE a.id = ANY($1::int[])
    """, athlete_ids)
    # the active program and the newest draft; model-eval drafts don't count (QA-1)
    programs = await async_fetch_all(conn, f"""
        SELECT DISTINCT ON (athlete_id, status) {_HEAD_COLUMNS}
        FROM generated_programs
        WHERE athlete_id = ANY($1::int[])
          AND (status = 'active' OR (status = 'draft' AND name NOT LIKE '%[baseline:%'))
        ORDER BY athlete_id, status, created_at DESC, id DESC
    """, athlete_ids)
    program_ids = [p["id"] for p in programs]
    sessions = await async_fetch_all(conn, """
        SELECT ps.program_id, ps.week_number, ps.day_number, tl.id IS NOT NULL AS logged
        FROM program_sessions ps
        LEFT JOIN training_logs tl ON tl.session_id = ps.id
        WHERE ps.program_id = ANY($1::int[])
        ORDER BY ps.program_id, ps.week_number, ps.day_number
    """, program_ids)
    # the logged rows `feedback._rpe_deviations` and `_make_rates` read, in program order
    entries = await async_fetch_all(conn, """
        SELECT ps.program_id, tle.rpe, se.rpe_target, tle.make_rate, se.intensity_reference
        FROM training_log_exercises tle
        JOIN session_exercises se ON tle.session_exercise_id = se.id
        JOIN program_sessions ps ON se.session_id = ps.id
        WHERE ps.program_id = ANY($1::int[]) AND (tle.rpe IS NOT NULL OR tle.make_rate IS NOT NULL)
        ORDER BY ps.program_id, ps.week_number, ps.day_number, se.exercise_order
    """, program_ids)
    # `program.get_flagged_sessions` for every program at once
    flagged = await async_fetch_all(conn, f"""
        SELECT p.id AS program_id, f.week_number, f.day_number
        FROM unnest($1::int[]) AS p(id)
        CROSS JOIN LATERAL ({final_attempts_sql("week_number, day_number", "p.id")}) f
        WHERE f.outcome = 'flagged'
    """, program_ids)
    return {"people": people, "programs": programs, "sessions": sessions, "entries": entries, "flagged": flagged}


# ── Saved briefs (FEAT-21). Every statement is keyed on the login ────────────

async def list_presets(conn, account_id: int) -> list[dict]:
    return await async_fetch_all(
        conn, "SELECT id, name, constraints FROM coach_presets WHERE account_id = $1 ORDER BY lower(name), id",
        account_id)


async def save_preset(conn, account_id: int, name: str, constraints: dict, preset_id: int | None = None) -> int | None:
    """Save a brief under `name`; its id. A brief of that name is replaced only
    when it is `preset_id`, the one the form was filled from; else None."""
    return await async_execute_returning(conn, """
        INSERT INTO coach_presets AS cp (account_id, name, constraints) VALUES ($1, $2, $3::jsonb)
        ON CONFLICT (account_id, name) DO UPDATE
            SET constraints = EXCLUDED.constraints, updated_at = now()
            WHERE cp.id = $4::int
        RETURNING id
    """, account_id, name, constraints, preset_id)


async def rename_preset(conn, account_id: int, preset_id: int, name: str) -> str:
    """"renamed", "taken" (another brief has the name) or "missing"."""
    row = await async_fetch_one(conn, """
        SELECT EXISTS (SELECT 1 FROM coach_presets WHERE account_id = $1 AND id = $2) AS found,
               EXISTS (SELECT 1 FROM coach_presets WHERE account_id = $1 AND name = $3 AND id <> $2) AS taken
    """, account_id, preset_id, name) or {}
    if not row.get("found"):
        return "missing"
    if row["taken"]:
        return "taken"
    await async_execute(conn, "UPDATE coach_presets SET name = $3, updated_at = now() WHERE account_id = $1 AND id = $2",
                        account_id, preset_id, name)
    return "renamed"


async def delete_preset(conn, account_id: int, preset_id: int) -> None:
    await async_execute(conn, "DELETE FROM coach_presets WHERE account_id = $1 AND id = $2", account_id, preset_id)
