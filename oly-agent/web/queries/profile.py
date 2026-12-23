# web/queries/profile.py
"""DB queries for athlete profile viewing and editing."""

from datetime import date

from web.formparse import parse_float as _float  # finite + bounded (WEB-L4)
from web.formparse import parse_int as _int
from web.options import FIELD_BOUNDS as _B


def _date(v):
    """Parse an ISO date string to datetime.date — asyncpg rejects raw strings
    on DATE params (WEB-H3). Unparseable/blank values become NULL."""
    if not v:
        return None
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(v)
    except (ValueError, TypeError):
        return None


async def get_athlete(conn, athlete_id: int) -> dict | None:
    from web.async_db import async_fetch_one
    return await async_fetch_one(
        conn,
        """
        SELECT id, name, email, username, level, biological_sex,
               bodyweight_kg, height_cm, date_of_birth, weight_class,
               training_age_years, sessions_per_week, session_duration_minutes,
               available_equipment, technical_faults, injuries, notes,
               lift_emphasis, strength_limiters, competition_experience, olympic_lifting_experience, timezone,
               COALESCE(exercise_preferences, '{}'::jsonb) AS exercise_preferences
        FROM athletes
        WHERE id = $1
        """,
        athlete_id,
    )


async def get_active_goal(conn, athlete_id: int) -> dict | None:
    from web.async_db import async_fetch_one
    return await async_fetch_one(
        conn,
        """
        SELECT id, goal, competition_date, competition_name,
               target_snatch_kg, target_cj_kg, target_total_kg, notes
        FROM athlete_goals
        WHERE athlete_id = $1 AND is_active = TRUE
        ORDER BY priority DESC, id DESC
        LIMIT 1
        """,
        athlete_id,
    )


async def upsert_goal(conn, athlete_id: int, data: dict):
    """Update the active goal row if one exists, otherwise insert a new one."""
    from web.async_db import async_execute, async_fetch_one

    existing = await async_fetch_one(
        conn,
        "SELECT id FROM athlete_goals WHERE athlete_id = $1 AND is_active = TRUE ORDER BY priority DESC, id DESC LIMIT 1",
        athlete_id,
    )

    if existing:
        await async_execute(
            conn,
            """
            UPDATE athlete_goals SET
                goal               = $1,
                competition_date   = $2,
                competition_name   = $3,
                target_snatch_kg   = $4,
                target_cj_kg       = $5,
                target_total_kg    = $6,
                notes              = $7
            WHERE id = $8
            """,
            data["goal"],
            _date(data.get("competition_date")),
            data.get("competition_name") or None,
            _float(data.get("target_snatch_kg")),
            _float(data.get("target_cj_kg")),
            _float(data.get("target_total_kg")),
            data.get("notes") or None,
            existing["id"],
        )
    else:
        await async_execute(
            conn,
            """
            INSERT INTO athlete_goals
                (athlete_id, goal, competition_date, competition_name,
                 target_snatch_kg, target_cj_kg, target_total_kg, notes, is_active, priority)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, TRUE, 1)
            """,
            athlete_id,
            data["goal"],
            _date(data.get("competition_date")),
            data.get("competition_name") or None,
            _float(data.get("target_snatch_kg")),
            _float(data.get("target_cj_kg")),
            _float(data.get("target_total_kg")),
            data.get("notes") or None,
        )


async def update_profile(conn, athlete_id: int, data: dict):
    from web.async_db import async_execute

    await async_execute(
        conn,
        """
        UPDATE athletes SET
            name                    = $1,
            email                   = $2,
            level                   = $3,
            biological_sex          = $4,
            date_of_birth           = $5,
            bodyweight_kg           = $6,
            height_cm               = $7,
            weight_class            = $8,
            training_age_years      = $9,
            sessions_per_week       = $10,
            session_duration_minutes= $11,
            available_equipment     = $12,
            technical_faults        = $13,
            injuries                = $14,
            notes                   = $15,
            lift_emphasis           = $16,
            strength_limiters       = $17,
            competition_experience  = $18,
            olympic_lifting_experience = $22,
            timezone                = $19,
            exercise_preferences    = COALESCE(exercise_preferences, '{}'::jsonb) || jsonb_build_object('prefs', $21::jsonb),
            updated_at              = NOW()
        WHERE id = $20
        """,
        data["name"],
        data.get("email") or None,
        data["level"],
        data.get("biological_sex") or None,
        _date(data.get("date_of_birth")),
        _float(data.get("bodyweight_kg")),
        _float(data.get("height_cm")),
        data.get("weight_class") or None,
        _float(data.get("training_age_years")),
        # CHECK BETWEEN 1 AND 14 — out-of-range falls back to the default (audit3-M2).
        # Bounds come from web/options.py, the same source as the form's
        # min/max, so the two can't disagree (FE-M7).
        _int(data.get("sessions_per_week"),
             lo=_B["sessions_per_week"]["min"], hi=_B["sessions_per_week"]["max"]) or 4,
        _int(data.get("session_duration_minutes"),
             lo=_B["session_duration_minutes"]["min"], hi=_B["session_duration_minutes"]["max"]) or 90,
        data.get("available_equipment") or [],
        data.get("technical_faults") or [],
        data.get("injuries") or None,
        data.get("notes") or None,
        data.get("lift_emphasis") or "balanced",
        data.get("strength_limiters") or [],
        data.get("competition_experience") or "none",
        data.get("timezone") or "UTC",
        athlete_id,
        # PLAN-2 training preferences; "avoid" is preserved by ||. A dict, not
        # json.dumps(...): the pool's JSONB codec encodes it, and a pre-encoded
        # string was stored as a JSON *string* that crashed the profile page.
        data.get("prefs") or {},
        bool(data.get("olympic_lifting_experience")),
    )


async def update_password(conn, athlete_id: int, new_hash: str) -> int:
    """Store the hash and end every session of the account (SEC-1). Returns the
    new session version, which the browser that made the change takes over."""
    from web.async_db import async_execute_returning
    return await async_execute_returning(
        conn,
        "UPDATE athletes SET password_hash = $1, session_version = session_version + 1, updated_at = NOW() "
        "WHERE id = $2 RETURNING session_version",
        new_hash, athlete_id,
    )


async def end_sessions(conn, athlete_id: int, version: int) -> None:
    """Logout: end every session of the account (SEC-1). `version` is the
    caller's own — one that is already revoked must not end the live ones."""
    from web.async_db import async_execute
    await async_execute(
        conn,
        "UPDATE athletes SET session_version = $2::int + 1 WHERE id = $1 AND session_version <= $2::int",
        athlete_id, version,
    )


async def update_username(conn, athlete_id: int, new_username: str):
    """ValueError when the name is taken — found by the check, or by the UNIQUE
    constraint when another request took it in between (BUG-51). The caller
    must not query again after the latter: the transaction is aborted, and the
    COMMIT that ends it rolls it back."""
    from asyncpg import UniqueViolationError
    from web.async_db import async_execute, async_fetch_one
    taken = f"Username '{new_username}' is already taken."
    existing = await async_fetch_one(
        conn,
        "SELECT id FROM athletes WHERE username = $1 AND id != $2",
        new_username, athlete_id,
    )
    if existing:
        raise ValueError(taken)
    try:
        await async_execute(
            conn,
            "UPDATE athletes SET username = $1, updated_at = NOW() WHERE id = $2",
            new_username, athlete_id,
        )
    except UniqueViolationError as e:
        raise ValueError(taken) from e
