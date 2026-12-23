# tests/test_usage.py
"""
FEAT-40: what a worker job paid is stored however it ends, the monthly budget is
checked at every paid submit against the login that pressed the button, and the
usage pages. No DB or Redis; the SQL itself is checked by test_web_sql.py.
"""

import ast
import asyncio
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from tests.factories import FakeConn, FakeRedis, fixed_clock, web_client
from web import jobs, spend_store, worker
from web.app import _fmt_usd, app
from web.queries import usage as q
from web.routers.usage import _parse_budget

from shared import spend
from shared.llm import LLMRunStop

_WEB = Path(__file__).resolve().parents[1] / "web"


def _pay(usd=0.25, role="generation", kind="llm", **kw):
    spend.add(kind=kind, role=role, model="m", usd=usd, input_tokens=10, output_tokens=5, **kw)


# ── Recording a job ──────────────────────────────────────────────────────────

@pytest.fixture
def saved():
    with patch("web.spend_store.save") as save:
        yield save


def _generate(run, **kw):
    with patch("orchestrator.run", side_effect=run):
        return asyncio.run(worker.run_generation({"job_id": "j1"}, 1, **kw))


def test_a_finished_run_is_stored_for_the_account_that_started_it(saved):
    def run(*a, **k):
        _pay()
        _pay(role="embed", kind="embedding", usd=0.001)
        return 42
    assert _generate(run, account_id=7)["program_id"] == 42
    (rows, job), _ = saved.call_args
    assert {(r["kind"], r["role"], r["usd"]) for r in rows} == {("llm", "generation", 0.25), ("embedding", "embed", 0.001)}
    assert (job.account_id, job.athlete_id, job.program_id, job.job_id) == (7, 1, 42, "j1")


@pytest.mark.parametrize("error", [ValueError("boom"), LLMRunStop("no credit")], ids=["error", "run-stop"])
def test_a_run_that_raises_is_stored_too(saved, error):
    def run(*a, **k):
        _pay()
        raise error
    with pytest.raises(type(error)):
        _generate(run, account_id=7, resume_program_id=9)
    (rows, job), _ = saved.call_args
    assert rows[0]["usd"] == 0.25 and job.program_id == 9
    assert not spend.recording()                                    # the ledger is closed


def test_a_failed_resume_keeps_its_program(saved):
    def run(*a, **k):
        _pay()
    _generate(run, resume_program_id=9)
    assert saved.call_args.args[1].program_id == 9


def test_a_run_that_paid_nothing_touches_no_database(saved):
    _generate(lambda *a, **k: None, dry_run=True)
    saved.assert_not_called()


def test_a_failed_insert_never_fails_the_job(saved, caplog):
    saved.side_effect = ConnectionError("db down")

    def run(*a, **k):
        _pay()
        return 42
    assert _generate(run)["program_id"] == 42
    assert "Could not store the spend of job j1" in caplog.text


def test_a_session_regenerate_is_stored(saved):
    def regenerate(*a, **k):
        _pay()
        return {"ok": False, "status": "failed"}
    with patch("session_regen.regenerate_session", side_effect=regenerate):
        asyncio.run(worker.run_session_regeneration({"job_id": "j3"}, 1, 5, 2, 3, account_id=7))
    job = saved.call_args.args[1]
    assert (job.account_id, job.athlete_id, job.program_id, job.job_id) == (7, 1, 5, "j3")


def _save(job, rows, draft=None):
    """The job started at 100 s; connecting took it from 130 to 133."""
    conn, clock = MagicMock(), MagicMock(return_value=130.0)

    def connect(url):
        clock.return_value = 133.0
        return conn
    with patch("shared.db.get_connection", side_effect=connect), \
         patch("web.spend_store.time.monotonic", clock), \
         patch("shared.db.fetch_one", return_value=draft) as lookup:
        spend_store.save(rows, job, started=100.0)
    cur = conn.cursor.return_value.__enter__.return_value
    conn.commit.assert_called_once()
    conn.close.assert_called_once()
    return [c.args[1] for c in cur.execute.call_args_list], lookup


def _rows(**kw):
    ledger = spend.SpendLedger()
    ledger.add(**{"kind": "llm", "role": "generation", "model": "m", "usd": 0.5, **kw})
    return ledger.rows()


def test_a_row_says_who_paid_and_whether_it_was_billed():
    [billed], lookup = _save(spend_store.PaidJob(1, 7, "j1", 42), _rows())
    assert (billed["account_id"], billed["athlete_id"], billed["program_id"]) == (7, 1, 42)
    assert billed["billed"] is True and billed["provider"] == "anthropic"
    lookup.assert_not_called()
    [estimated], _ = _save(spend_store.PaidJob(1, 7, "j1", 42), _rows(kind="embedding", estimated=True))
    assert estimated["billed"] is False and estimated["provider"] == "openai"


