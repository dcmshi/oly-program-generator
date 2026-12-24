# tests/test_web_sql.py
"""
TEST-1: the web layer's SQL, checked by Postgres itself (INTEGRATION_DB=1).

Every other test of web/queries mocks the connection, so a misspelt column or a
wrong placeholder type passes them all. Here each query function runs on a
connection that executes reads inside a READ ONLY transaction and only
*prepares* writes — Postgres resolves every table, column and parameter type and
changes nothing — so it is safe on any database at the migrations' head.
"""

import asyncio
import importlib
import inspect
import re
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from web.set_log import LoggedSet

pytestmark = pytest.mark.live_db

NOBODY = 2_000_000_000                # an id no row has
PROFILE = {"name": "T", "level": "advanced", "username": "nobody-here", "lift_emphasis": "balanced",
           "strength_limiters": ["squat_limited"], "technical_faults": [], "injuries": [], "sessions_per_week": "4",
           "biological_sex": "female", "date_of_birth": "1990-02-03", "bodyweight_kg": "64.5", "weight_class": "64",
           "timezone": "UTC", "available_equipment": ["barbell"], "exercise_preferences": {},
           "goal": "competition", "competition_date": "2026-06-01", "target_snatch_kg": "100"}
LOG = {"log_date": "2026-03-01", "overall_rpe": "8", "notes": "n", "exercise_name": "Snatch", "sets_completed": "3",
       "reps_per_set": "2,2,2", "weight_kg": "80", "rpe": "8", "make_rate": "1.0"}
MEET = {"meet_date": date(2026, 3, 1), "name": "Open", "bodyweight_kg": 80.0, "weight_class": "81", "notes": None,
        "target_snatch_kg": None, "target_cj_kg": 100.0, "target_total_kg": None,
        **{f"{lift}_{n}_{part}": value for lift in ("snatch", "cj") for n in (1, 2, 3)
           for part, value in (("kg", 70.0 + n), ("made", n < 3))}}

# What each parameter name is given. A function with a required parameter not
# listed here fails its test, so a new query can't be left out unnoticed.
ARGUMENTS = {
    "athlete_id": NOBODY, "program_id": NOBODY, "coach_id": NOBODY, "account_id": NOBODY, "session_id": NOBODY,
    "log_id": NOBODY, "tle_id": NOBODY, "session_exercise_id": NOBODY, "macrocycle_id": NOBODY, "a": 1, "b": 2,
    "week_number": 1, "week": 1, "day": 1, "after_log_id": 0, "within_minutes": 5, "limit": 5,
    "exercise_name": "Snatch", "username": "nobody-here", "new_username": "nobody-here", "current": "Snatch",
    "family": "snatch", "phase": "accumulation", "name": "T", "level": "advanced", "preferred": "a",
    "weight_kg": 100.0, "date_achieved": date(2026, 3, 1), "start_date": date(2026, 3, 1),
    "today": date(2026, 3, 1), "log_date": date(2026, 3, 1), "make_rate": 1.0,
    "password_hash": "x", "new_hash": "x", "notes": "n", "note": "n", "form": LOG, "data": PROFILE,
    "sessions_per_week": 4, "version": 0, "bodyweight_kg": 80.0, "biological_sex": None, "program_ids": [NOBODY],
    "shown_a_left": True, "attempt_id": NOBODY, "goal_type": "general_strength",
    "since": datetime(2026, 3, 1, tzinfo=UTC), "tz_name": "America/Toronto", "budget_usd": 5.0,
    "athlete_ids": [NOBODY], "constraints": {"intensity_cap": 85}, "preset_id": NOBODY,
    "exercise_id": NOBODY, "set_on": date(2026, 3, 1), "source": "manual", "lifts": ["Snatch"], "result_id": NOBODY,
}


