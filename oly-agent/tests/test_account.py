# tests/test_account.py
"""
FEAT-17: "Download my data" and "Delete my account".

The static half reads the foreign keys out of the migrations, so a new table
that hangs off `athletes` fails here until it is in queries/account.py's lists.
The live half (INTEGRATION_DB=1) builds a throwaway database from the
migrations, fills every one of those tables, and deletes an account in it. It
never opens the real database.
"""

import asyncio
import json
import os
import re
import subprocess
import sys
from contextlib import ExitStack
from datetime import date, datetime
from decimal import Decimal
from itertools import zip_longest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from tests.factories import FakeConn, web_client
from web.app import app
from web.deps import get_db, limiter
from web.queries import account as q
from web.queries import eval_runs, labels

from shared.program_sql import DELETE_KEEPING_GRADES

_AGENT = Path(__file__).resolve().parents[1]
_MIGRATIONS = _AGENT / "migrations" / "versions"


# ── Every owned table is accounted for ───────────────────────────────────────

def _foreign_keys() -> set[tuple[str, str]]:
    """{(table, the table it references)} over every migration's upgrade."""
    found = set()
    for path in _MIGRATIONS.glob("*.py"):
        text = path.read_text(encoding="utf-8").split("\ndef downgrade")[0]
        # each statement runs to the next CREATE / ALTER TABLE
        starts = [*re.finditer(r"(?:CREATE TABLE(?: IF NOT EXISTS)?|ALTER TABLE(?: IF EXISTS)?(?: ONLY)?)\s+(\w+)", text)]
        for m, following in zip_longest(starts, starts[1:]):
            body = text[m.end():following.start() if following else len(text)]
            found |= {(m.group(1), ref) for ref in re.findall(r"REFERENCES\s+(\w+)", body)}
    return found


def _owned(keys: set[tuple[str, str]]) -> set[str]:
    """`athletes` and every table with a chain of foreign keys to it."""
    owned = {"athletes"}
    while more := {child for child, parent in keys if parent in owned} - owned:
        owned |= more
    return owned


_LISTED = {table for table, _ in q.DELETE_ORDER} | q.DELETED_WITH_PROGRAMS | set(q.KEPT_ANONYMOUS)


def test_every_table_that_hangs_off_an_athlete_is_in_the_delete():
    owned = _owned(_foreign_keys())
    assert {"training_log_exercises", "generation_log", "coach_labels"} <= owned     # the scan sees the chains
    assert owned == _LISTED, (f"add to queries/account.py's DELETE_ORDER (or KEPT_ANONYMOUS): {sorted(owned - _LISTED)}; "
                              f"no longer owned: {sorted(_LISTED - owned)}")


def test_every_owned_table_is_exported_or_left_out_for_a_reason():
    exported = {table for table, _ in q.EXPORT_QUERIES.values()} | {"athletes"}
    assert not exported & set(q.NOT_EXPORTED)
    assert exported | set(q.NOT_EXPORTED) == _owned(_foreign_keys())


def test_a_table_is_deleted_before_the_ones_it_references():
    order = [table for table, _ in q.DELETE_ORDER]
    for child, parent in _foreign_keys():
        if child in order and parent in order and child != parent:
            assert order.index(child) < order.index(parent), (child, parent)


def test_the_programs_go_first_through_the_shared_statements():
    conn = FakeConn((r"SELECT id FROM generated_programs", [{"id": 7}, {"id": 9}]),
                    (r"to_regclass", lambda tables: [{"t": t} for t in tables if t != "training_log_sets"]))
    asyncio.run(q.delete_athletes(conn, [3, 4]))
    notes, *sent = [c for c in conn.calls if not c[0].lstrip().startswith("SELECT")]
    assert notes == (q.CLEAR_GRADE_NOTES, ([3, 4], [7, 9]))         # while the grades still point at the programs
    assert sent[:3] == [(sql, ([7, 9], None)) for sql in DELETE_KEEPING_GRADES]
    # a table whose migration isn't applied is skipped, not an error
    assert sent[3:] == [(sql, ([3, 4],)) for table, sql in q.DELETE_ORDER if table != "training_log_sets"]