def test_a_failed_run_is_tied_to_the_draft_it_left_and_an_old_job_to_its_athlete():
    [row], lookup = _save(spend_store.PaidJob(1), _rows(), draft={"id": 77})
    assert row["program_id"] == 77 and row["account_id"] == 1       # queued before accounts were passed
    assert lookup.call_args.args[2] == (1, 34)                       # a slow connect doesn't lose the draft
    [row], _ = _save(spend_store.PaidJob(1), _rows(), draft=None)
    assert row["program_id"] is None


def test_the_continuation_keeps_charging_the_same_account(saved):
    redis = FakeRedis()
    with patch("orchestrator.run", return_value=42), patch("web.worker._continuation_state", return_value=(True, 9)):
        asyncio.run(worker.run_generation({"redis": redis, "job_id": "j1"}, 1, account_id=7))
    [(_, kwargs)] = redis.enqueued
    assert kwargs["account_id"] == 7


# ── The budget ───────────────────────────────────────────────────────────────

def _budget_conn(budget, spent, tz="UTC"):
    return FakeConn(("monthly_budget_usd", [{"monthly_budget_usd": budget, "timezone": tz}]),
                    ("FROM llm_spend", [{"usd": Decimal(str(spent))}]))


@pytest.mark.parametrize(("budget", "spent", "refused"), [
    (None, 999, False), (Decimal("10"), 9.99, False), (Decimal("10"), 10, True), (Decimal("10"), 12, True),
    (Decimal("0"), 0, True),                                        # 0 starts nothing, like cost_limit_usd (BUG-33)
])
def test_the_budget_refuses_once_it_is_spent(budget, spent, refused):
    conn = _budget_conn(budget, spent)
    if refused:
        with pytest.raises(jobs.BudgetReached) as e:
            asyncio.run(jobs.require_budget(conn, 7))
        assert e.value.status_code == 409 and "budget_reached" in e.value.detail
    else:
        asyncio.run(jobs.require_budget(conn, 7))
    assert bool(conn.sent("FROM llm_spend")) is (budget is not None)   # no budget: nothing is summed


def test_the_month_is_the_accounts_own():
    with fixed_clock("2026-03-01T02:00"):
        assert q.month_start("UTC") == datetime(2026, 3, 1, tzinfo=UTC)
        assert q.month_start("America/Toronto").astimezone(UTC) == datetime(2026, 2, 1, 5, tzinfo=UTC)   # still February
        assert q.month_start("Nowhere/At_All") == q.month_start(None) == datetime(2026, 3, 1, tzinfo=UTC)
        assert q.month_start("UTC", 11) == datetime(2025, 4, 1, tzinfo=UTC)
        conn = _budget_conn(Decimal("10"), 0, tz="America/Toronto")
        asyncio.run(jobs.require_budget(conn, 7))
        [(_, args)] = conn.sent("FROM llm_spend")
        assert args == (7, q.month_start("America/Toronto"))


def test_twelve_months_with_the_empty_ones():
    conn = FakeConn(("FROM llm_spend", [{"month": "2026-01", "usd": Decimal("3"), "calls": 4}]))
    with fixed_clock("2026-03-15T12:00"):
        months = asyncio.run(q.spend_by_month(conn, 7, "UTC"))
    assert len(months) == 12 and months[0]["month"] == date(2026, 3, 1) and months[-1]["month"] == date(2025, 4, 1)
    assert [m["usd"] for m in months[:3]] == [0.0, 0.0, 3.0]


# A coach (account 7) working on athlete 1.
COACH = {"athlete_id": 7, "acting_athlete_id": 1, "acting_athlete_name": "A"}
PROGRAM = {"id": 5, "athlete_id": 1, "status": "draft", "rationale": None}


@pytest.fixture
def as_coach():
    from web.deps import get_db, limiter
    was, before = limiter.enabled, app.dependency_overrides.get(get_db)
    limiter.enabled = False
    app.dependency_overrides.pop(get_db, None)
    with patch("web.queries.coach.is_linked", new=AsyncMock(return_value=True)), \
         patch("web.routers.program.q.get_program_head", new=AsyncMock(return_value=PROGRAM)), \
         patch("web.routers.program.q.is_resumable", return_value=True), \
         patch("web.routers.session_edit.q.editable_session", new=AsyncMock(return_value={
             "athlete_id": 1, "status": "draft", "logged": False, "resumable_plan": True})):
        yield web_client(COACH, conn=MagicMock())
    limiter.enabled = was
    app.dependency_overrides.pop(get_db, None)
    if before:
        app.dependency_overrides[get_db] = before


