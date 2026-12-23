# oly-agent/tests/test_program_sql.py
"""CLEAN-3: the program delete / activate SQL is written once (shared/program_sql)
and run by both drivers — the web app (asyncpg) and the CLIs (psycopg2)."""

import asyncio
import sys
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent.parent))

from shared.program_sql import (
    ACTIVATE_DRAFT,
    DELETE_GRADES,
    DELETE_KEEPING_GRADES,
    DELETE_STATEMENTS,
    LOCK_ATHLETE,
    SUPERSEDE_OTHER_ACTIVE,
    psycopg,
    psycopg_params,
)


def test_placeholders_convert_to_named_psycopg_params():
    assert psycopg("WHERE a = $1 AND ($2::int IS NULL OR b = $2::int)") == \
        "WHERE a = %(p1)s AND (%(p2)s::int IS NULL OR b = %(p2)s::int)"
    assert psycopg_params([3], None) == {"p1": [3], "p2": None}
    assert all("%" not in sql for sql in (*DELETE_STATEMENTS, SUPERSEDE_OTHER_ACTIVE, ACTIVATE_DRAFT))


def test_delete_unlinks_the_training_logs_before_the_cascade():
    grades, first, second, last = DELETE_STATEMENTS
    assert "training_log_exercises" in first and "training_logs" in second
    assert last.strip().startswith("DELETE FROM generated_programs")
    # the grades' foreign keys are SET NULL (0034): found while the program is there
    assert grades == DELETE_GRADES and "DELETE FROM coach_labels" in grades
    assert DELETE_KEEPING_GRADES == (first, second, last)


def test_replacing_an_import_deletes_its_grades_before_the_programs():
    import import_program_csv
    with patch("import_program_csv.execute") as ex:
        import_program_csv.delete_import(MagicMock(), [7])
    sent = [c.args[1:] for c in ex.call_args_list]
    assert sent[-2] == (psycopg(DELETE_GRADES), {"p1": [7], "p2": None})
    assert sent[-1][0].startswith("DELETE FROM generated_programs")


def _captured_async(fn, *args):
    seen = []

    async def fake(conn, sql, *params):
        seen.append((sql, params))

    with patch("web.async_db.async_execute", fake):
        asyncio.run(fn(MagicMock(), *args))
    return seen


def test_web_delete_and_activate_run_the_shared_text():
    from web.queries import program as pq

    deleted = _captured_async(pq.delete_program, 7, 3)
    assert [sql for sql, _ in deleted] == list(DELETE_STATEMENTS)
    assert all(params == ([7], 3) for _, params in deleted)
    activated = _captured_async(pq.activate_program, 7, 3, date(2026, 12, 8))
    # BUG-45: the athlete row is locked before anything is read or superseded
    assert activated == [(LOCK_ATHLETE, (3,)), (SUPERSEDE_OTHER_ACTIVE, (3, 7)), (ACTIVATE_DRAFT, (3, 7, date(2026, 12, 8)))]


def test_activation_restarts_the_program_on_the_given_date():
    """BUG-13: start_date was the generation day, so a draft activated three
    weeks later opened on week 3. Activation now sets it; a planned end_date
    (the importers write one) moves with it, a NULL one stays NULL."""
    assert "start_date = $3::date" in ACTIVATE_DRAFT
    assert "WHEN end_date IS NULL THEN NULL" in ACTIVATE_DRAFT
    assert "$3::date + (duration_weeks * 7 - 1)" in ACTIVATE_DRAFT
    assert "$3" not in SUPERSEDE_OTHER_ACTIVE


def test_cli_delete_and_activate_run_the_same_text_converted():
    import import_program_md
    from eval import model_baseline

    conn = MagicMock()
    with patch("eval.model_baseline.get_connection", return_value=conn), \
         patch("eval.model_baseline.execute", return_value=1) as ex:
        model_baseline.delete_programs("db", [7, 8])
    assert [c.args[1] for c in ex.call_args_list] == [psycopg(s) for s in DELETE_STATEMENTS]
    assert ex.call_args.args[2] == {"p1": [7, 8], "p2": None}

    order = MagicMock()
    with patch("import_program_md.fetch_all", side_effect=lambda *a: order.read() and []), \
         patch("import_program_md.execute") as ex:
        order.attach_mock(ex, "execute")
        import_program_md.activate(MagicMock(), 7, 3, date(2026, 1, 5))
    assert [c.args[1] for c in ex.call_args_list] == [
        psycopg(LOCK_ATHLETE), psycopg(SUPERSEDE_OTHER_ACTIVE), psycopg(ACTIVATE_DRAFT)]
    assert [c[0] for c in order.mock_calls][:2] == ["execute", "read"]          # locked before reading who is active
    assert ex.call_args.args[2] == {"p1": 3, "p2": 7, "p3": date(2026, 1, 5)}
