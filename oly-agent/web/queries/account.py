# web/queries/account.py
"""Everything one account owns: its data export and its deletion (FEAT-17).

Both list the tables by hand. `tests/test_account.py` walks the foreign keys
the migrations declare and fails when a table that hangs off `athletes` is in
none of the lists below, so a new one can't be left out unnoticed.
"""

from datetime import UTC, date, datetime
from decimal import Decimal

from web.async_db import async_execute, async_fetch_all, async_fetch_one

from shared.program_sql import DELETE_KEEPING_GRADES

# ── Delete ───────────────────────────────────────────────────────────────────

# (table, statement), in an order every foreign key allows; $1 = athlete ids
# int[]. The programs go first, through the shared statements, because
# generated_programs.goal_id and training_logs.session_id don't cascade.
DELETE_ORDER: tuple[tuple[str, str], ...] = (
    ("training_log_sets", "DELETE FROM training_log_sets WHERE log_exercise_id IN "
                          "(SELECT x.id FROM training_log_exercises x JOIN training_logs l ON l.id = x.log_id "
                          "WHERE l.athlete_id = ANY($1::int[]))"),
    ("training_log_exercises", "DELETE FROM training_log_exercises WHERE log_id IN "
                               "(SELECT id FROM training_logs WHERE athlete_id = ANY($1::int[]))"),
    ("training_logs", "DELETE FROM training_logs WHERE athlete_id = ANY($1::int[])"),
    ("macrocycles", "DELETE FROM macrocycles WHERE athlete_id = ANY($1::int[])"),
    ("athlete_goals", "DELETE FROM athlete_goals WHERE athlete_id = ANY($1::int[])"),
    ("athlete_maxes", "DELETE FROM athlete_maxes WHERE athlete_id = ANY($1::int[])"),
    ("athlete_max_history", "DELETE FROM athlete_max_history WHERE athlete_id = ANY($1::int[])"),
    ("competition_results", "DELETE FROM competition_results WHERE athlete_id = ANY($1::int[])"),
    ("coach_presets", "DELETE FROM coach_presets WHERE account_id = ANY($1::int[])"),
    ("coach_athletes", "DELETE FROM coach_athletes WHERE coach_id = ANY($1::int[]) OR athlete_id = ANY($1::int[])"),
    ("athletes", "DELETE FROM athletes WHERE id = ANY($1::int[])"),
)
# Deleted by DELETE_KEEPING_GRADES: the programs, and what cascades from them.
DELETED_WITH_PROGRAMS = frozenset({"generated_programs", "program_sessions", "session_exercises", "generation_log"})
# Kept, with every reference to the account set to NULL by its foreign keys.
KEPT_ANONYMOUS = {
    "llm_spend": "what the server's paid calls cost; the totals must not shrink with an account",
    "coach_labels": "the verdicts the generator's changes are measured against (migration 0034)",
}
# A note is free text that can name the athlete or the coach, so it doesn't stay
# on a kept grade. $1 = athlete ids, $2 = their program ids; runs while the
# grades still point at both.
CLEAR_GRADE_NOTES = """
    UPDATE coach_labels SET note = NULL
    WHERE note IS NOT NULL AND (coach_account_id = ANY($1::int[])
                                OR program_a_id = ANY($2::int[]) OR program_b_id = ANY($2::int[]))"""

_HAS_LOGIN = "username IS NOT NULL AND password_hash IS NOT NULL"


async def get_login(conn, account_id: int) -> dict | None:
    return await async_fetch_one(
        conn, "SELECT id, name, username, password_hash, is_admin FROM athletes WHERE id = $1", account_id)


async def lock_account(conn, account_id: int) -> None:
    """Held to the end of the transaction. A program insert for the athlete
    waits for it (its foreign key locks this row), then fails, so a run that
    slips past the in-flight check leaves nothing behind. An administrator's
    locks every administrator's, in one order: two who delete themselves at
    once wait for each other, and the second is then the last."""
    await async_fetch_all(conn, """
        SELECT id FROM athletes
        WHERE id = $1 OR (is_admin AND (SELECT is_admin FROM athletes WHERE id = $1))
        ORDER BY id FOR UPDATE
    """, account_id)


async def is_last_admin(conn, account_id: int) -> bool:
    """The account is an admin and no other admin can sign in."""
    admins = await async_fetch_all(conn, f"SELECT id FROM athletes WHERE is_admin AND {_HAS_LOGIN}")
    ids = {a["id"] for a in admins or []}
    return account_id in ids and ids == {account_id}