# ── The routes ───────────────────────────────────────────────────────────────

LOGIN = {"id": 1, "name": "Me", "username": "me", "password_hash": "hash", "is_admin": False}
NOBODY_ELSE = {"programs": 2, "logs": 1, "maxes": 3, "athletes": [], "unlinked": [], "coaches": []}
COACH = {**NOBODY_ELSE, "coaches": [{"name": "Olga"}], "unlinked": [{"id": 8, "name": "Grant"}],
         "athletes": [{"id": 5, "name": "Ann <b>", "programs": 1, "logs": 0}, {"id": 4, "name": "Bo", "programs": 0, "logs": 0}]}


@pytest.fixture(autouse=True)
def _own_db_override():
    before, was = app.dependency_overrides.pop(get_db, None), limiter.enabled
    limiter.enabled = False
    yield
    limiter.enabled = was
    app.dependency_overrides.pop(get_db, None)
    if before is not None:
        app.dependency_overrides[get_db] = before


def _request(method="get", path="/account/delete", *, summary=NOBODY_ELSE, last_admin=False, running=(), good=True,
             session=None, **form):
    client = web_client({"athlete_id": 1, "athlete_name": "Me", **(session or {})}, follow=False)
    with ExitStack() as stack:
        for name, value in (("get_login", LOGIN), ("deletion_summary", summary), ("is_last_admin", last_admin),
                            ("lock_account", None)):
            stack.enter_context(patch(f"web.queries.account.{name}", new=AsyncMock(return_value=value)))
        stack.enter_context(patch("web.jobs.generation_running", new=AsyncMock(side_effect=lambda i: i in running)))
        stack.enter_context(patch("web.routers.account.verify_password", return_value=good))
        delete = stack.enter_context(patch("web.queries.account.delete_athletes", new=AsyncMock()))
        r = client.request(method, path, **({"data": form} if method == "post" else {}))
    return r, delete


def _delete(**kw):
    return _request("post", **{"password": "pw", "confirm_username": "me", **kw})


def test_the_page_names_who_is_deleted_and_who_stays():
    r, _ = _request(summary=COACH)
    text = " ".join(r.text.split())
    assert r.status_code == 200
    gone, stay = text.split("These athletes stay")
    assert "Ann &lt;b&gt;" in gone and "Bo" in gone and "Grant" not in gone
    assert "Grant" in stay and "Olga" in stay
    assert 'name="going" value="4,5"' in text and "and 2 athletes" in text


def test_the_page_says_what_is_kept_without_a_name():
    text = " ".join(_request()[0].text.split())
    assert ("Program grades, without their written notes, and records of what generating programs cost "
            "are kept without your name.") in text


def test_deleting_removes_the_account_and_ends_the_session():
    r, delete = _delete()
    assert r.status_code == 303 and r.headers["location"] == "/login?error=account_deleted"
    assert delete.await_args.args[1] == [1]
    assert "session=null" in r.headers["set-cookie"] or 'session=""' in r.headers["set-cookie"]


def test_a_coachs_own_athletes_go_with_the_account():
    r, delete = _delete(summary=COACH, going="4,5")
    assert r.status_code == 303 and delete.await_args.args[1] == [1, 5, 4]


@pytest.mark.parametrize(("change", "status", "says"), [
    ({"good": False}, 422, "Password is incorrect"),
    ({"confirm_username": "Me"}, 422, "username you typed"),
    ({"confirm_username": ""}, 422, "username you typed"),
    ({"last_admin": True}, 409, "only administrator"),
    ({"running": {1}}, 409, "being generated for you"),
    ({"running": {4}, "summary": COACH, "going": "4,5"}, 409, "being generated for Bo"),
    # an athlete added in another tab was never on the page that was confirmed
    ({"summary": COACH, "going": "4"}, 409, "changed since you opened"),
], ids=["password", "username", "blank", "last-admin", "own-run", "athletes-run", "stale-page"])
def test_refusals_delete_nothing(change, status, says):
    r, delete = _delete(**change)
    assert r.status_code == status and says in r.text
    assert not delete.await_count