class PreparedOnly:
    """asyncpg-shaped: reads run, anything else is prepared (parsed, resolved and
    type-checked by Postgres) and its arguments counted."""

    def __init__(self, conn):
        self.conn, self.statements = conn, []

    async def _ask(self, method, sql, args):
        self.statements.append(sql)
        # FOR UPDATE takes a row lock, which READ ONLY refuses
        writes = not re.match(r"\s*(SELECT|WITH)\b", sql, re.I) or re.search(r"\bFOR\s+(NO KEY\s+)?UPDATE\b", sql)
        if not writes:
            return await getattr(self.conn, method)(sql, *args)
        parameters = (await self.conn.prepare(sql)).get_parameters()
        assert len(parameters) == len(args), f"{len(args)} arguments for {len(parameters)} placeholders: {sql}"
        return None

    async def fetch(self, sql, *args):
        return await self._ask("fetch", sql, args) or []

    async def fetchrow(self, sql, *args):
        return await self._ask("fetchrow", sql, args)

    async def fetchval(self, sql, *args):
        return await self._ask("fetchval", sql, args)

    async def execute(self, sql, *args):
        await self._ask("execute", sql, args)
        return "OK"


MODULES = ("account", "adapt", "admin", "coach", "competition", "dashboard", "eval_runs", "export", "history", "labels",
           "log_session", "max_history", "profile", "program", "session_edit", "setup", "share", "trace", "usage")
# They open their own psycopg2 connection and write (feedback / macrocycle).
SYNC = {"program.complete_program", "program.advance_macrocycle"}
# Arguments the table above can't express.
SPECIAL = {
    "account.existing_tables": {"tables": ["athletes", "not_a_table"]},
    "labels.save_label": {"criteria": {"overall": "a"}},
    "log_session.insert_sets": {"sets": [LoggedSet(80.0, 2, 1, "forward"), LoggedSet(80.0, 2)]},
    "session_edit.apply_swap": {
        "row": {"id": NOBODY, "exercise_name": "Snatch", "intensity_reference": "snatch", "intensity_pct": 80,
                "absolute_weight_kg": 80}, "new_name": "Power Snatch", "maxes": {"snatch": 100.0}},
    # in test_postgres_accepts_a_redose
    "adapt.apply_changes": None, "adapt.record": None, "adapt.preview": None,
    "setup.create_maxes": {"name_weight_pairs": [("Snatch", 100.0)]},
    "eval_runs.dashboard": {"baseline": None},
    "competition.save_result": {"data": MEET}, "competition.apply_to_maxes": {"data": MEET},
}


def _query_functions():
    for name in MODULES:
        module = importlib.import_module(f"web.queries.{name}")
        for fn_name, fn in vars(module).items():
            if (inspect.iscoroutinefunction(fn) and fn.__module__ == module.__name__
                    and not fn_name.startswith("_") and f"{name}.{fn_name}" not in SYNC):
                yield f"{name}.{fn_name}", fn


FUNCTIONS = dict(_query_functions())


def _arguments(key, fn) -> dict:
    given = {**ARGUMENTS, **(SPECIAL.get(key) or {})}
    out = {}
    for p in list(inspect.signature(fn).parameters.values())[1:]:         # the first is the connection
        if p.name in given:
            out[p.name] = given[p.name]
        elif p.default is p.empty:
            pytest.fail(f"{key}: no test value for the parameter {p.name!r} — add it to ARGUMENTS")
    return out


def _head() -> str:
    from alembic.script import ScriptDirectory
    [head] = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "migrations")).get_heads()
    return head