async def deletion_summary(conn, account_id: int) -> dict:
    """What deleting the account removes, for the confirmation page:
    {"programs", "logs", "maxes", "athletes": [...], "unlinked": [...], "coaches": [...]}.

    `athletes` are deleted with it — added by this coach, no login, no other
    coach (COACH-2: nobody could reach them again); `unlinked` stay."""
    counts = await async_fetch_one(conn, """
        SELECT (SELECT count(*) FROM generated_programs WHERE athlete_id = $1) AS programs,
               (SELECT count(*) FROM training_logs WHERE athlete_id = $1) AS logs,
               (SELECT count(*) FROM athlete_maxes WHERE athlete_id = $1) AS maxes
    """, account_id) or {"programs": 0, "logs": 0, "maxes": 0}
    linked = await async_fetch_all(conn, """
        SELECT a.id, a.name,
               (ca.origin = 'created' AND (a.username IS NULL OR a.password_hash IS NULL)
                AND NOT EXISTS (SELECT 1 FROM coach_athletes o
                                WHERE o.athlete_id = a.id AND o.coach_id <> $1)) AS goes,
               (SELECT count(*) FROM generated_programs g WHERE g.athlete_id = a.id) AS programs,
               (SELECT count(*) FROM training_logs l WHERE l.athlete_id = a.id) AS logs
        FROM coach_athletes ca JOIN athletes a ON a.id = ca.athlete_id
        WHERE ca.coach_id = $1
        ORDER BY lower(a.name), a.id
    """, account_id)
    coaches = await async_fetch_all(conn, """
        SELECT a.name FROM coach_athletes ca JOIN athletes a ON a.id = ca.coach_id
        WHERE ca.athlete_id = $1 ORDER BY lower(a.name), a.id
    """, account_id)
    return {**counts, "athletes": [a for a in linked if a["goes"]],
            "unlinked": [a for a in linked if not a["goes"]], "coaches": coaches}


async def delete_athletes(conn, athlete_ids: list[int]) -> None:
    """Delete these athletes and every row they own, but the KEPT_ANONYMOUS ones.
    The caller's transaction makes it all or nothing."""
    rows = await async_fetch_all(
        conn, "SELECT id FROM generated_programs WHERE athlete_id = ANY($1::int[])", athlete_ids)
    programs = [r["id"] for r in rows or []]
    await async_execute(conn, CLEAR_GRADE_NOTES, athlete_ids, programs)
    for sql in DELETE_KEEPING_GRADES:
        await async_execute(conn, sql, programs, None)
    present = await existing_tables(conn, [table for table, _ in DELETE_ORDER])
    for table, sql in DELETE_ORDER:
        if table in present:
            await async_execute(conn, sql, athlete_ids)


async def existing_tables(conn, tables: list[str]) -> set[str]:
    """Those of `tables` the database has: a table from a migration that isn't
    applied yet is skipped instead of failing the request."""
    rows = await async_fetch_all(
        conn, "SELECT t FROM unnest($1::text[]) AS t WHERE to_regclass(t) IS NOT NULL", tables)
    return {r["t"] for r in rows or []}


# ── Export ───────────────────────────────────────────────────────────────────

# Never exported, from the athlete row or the copy of it stored on a program.
SECRET_FIELDS = frozenset({"password_hash", "session_version"})
# Row ids of the shared catalogue and corpus: they mean nothing outside this
# database. The sources a session cited are exported by title instead.
_INTERNAL_FIELDS = frozenset({"exercise_id", "complex_id", "source_chunk_ids", "source_principle_ids",
                              "knowledge_sources_used"})