@pytest.mark.parametrize(("method", "path"), [("get", "/account/delete"), ("post", "/account/delete"),
                                              ("get", "/export/account.json")])
def test_refused_while_coaching_an_athlete(method, path):
    r, delete = _request(method, path, session={"acting_athlete_id": 5, "acting_athlete_name": "Ann"})
    assert r.status_code == 303 and r.headers["location"] == "/profile?error=own_account_data"
    assert not delete.await_count


def test_the_only_admin_who_can_sign_in_is_the_last_one():
    def last(*ids):
        return asyncio.run(q.is_last_admin(FakeConn((r"is_admin", [{"id": i} for i in ids])), 1))
    assert last(1) and not last(1, 2) and not last(2) and not last()


def test_the_login_page_says_the_account_is_gone():
    from web.routers.auth import _LOGIN_ERROR_MESSAGES
    assert "deleted" in _LOGIN_ERROR_MESSAGES["account_deleted"]


# ── The export ───────────────────────────────────────────────────────────────

def _export_conn(**tables):
    athlete = {"id": 1, "name": "Žofie", "password_hash": "$2b$secret", "session_version": 3,
               "bodyweight_kg": Decimal("64.5"), "date_of_birth": date(1990, 2, 3)}
    return FakeConn((r"to_regclass", lambda names: [{"t": t} for t in names if t not in ("training_log_sets", "competition_results")]),
                    (r"FROM athletes WHERE", [athlete]), *((rf"SELECT .*?FROM {t} ", rows) for t, rows in tables.items()))


def test_the_download_nests_each_program_and_log_and_holds_no_secret():
    conn = _export_conn(
        generated_programs=[{"id": 7, "name": "P", "created_at": datetime(2026, 3, 1, 8), "knowledge_sources_used": [1],
                             "athlete_snapshot": {"name": "Z", "password_hash": "$2b$secret"}}],
        program_sessions=[{"id": 70, "program_id": 7, "week_number": 1, "day_number": 2}],
        session_exercises=[{"id": 700, "session_id": 70, "exercise_name": "Snatch", "source_chunk_ids": [5]}],
        training_logs=[{"id": 9, "session_id": 70, "log_date": date(2026, 3, 3)}],
        training_log_exercises=[{"id": 90, "log_id": 9, "weight_kg": Decimal("80.0")}])
    cited = {7: {"1-2": {"C1": {"title": "Book", "author": "A", "type": "book"}}}}
    client = web_client({"athlete_id": 1, "athlete_name": "Z"}, conn=conn, follow=False)
    # FakeConn is asked for the session's own version too
    with patch("web.auth.load_account", new=AsyncMock(return_value={"session_version": 0, "is_admin": False})), \
         patch("web.queries.share.sources_by_program", new=AsyncMock(return_value=cited)):
        r = client.get("/export/account.json")
    assert r.status_code == 200 and "secret" not in r.text and "session_version" not in r.text
    assert r.headers["content-disposition"].endswith("filename*=UTF-8''oly-agent-data%20%C5%BDofie.json")
    data = r.json()
    assert data["athlete"]["bodyweight_kg"] == 64.5 and data["athlete"]["date_of_birth"] == "1990-02-03"
    [session] = data["programs"][0]["sessions"]
    assert session["exercises"] == [{"id": 700, "exercise_name": "Snatch"}]          # corpus row ids dropped
    assert session["cited_sources"]["C1"]["title"] == "Book"
    assert data["training_logs"][0]["exercises"] == [{"id": 90, "weight_kg": 80.0, "sets": []}]
    assert data["meet_results"] == []                                               # its table isn't there yet
    assert not conn.sent(r"FROM competition_results")


