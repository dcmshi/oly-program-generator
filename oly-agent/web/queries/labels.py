"""Coach labels — pairwise program grades (FEAT-6)."""

from web.async_db import async_fetch_all, async_fetch_one


async def table_ready(conn) -> bool:
    """Migration 0024 applied? The page says so instead of failing before it is."""
    row = await async_fetch_one(conn, "SELECT to_regclass('coach_labels') IS NOT NULL AS ok")
    return bool(row and row["ok"])


async def labelable_programs(conn, athlete_id: int) -> list[dict]:
    """The athlete's programs that have sessions, newest first."""
    return await async_fetch_all(
        conn,
        """
        SELECT gp.id, gp.name, gp.status, gp.phase, gp.duration_weeks, gp.created_at
        FROM generated_programs gp
        WHERE gp.athlete_id = $1
          AND EXISTS (SELECT 1 FROM program_sessions ps WHERE ps.program_id = gp.id)
        ORDER BY gp.created_at DESC, gp.id DESC
        """,
        athlete_id,
    )


async def program_view(conn, program_id: int) -> str:
    """One line per session (`explain.program_view_lines`, warm-ups left out) —
    the same view of a program the rationale step reads."""
    from explain import program_view_lines
    from web.queries.program import get_program_weeks

    sessions = [
        {"week": s["week_number"], "day": s["day_number"], "label": s["session_label"],
         "exercises": [dict(ex) for ex in s["exercises"]]}
        for week in await get_program_weeks(conn, program_id) for s in week["sessions"]
    ]
    return program_view_lines(sessions)


async def get_label(conn, account_id: int, a: int, b: int) -> dict | None:
    return await async_fetch_one(
        conn,
        "SELECT * FROM coach_labels WHERE coach_account_id = $1 AND program_a_id = $2 AND program_b_id = $3",
        account_id, a, b,
    )


async def save_label(conn, account_id: int, a: int, b: int, preferred: str, criteria: dict[str, str],
                     note: str | None, shown_a_left: bool) -> None:
    """`compared` is what the grade still says once an account's deletion has
    taken the programs (migration 0034). No names: they can hold the athlete's."""
    await async_fetch_one(
        conn,
        """
        INSERT INTO coach_labels (coach_account_id, program_a_id, program_b_id, preferred, criteria, note,
                                  shown_a_left, compared)
        VALUES ($1, $2, $3, $4, $5, $6, $7, COALESCE((
            SELECT jsonb_object_agg(CASE WHEN p.id = $2 THEN 'a' ELSE 'b' END,
                                    jsonb_build_object('phase', p.phase, 'duration_weeks', p.duration_weeks,
                                                       'model', p.generation_params->>'model'))
            FROM generated_programs p WHERE p.id IN ($2, $3)), '{}'::jsonb))
        ON CONFLICT (coach_account_id, program_a_id, program_b_id)
        DO UPDATE SET preferred = EXCLUDED.preferred, criteria = EXCLUDED.criteria, note = EXCLUDED.note,
                      shown_a_left = EXCLUDED.shown_a_left, compared = EXCLUDED.compared, updated_at = now()
        RETURNING id
        """,
        account_id, a, b, preferred, criteria, note, shown_a_left,
    )


async def recent_labels(conn, account_id: int, athlete_id: int, limit: int = 20) -> list[dict]:
    """Each links to its two programs, so a grade that lost one is left out."""
    return await async_fetch_all(
        conn,
        """
        SELECT cl.program_a_id, cl.program_b_id, cl.preferred, cl.updated_at,
               pa.name AS name_a, pb.name AS name_b
        FROM coach_labels cl
        JOIN generated_programs pa ON pa.id = cl.program_a_id
        JOIN generated_programs pb ON pb.id = cl.program_b_id
        WHERE cl.coach_account_id = $1 AND pa.athlete_id = $2
        ORDER BY cl.updated_at DESC
        LIMIT $3
        """,
        account_id, athlete_id, limit,
    )