PAID_POSTS = {"/generate/run": "submit_generation", "/program/5/resume": "submit_generation",
              "/program/5/session/2/3/regenerate": "submit_session_regeneration"}


@pytest.mark.parametrize(("url", "submit"), PAID_POSTS.items())
def test_a_paid_post_charges_and_checks_the_coach_not_the_athlete(as_coach, url, submit):
    with patch("web.jobs.require_budget", new=AsyncMock()) as budget, \
         patch(f"web.jobs.{submit}", new=AsyncMock(return_value="j1")) as submitted:
        assert as_coach.post(url, data={}).status_code == 200
    assert budget.await_args.args[1] == 7
    assert submitted.await_args.args[0] == 1 and submitted.await_args.kwargs["account_id"] == 7


@pytest.mark.parametrize(("url", "submit"), PAID_POSTS.items())
def test_a_spent_budget_starts_nothing(as_coach, url, submit):
    with patch("web.jobs.require_budget", new=AsyncMock(side_effect=jobs.BudgetReached())), \
         patch(f"web.jobs.{submit}", new=AsyncMock()) as submitted:
        r = as_coach.post(url, data={}, headers={"HX-Request": "true"})
    assert r.status_code == 409 and "budget" in r.text and 'data-code="budget_reached"' in r.text
    submitted.assert_not_awaited()


def test_a_dry_run_is_free_so_it_is_not_refused(as_coach):
    with patch("web.jobs.require_budget", new=AsyncMock(side_effect=jobs.BudgetReached())), \
         patch("web.jobs.submit_generation", new=AsyncMock(return_value="j1")):
        assert as_coach.post("/generate/run", data={"dry_run": "on"}).status_code == 200


def test_the_next_macrocycle_block_waits_for_budget_and_the_completion_stands():
    from web.routers import program
    info = {"message": "ok", "finished": False, "macrocycle_id": 3}
    with patch("web.routers.program.q.advance_macrocycle", new=AsyncMock(return_value=info)), \
         patch("web.jobs.require_budget", new=AsyncMock(side_effect=jobs.BudgetReached())), \
         patch("web.jobs.submit_generation", new=AsyncMock()) as submitted:
        out = asyncio.run(program._advance_macrocycle({"id": 5}, None, 1, MagicMock(), MagicMock(), 7))
    assert out is not None and not out["queued"] and "budget" in out["error"] and "<" not in out["error"]
    submitted.assert_not_awaited()


def test_every_paid_submit_checks_the_budget_and_names_the_account():
    """A new route that starts a paid job must do both."""
    submits = 0
    for path in sorted((_WEB / "routers").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.AsyncFunctionDef):
                continue
            calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)]
            for call in calls:
                if call.func.attr in ("submit_generation", "submit_session_regeneration"):
                    submits += 1
                    where = f"{path.name}:{call.lineno}"
                    assert "account_id" in {k.arg for k in call.keywords}, f"{where} names no account_id"
                    assert any(c.func.attr == "require_budget" for c in calls), f"{where}: no require_budget before it"
    assert submits >= 4


# ── The pages ────────────────────────────────────────────────────────────────

NOW = datetime(2026, 3, 9, 12, tzinfo=UTC)
SPEND_RULES = (
    ("session_version", [{"session_version": 0, "is_admin": True}]),
    ("coach_athletes", [{"ok": 1}]),
    ("GROUP BY s.program_id", [
        {"program_id": 5, "athlete_id": 1, "athlete_name": "Ann", "phase": "accumulation", "status": "draft",
         "usd": Decimal("0.0312"), "calls": 3, "last_at": NOW},
        {"program_id": None, "athlete_id": None, "athlete_name": None, "phase": None, "status": None,
         "usd": Decimal("1.5"), "calls": 1, "last_at": NOW}]),
    ("GROUP BY role, model", [{"role": "generation", "model": "openai/x", "provider": "openrouter", "usd": Decimal("2"),
                               "calls": 1200, "tokens_in": 5000, "tokens_out": 70, "billed": False}]),
    ("GROUP BY role", [{"role": "explain", "usd": Decimal("2"), "calls": 2, "tokens_in": 9, "tokens_out": 1}]),
    ("AS day", [{"day": date(2026, 3, 9), "usd": Decimal("2"), "calls": 2, "accounts": 1}]),
    ("unnest", [{"id": 7, "usd": Decimal("9")}]),
    ("ORDER BY lower\\(name\\)", [
        {"id": 7, "name": "Cat", "username": "cat", "is_admin": False, "timezone": None, "monthly_budget_usd": Decimal("5")},
        {"id": 8, "name": "Dee", "username": "dee", "is_admin": True, "timezone": "UTC", "monthly_budget_usd": None}]),
)