def test_a_download_over_the_limit_is_refused():
    client = web_client({"athlete_id": 1}, follow=False)
    with patch("web.routers.export.account_export", new=AsyncMock(return_value={"athlete": {"name": "Z"}, "programs": []})), \
         patch("web.routers.export.ACCOUNT_EXPORT_MAX_BYTES", 10):
        assert client.get("/export/account.json").status_code == 413


# ── Against a throwaway database ─────────────────────────────────────────────

_SCRATCH = "oly_scratch_account"


async def _admin(url: str, sql: str) -> None:
    import asyncpg
    conn = await asyncpg.connect(url)
    try:
        await conn.execute(sql)
    finally:
        await conn.close()


@pytest.fixture(scope="module")
def scratch():
    """URL of an empty database at the migrations' head, dropped afterwards."""
    from urllib.parse import urlsplit, urlunsplit

    from migrations.db_url import resolve_migration_url
    server = resolve_migration_url()                 # Postgres itself: PgBouncer doesn't know the scratch name
    parts = urlsplit(server)
    url = urlunsplit(parts._replace(path=f"/{_SCRATCH}"))
    assert url != server
    asyncio.run(_admin(server, f"DROP DATABASE IF EXISTS {_SCRATCH} WITH (FORCE)"))
    asyncio.run(_admin(server, f"CREATE DATABASE {_SCRATCH}"))
    try:
        done = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=_AGENT, capture_output=True,
                              text=True, env={**os.environ, "ALEMBIC_DATABASE_URL": url})
        assert done.returncode == 0, done.stderr[-3000:]
        yield url
    finally:
        asyncio.run(_admin(server, f"DROP DATABASE IF EXISTS {_SCRATCH} WITH (FORCE)"))


async def _person(conn, name: str, *, login: bool = True, admin: bool = False) -> int:
    return await conn.fetchval(
        "INSERT INTO athletes (name, level, username, password_hash, is_admin, session_version) "
        "VALUES ($1, 'intermediate', $2, $3, $4, 1) RETURNING id",
        name, name.lower() if login else None, "$2b$secret" if login else None, admin)


async def _fill(conn, athlete: int, tag: str) -> list[int]:
    """One row or more in every table an athlete owns; returns two program ids."""
    exercise = await conn.fetchval("SELECT min(id) FROM exercises")
    goal = await conn.fetchval("INSERT INTO athlete_goals (athlete_id, goal) VALUES ($1, 'general_strength') RETURNING id", athlete)
    macro = await conn.fetchval("INSERT INTO macrocycles (athlete_id, blocks) VALUES ($1, '[]') RETURNING id", athlete)
    programs = []
    for n in (1, 2):
        p = await conn.fetchval(
            "INSERT INTO generated_programs (athlete_id, name, status, phase, duration_weeks, sessions_per_week, start_date, "
            "goal_id, macrocycle_id, athlete_snapshot, maxes_snapshot, generation_params) "
            "VALUES ($1, $2, 'draft', 'accumulation', 4, 3, '2026-03-02', $3, $4, $5, '{}', '{\"model\": \"m\"}') RETURNING id",
            athlete, f"{tag} {n}", goal, macro, {"password_hash": "$2b$secret"})
        s = await conn.fetchval("INSERT INTO program_sessions (program_id, week_number, day_number, session_label) "
                                "VALUES ($1, 1, 1, 'Snatch') RETURNING id", p)
        x = await conn.fetchval("INSERT INTO session_exercises (session_id, exercise_order, exercise_id, exercise_name, sets, reps) "
                                "VALUES ($1, 1, $2, 'Snatch', 3, 2) RETURNING id", s, exercise)
        await conn.execute("INSERT INTO generation_log (program_id, session_id, week_number, day_number, attempt_number, model, "
                           "prompt_text, status) VALUES ($1, $2, 1, 1, 1, 'm', 'corpus text', 'success')", p, s)
        log = await conn.fetchval("INSERT INTO training_logs (athlete_id, session_id, log_date) VALUES ($1, $2, '2026-03-02') "
                                  "RETURNING id", athlete, s)
        entry = await conn.fetchval("INSERT INTO training_log_exercises (log_id, session_exercise_id, exercise_id, exercise_name, "
                                    "sets_completed, reps_per_set, weight_kg) "
                                    "VALUES ($1, $2, $3, 'Snatch', 1, '{2}', 80) RETURNING id", log, x, exercise)
        await conn.execute("INSERT INTO training_log_sets (log_exercise_id, set_number, weight_kg, reps) VALUES ($1, 1, 80, 2)", entry)
        await conn.execute("INSERT INTO llm_spend (account_id, athlete_id, program_id, role, model, usd) "
                           "VALUES ($1, $1, $2, 'generate', $3, 0.5)", athlete, p, tag)
        programs.append(p)
    await conn.execute("INSERT INTO athlete_maxes (athlete_id, exercise_id, weight_kg, date_achieved, max_type) "
                       "VALUES ($1, $2, 100, '2026-03-01', 'current')", athlete, exercise)
    await conn.execute("INSERT INTO athlete_max_history (athlete_id, exercise_id, weight_kg, set_on, source) "
                       "VALUES ($1, $2, 100, '2026-03-01', 'manual')", athlete, exercise)
    await conn.execute("INSERT INTO competition_results (athlete_id, meet_date, name) VALUES ($1, '2026-02-01', 'Meet')", athlete)
    await conn.execute("INSERT INTO coach_presets (account_id, name, constraints) VALUES ($1, $2, '{}')", athlete, tag)
    await _grade(conn, athlete, programs)
    return programs