@pytest.fixture(scope="module")
def ask_postgres():
    """run(call): `call(conn)` in its own READ ONLY transaction, on one connection
    set up as the app's pool sets them up. Returns the statements it sent."""
    import asyncpg
    from web.async_db import _init_connection

    from shared.config import Settings

    with asyncio.Runner() as runner:
        async def connect():
            conn = await asyncpg.connect(Settings().database_url, statement_cache_size=0, command_timeout=20)
            await _init_connection(conn)
            return conn
        conn = runner.run(connect())

        async def ask(call, missing_row_ok=False):
            async with conn.transaction(readonly=True):
                recorder = PreparedOnly(conn)
                try:
                    await call(recorder)
                except (ValueError, TypeError, RuntimeError):
                    # nobody's rows are missing: the function's own complaint, after its SQL ran
                    if not missing_row_ok:
                        raise
                return recorder.statements
        try:
            stored = runner.run(conn.fetchval("SELECT version_num FROM alembic_version"))
            assert stored == _head(), f"the database is at migration {stored}, the code at {_head()} — run `make migrate`"
            yield lambda call, **kw: runner.run(ask(call, **kw))
        finally:
            runner.run(conn.close())


KNOWN_BROKEN: dict[str, str] = {}       # function → why Postgres rejects its SQL today (strict xfail)


@pytest.mark.parametrize("key", [
    pytest.param(k, marks=[pytest.mark.xfail(strict=True, reason=KNOWN_BROKEN[k])] if k in KNOWN_BROKEN else [])
    for k in sorted(FUNCTIONS) if SPECIAL.get(k, {}) is not None])
def test_postgres_accepts_the_query(ask_postgres, key):
    from web.queries import program
    fn = FUNCTIONS[key]
    with patch.dict(program._exercise_id_cache, clear=True):
        given = _arguments(key, fn)
        assert ask_postgres(lambda conn: fn(conn, **given), missing_row_ok=True), "no SQL ran"


def test_postgres_accepts_a_redose(ask_postgres):
    from redose import Adaptation, RowChange
    from web.queries import adapt
    change = RowChange(NOBODY, 1, 1, "Snatch", 80.0, 77.0, 5, 4, 80.0, 77.0)
    cut = Adaptation(-3.0, -0.1, ["RPE high"], 4, 2.0, 0.6)
    program = {"id": NOBODY, "athlete_id": NOBODY, "status": "active", "phase": "accumulation"}

    async def call(conn):
        await adapt.preview(conn, program)
        assert await adapt.apply_changes(conn, NOBODY, [change, change]) == 0
        await adapt.record(conn, NOBODY, [change], adaptation=cut, through_log_id=3)
        await adapt.record(conn, NOBODY, [change])
    assert len(ask_postgres(call)) >= 4


def test_postgres_accepts_an_entry_logged_set_by_set(ask_postgres):
    """update_exercise_log stops at an entry it can't find, so nobody's id alone
    never reaches its UPDATE and the sets (FEAT-9)."""
    from web.queries import log_session
    stored = {"exercise_name": "Snatch", "prescribed_weight_kg": 80, "session_exercise_id": None, "weight_kg": 80,
              "make_rate": None, "reps_per_set": [2], "video_url": None, "sets": None}
    form = {**LOG, "by_set": "1", "set_1_weight": "82.5", "set_1_reps": "2", "set_1_result": "missed",
            "set_1_miss": "forward", "video_url": "https://example.com/v"}

    async def call(conn):
        with patch("web.async_db.async_fetch_one", return_value=stored):
            await log_session.update_exercise_log(conn, NOBODY, form, NOBODY)
        await log_session.create_exercise_log(conn, NOBODY, form)
    sent = ask_postgres(call)
    assert sum("INSERT INTO training_log_sets" in sql for sql in sent) == 2 and len(sent) == 5


def test_postgres_accepts_deletion_and_activation(ask_postgres):
    """The shared statements are written for asyncpg and reused through psycopg2."""
    from shared.program_sql import ACTIVATE_DRAFT, DELETE_STATEMENTS, LOCK_ATHLETE, SUPERSEDE_OTHER_ACTIVE

    async def call(conn):
        for sql in (*DELETE_STATEMENTS, ACTIVATE_DRAFT, LOCK_ATHLETE, SUPERSEDE_OTHER_ACTIVE):
            await conn.conn.prepare(sql)
            conn.statements.append(sql)
    assert len(ask_postgres(call)) == len(DELETE_STATEMENTS) + 3