@pytest.fixture
def page():
    """page(session, *rules): a client on a FakeConn whose first matching rule answers."""
    from web.deps import get_db, limiter
    was, before = limiter.enabled, app.dependency_overrides.get(get_db)
    limiter.enabled = False

    def client(session, *rules):
        app.dependency_overrides.pop(get_db, None)
        conn = FakeConn(*rules, *SPEND_RULES)
        return web_client(session, conn=conn, follow=False), conn
    yield client
    limiter.enabled = was
    app.dependency_overrides.pop(get_db, None)
    if before:
        app.dependency_overrides[get_db] = before


def _budget_rules(budget, spent):
    return (("SELECT monthly_budget_usd, timezone", [{"monthly_budget_usd": budget, "timezone": "UTC"}]),
            ("AS usd FROM llm_spend WHERE account_id = \\$1 AND at >= \\$2$", [{"usd": spent}]))


def test_the_usage_page_is_the_logins_own_while_coaching(page):
    client, conn = page(COACH, *_budget_rules(Decimal("10"), Decimal("2.5")))
    r = client.get("/usage")
    assert r.status_code == 200
    assert 'role="progressbar"' in r.text and 'aria-valuenow="25"' in r.text
    assert 'aria-valuetext="$2.50 of $10.00"' in r.text
    assert "$0.0312" in r.text and 'href="/program/5"' in r.text    # athlete 1 is the one being worked on
    assert "Deleted athlete" in r.text and "Program rationale" in r.text
    assert all(args[0] == 7 for sql, args in conn.sent("FROM llm_spend"))


@pytest.mark.parametrize(("budget", "spent", "shown"), [
    (None, "0", "No monthly budget is set"), (Decimal("0"), "0", "budget is used up"),
    (Decimal("4"), "6", 'aria-valuenow="100"')])
def test_the_usage_page_without_a_budget_and_past_one(page, budget, spent, shown):
    client, _ = page({"athlete_id": 7}, *_budget_rules(budget, Decimal(spent)))
    r = client.get("/usage")
    assert r.status_code == 200 and shown in r.text
    assert 'href="/program/5"' not in r.text                        # someone else's program: named, not linked


def test_the_admin_page_and_its_gate(page):
    client, _ = page({"athlete_id": 7})
    r = client.get("/admin/usage?msg=budget_saved&error=<b>x")
    assert r.status_code == 200 and "Budget saved." in r.text and "<b>x" not in r.text
    assert 'action="/admin/usage/7/budget"' in r.text and 'value="5.00"' in r.text
    assert "openai/x" in r.text and "1,200" in r.text and "9 Mar 2026" in r.text
    client, conn = page({"athlete_id": 7}, ("session_version", [{"session_version": 0, "is_admin": False}]))
    assert client.get("/admin/usage").status_code == 403
    assert client.post("/admin/usage/8/budget", data={"budget_usd": "5"}).status_code == 403
    assert not conn.sent("UPDATE athletes")


@pytest.mark.parametrize(("text", "stored"), [("25", 25.0), ("0", 0.0), ("", None), (" $12.345 ", 12.35)])
def test_an_admin_sets_a_budget(page, text, stored):
    client, conn = page({"athlete_id": 7}, ("UPDATE athletes", [{"id": 8}]))
    r = client.post("/admin/usage/8/budget", data={"budget_usd": text})
    assert r.status_code == 303 and r.headers["location"] == "/admin/usage?msg=budget_saved"
    [(_, args)] = conn.sent("UPDATE athletes")
    assert args[0] == 8 and args[1] == (None if stored is None else pytest.approx(stored, abs=0.006))


@pytest.mark.parametrize("text", ["-1", "nan", "inf", "10001", "ten"])
def test_a_bad_budget_is_refused(page, text):
    client, conn = page({"athlete_id": 7})
    r = client.post("/admin/usage/8/budget", data={"budget_usd": text})
    assert r.headers["location"] == "/admin/usage?error=bad_budget" and not conn.sent("UPDATE athletes")
    with pytest.raises(ValueError):
        _parse_budget(text)


def test_a_budget_for_nobody_says_so(page):
    client, _ = page({"athlete_id": 7})
    r = client.post("/admin/usage/99/budget", data={"budget_usd": "5"})
    assert r.headers["location"] == "/admin/usage?error=no_account"


def test_money_format():
    assert [_fmt_usd(v) for v in (None, 0, 0.0312, Decimal("0.5"), 1, 1234.5)] == [
        "$0.00", "$0.00", "$0.0312", "$0.5000", "$1.00", "$1,234.50"]