async def _grade(conn, coach: int, pair: list[int]) -> None:
    await labels.save_label(conn, coach, *sorted(pair), "a", {"dosing": "b"}, f"note by {coach}", True)


async def _link(conn, coach: int, athlete: int, origin: str) -> None:
    await conn.execute("INSERT INTO coach_athletes (coach_id, athlete_id, origin) VALUES ($1, $2, $3)", coach, athlete, origin)


async def _contents(conn, tables) -> dict[str, list[str]]:
    return {t: sorted(r[0] for r in await conn.fetch(f"SELECT to_jsonb(t)::text FROM {t} AS t")) for t in sorted(tables)}


async def _live_owned(conn) -> set[str]:
    rows = await conn.fetch("SELECT conrelid::regclass::text AS child, confrelid::regclass::text AS parent "
                            "FROM pg_constraint WHERE contype = 'f'")
    return _owned({(r["child"], r["parent"]) for r in rows})


@pytest.mark.live_db
def test_deleting_an_account_leaves_no_row_of_it_and_touches_nobody_elses(scratch):
    """The survivors' rows are read before the doomed ones exist and after they
    are deleted: any row left behind or changed makes the two differ."""
    import asyncpg
    from web.async_db import _init_connection

    async def run():
        conn = await asyncpg.connect(scratch, statement_cache_size=0)
        await _init_connection(conn)
        try:
            owned = await _live_owned(conn)
            assert owned == _LISTED, "the live schema and queries/account.py disagree"
            granted, my_coach, shared = [await _person(conn, n) for n in ("Granted", "Olga", "Shared")]
            shared_kid = await _person(conn, "SharedKid", login=False)
            kept = [await _fill(conn, a, f"survivor{i}") for i, a in enumerate((granted, my_coach, shared, shared_kid))]
            await _link(conn, shared, shared_kid, "created")
            before = await _contents(conn, owned)

            me = await _person(conn, "Me", admin=True)
            mine = await _person(conn, "Mine", login=False)
            my_programs = await _fill(conn, me, "doomed-me")
            await _fill(conn, mine, "doomed-mine")
            for coach, athlete, origin in ((me, mine, "created"), (me, granted, "granted"), (me, shared_kid, "created"),
                                           (my_coach, me, "granted")):
                await _link(conn, coach, athlete, origin)
            await _grade(conn, my_coach, my_programs)           # another coach's grade of my programs
            await _grade(conn, me, kept[0])                     # my grade of programs that stay
            filled = await _contents(conn, owned)
            assert not [t for t in owned if len(filled[t]) <= len(before[t])], "a table the test doesn't fill"

            exported = json.dumps(await q.account_export(conn, me), default=q.json_value)
            assert "doomed-me 1" in exported and "2026-02-01" in exported
            assert exported.count(f"note by {me}\"") == 2       # my own grades are mine to take
            for other in (f"note by {my_coach}\"", "secret", "corpus text", "survivor", "doomed-mine", "Granted", "Olga"):
                assert other not in exported, other

            assert await q.is_last_admin(conn, me)
            summary = await q.deletion_summary(conn, me)
            assert (summary["programs"], summary["logs"], summary["maxes"]) == (2, 2, 1)
            assert [a["id"] for a in summary["athletes"]] == [mine]
            assert [a["name"] for a in summary["unlinked"]] == ["Granted", "SharedKid"]
            assert [c["name"] for c in summary["coaches"]] == ["Olga"]
            async with conn.transaction():
                await q.lock_account(conn, me)
                await q.delete_athletes(conn, [me, mine])

            after = await _contents(conn, owned)
            spend = [json.loads(r) for r in set(after.pop("llm_spend")) - set(before.pop("llm_spend"))]
            assert len(spend) == 4                              # what was paid stays, with nobody's name on it
            assert all(r["account_id"] is r["athlete_id"] is r["program_id"] is None for r in spend)
            grades = [json.loads(r) for r in set(after.pop("coach_labels")) - set(before["coach_labels"])]
            assert not set(before.pop("coach_labels")) - set(filled["coach_labels"])
            by_programs = {(g["program_a_id"], g["program_b_id"]): g for g in grades}
            assert len(grades) == 4 and set(by_programs) == {(None, None), tuple(kept[0])}
            side = {"phase": "accumulation", "duration_weeks": 4, "model": "m"}
            for g in grades:                                    # my coach's too: their note may name me
                assert g["note"] is None and g["preferred"] == "a" and g["criteria"] == {"dosing": "b"}
                assert g["compared"] == {"a": side, "b": side}
            graders = [g["coach_account_id"] for g in grades]
            assert graders.count(None) == 3 and graders.count(my_coach) == 1
            assert after == before

            # the pages: a grade without programs is in no list, one without a grader still counts
            assert await labels.recent_labels(conn, my_coach, me) == []
            wins = {r["id"]: (r["pairs"], r["wins"]) for r in await eval_runs.coach_label_results(conn)}
            assert wins[kept[0][0]] == (2, 2) and not set(my_programs) & set(wins)
            assert await eval_runs.grades_without_programs(conn) == 3
        finally:
            await conn.close()
    asyncio.run(run())


