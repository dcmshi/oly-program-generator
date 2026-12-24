# shared/program_sql.py
"""
Program lifecycle SQL kept once for both drivers (CLEAN-3).

The web app runs these through asyncpg (`$1`, `$2` placeholders); the CLIs and
eval harnesses through psycopg2 (`%s`-style). Each statement is written once
in asyncpg form and converted with `psycopg(sql)` / `psycopg_params(...)`, so
an invariant like "NULL the training-log back-references before deleting a
program" (those FKs have no ON DELETE CASCADE — CLAUDE.md) cannot drift
between the two copies it used to live in.

Deleting:  DELETE_STATEMENTS, in order, in one transaction. Params: ($1 program
           ids int[], $2 athlete id or NULL). With an athlete id every
           statement is scoped to that athlete's programs, so a caller can
           never detach another athlete's logs even if the router's ownership
           check is bypassed. A coach's grades of the programs go with them;
           DELETE_KEEPING_GRADES, for a whole account, leaves them (FEAT-17).
Activating: LOCK_ATHLETE ($1 athlete id), SUPERSEDE_OTHER_ACTIVE, then
           ACTIVATE_DRAFT, in one transaction. The last two take ($1 athlete
           id, $2 program id) and, for ACTIVATE_DRAFT, ($3 start date): the
           athlete's local today, or an importer's own first-session date.
           Only a draft becomes active (audit5 web-L1). The program's week
           counts from start_date, which was the generation day, so a draft
           activated three weeks later opened on week 3 (BUG-13); a planned
           end_date moves with it.
"""

import re

UNLINK_LOG_EXERCISES = """
    UPDATE training_log_exercises SET session_exercise_id = NULL
    WHERE session_exercise_id IN (
        SELECT se.id FROM session_exercises se
        JOIN program_sessions ps ON ps.id = se.session_id
        JOIN generated_programs gp ON gp.id = ps.program_id
        WHERE ps.program_id = ANY($1::int[]) AND ($2::int IS NULL OR gp.athlete_id = $2::int)
    )"""

UNLINK_LOGS = """
    UPDATE training_logs SET session_id = NULL
    WHERE session_id IN (
        SELECT ps.id FROM program_sessions ps
        JOIN generated_programs gp ON gp.id = ps.program_id
        WHERE ps.program_id = ANY($1::int[]) AND ($2::int IS NULL OR gp.athlete_id = $2::int)
    )"""

# A grade compares two programs; without one of them it goes. Its foreign keys
# are ON DELETE SET NULL (migration 0034), so nothing else would remove it.
DELETE_GRADES = """
    DELETE FROM coach_labels cl USING generated_programs gp
    WHERE gp.id = ANY($1::int[]) AND ($2::int IS NULL OR gp.athlete_id = $2::int)
      AND gp.id IN (cl.program_a_id, cl.program_b_id)"""

# cascades to program_sessions → session_exercises → generation_log
DELETE_PROGRAMS = """
    DELETE FROM generated_programs
    WHERE id = ANY($1::int[]) AND ($2::int IS NULL OR athlete_id = $2::int)"""

DELETE_KEEPING_GRADES: tuple[str, ...] = (UNLINK_LOG_EXERCISES, UNLINK_LOGS, DELETE_PROGRAMS)
DELETE_STATEMENTS: tuple[str, ...] = (DELETE_GRADES, *DELETE_KEEPING_GRADES)

# BUG-45: under READ COMMITTED two concurrent activations each miss the other's
# uncommitted row, and `uq_programs_one_active` (migration 0027) would fail the
# second. With the lock it waits here, then supersedes the first's. NO KEY
# UPDATE, not UPDATE: it doesn't block the foreign-key checks of a generation
# or a training log being saved for the athlete meanwhile.
LOCK_ATHLETE = """
    SELECT id FROM athletes WHERE id = $1 FOR NO KEY UPDATE"""

SUPERSEDE_OTHER_ACTIVE = """
    UPDATE generated_programs SET status = 'superseded', updated_at = NOW()
    WHERE athlete_id = $1 AND status = 'active' AND id != $2"""

ACTIVATE_DRAFT = """
    UPDATE generated_programs
    SET status = 'active', updated_at = NOW(), start_date = $3::date,
        end_date = CASE WHEN end_date IS NULL THEN NULL
                        ELSE $3::date + (duration_weeks * 7 - 1) END
    WHERE id = $2 AND athlete_id = $1 AND status = 'draft'"""

_PLACEHOLDER = re.compile(r"\$(\d+)")


def psycopg(sql: str) -> str:
    """asyncpg `$n` placeholders → psycopg2 named `%(pn)s` (a `$n` used twice
    stays one parameter). The statements above contain no literal `%`."""
    return _PLACEHOLDER.sub(r"%(p\1)s", sql)


def psycopg_params(*args) -> dict:
    """Positional arguments in `$n` order → psycopg2's named parameters."""
    return {f"p{i}": v for i, v in enumerate(args, 1)}