# key in the file → (table, query); $1 = the account's athlete id.
EXPORT_QUERIES: dict[str, tuple[str, str]] = {
    "goals": ("athlete_goals", "SELECT * FROM athlete_goals WHERE athlete_id = $1 ORDER BY id"),
    "maxes": ("athlete_maxes", "SELECT e.name AS exercise_name, m.* FROM athlete_maxes m "
                               "JOIN exercises e ON e.id = m.exercise_id WHERE m.athlete_id = $1 ORDER BY m.id"),
    "macrocycles": ("macrocycles", "SELECT * FROM macrocycles WHERE athlete_id = $1 ORDER BY id"),
    "programs": ("generated_programs", "SELECT * FROM generated_programs WHERE athlete_id = $1 ORDER BY id"),
    "program_sessions": ("program_sessions", """
        SELECT s.* FROM program_sessions s JOIN generated_programs p ON p.id = s.program_id
        WHERE p.athlete_id = $1 ORDER BY s.program_id, s.week_number, s.day_number"""),
    "session_exercises": ("session_exercises", """
        SELECT x.* FROM session_exercises x JOIN program_sessions s ON s.id = x.session_id
        JOIN generated_programs p ON p.id = s.program_id
        WHERE p.athlete_id = $1 ORDER BY x.session_id, x.exercise_order, x.id"""),
    "training_logs": ("training_logs", "SELECT * FROM training_logs WHERE athlete_id = $1 ORDER BY log_date, id"),
    "training_log_exercises": ("training_log_exercises", """
        SELECT x.* FROM training_log_exercises x JOIN training_logs l ON l.id = x.log_id
        WHERE l.athlete_id = $1 ORDER BY x.log_id, x.id"""),
    "training_log_sets": ("training_log_sets", """
        SELECT s.* FROM training_log_sets s JOIN training_log_exercises x ON x.id = s.log_exercise_id
        JOIN training_logs l ON l.id = x.log_id
        WHERE l.athlete_id = $1 ORDER BY s.log_exercise_id, s.set_number"""),
    "max_history": ("athlete_max_history", """
        SELECT e.name AS exercise_name, h.* FROM athlete_max_history h JOIN exercises e ON e.id = h.exercise_id
        WHERE h.athlete_id = $1 ORDER BY h.set_on, h.id"""),
    "meet_results": ("competition_results",
                     "SELECT * FROM competition_results WHERE athlete_id = $1 ORDER BY meet_date, id"),
    "saved_briefs": ("coach_presets", "SELECT * FROM coach_presets WHERE account_id = $1 ORDER BY id"),
    # the programs it compares may be a coached athlete's: ids only, no names
    "labels": ("coach_labels", "SELECT * FROM coach_labels WHERE coach_account_id = $1 ORDER BY id"),
}
# Owned tables the export leaves out, and why.
NOT_EXPORTED = {
    "generation_log": "prompts and replies: they quote the knowledge corpus",
    "coach_athletes": "names other people's accounts",
    "llm_spend": "the server's own bookkeeping",
}
# Nested under their parent rather than listed at the top: (child, parent, the child's column, key).
_NESTING = (("session_exercises", "program_sessions", "session_id", "exercises"),
            ("program_sessions", "programs", "program_id", "sessions"),
            ("training_log_sets", "training_log_exercises", "log_exercise_id", "sets"),
            ("training_log_exercises", "training_logs", "log_id", "exercises"))


def json_value(value):
    """`json.dumps(default=…)` for what asyncpg returns."""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    raise TypeError(f"{type(value).__name__} is not JSON-serialisable")


def _clean(row: dict) -> dict:
    row = {k: v for k, v in row.items() if k not in SECRET_FIELDS | _INTERNAL_FIELDS}
    if isinstance(row.get("athlete_snapshot"), dict):
        row["athlete_snapshot"] = {k: v for k, v in row["athlete_snapshot"].items() if k not in SECRET_FIELDS}
    return row


async def account_export(conn, account_id: int) -> dict | None:
    """The account's own data as one JSON-ready document; None when it is gone."""
    from web.queries.share import sources_by_program
    athlete = await async_fetch_one(conn, "SELECT * FROM athletes WHERE id = $1", account_id)
    if athlete is None:
        return None
    present = await existing_tables(conn, sorted({table for table, _ in EXPORT_QUERIES.values()}))
    data = {key: [_clean(r) for r in await async_fetch_all(conn, sql, account_id)] if table in present else []
            for key, (table, sql) in EXPORT_QUERIES.items()}
    for child, parent, column, key in _NESTING:
        by_parent: dict[int, list[dict]] = {}
        for row in data.pop(child):
            by_parent.setdefault(row.pop(column), []).append(row)
        for row in data[parent]:
            row[key] = by_parent.get(row["id"], [])
    if data["programs"]:
        cited = await sources_by_program(conn, [p["id"] for p in data["programs"]])
        for p in data["programs"]:
            for s in p["sessions"]:
                s["cited_sources"] = cited[p["id"]].get(f"{s['week_number']}-{s['day_number']}", {})
    return {"format": "oly-agent-account-export", "version": 1, "exported_at": datetime.now(UTC),
            "units": "kg", "athlete": _clean(athlete), **data}