@pytest.mark.live_db
def test_deleting_one_program_or_dropping_an_athlete_still_deletes_the_grades(scratch):
    """Only an account's deletion keeps them: these behave as when the foreign keys cascaded."""
    import asyncpg
    from web.async_db import _init_connection
    from web.queries import coach as coach_q
    from web.queries.program import delete_program

    async def run():
        conn = await asyncpg.connect(scratch, statement_cache_size=0)
        await _init_connection(conn)
        try:
            before = await _contents(conn, ["coach_labels"])
            coach, kid = await _person(conn, "Trainer"), await _person(conn, "Kid", login=False)
            await _link(conn, coach, kid, "created")
            own, theirs = await _fill(conn, coach, "own"), await _fill(conn, kid, "kid")
            await _grade(conn, coach, theirs)
            await delete_program(conn, own[0], kid)             # not the kid's program: nothing happens
            assert await conn.fetchval("SELECT count(*) FROM coach_labels WHERE program_a_id = $1", own[0]) == 1
            await delete_program(conn, own[0], coach)
            assert await conn.fetchval("SELECT count(*) FROM coach_labels WHERE program_b_id = $1", own[1]) == 0
            assert await coach_q.remove_athlete(conn, coach, kid) == "deleted"
            assert await _contents(conn, ["coach_labels"]) == before
        finally:
            await conn.close()
    asyncio.run(run())
