# tests/test_coach_roster.py
"""FEAT-18: the coach page's roster — what each column and flag means, the order,
and that the queries don't grow with the number of athletes."""

from datetime import date, timedelta

import pytest
from tests.factories import FakeConn, web_client
from web.roster import build_roster

TODAY = date(2026, 12, 22)                       # a Tuesday


@pytest.fixture(autouse=True)
def _today(monkeypatch):
    monkeypatch.setattr("web.roster.today_in_tz", lambda tz: TODAY)


def _athlete(id=7, name="Sam", **kw):
    return {"id": id, "name": name, "level": "beginner", "sessions_per_week": 3, "origin": "granted",
            "has_login": True, "active_program": None, **kw}


def _program(id=70, athlete_id=7, status="active", start=TODAY - timedelta(days=22), weeks=6, **kw):
    return {"id": id, "athlete_id": athlete_id, "status": status, "name": f"P{id}", "phase": "accumulation",
            "start_date": start, "duration_weeks": weeks, "sessions_per_week": 3, "macrocycle_id": None,
            "rationale": "# Overview", "generation_params": {"resume": True}, **kw}


def _sessions(program_id, weeks, logged=(), days=3):
    return [{"program_id": program_id, "week_number": w, "day_number": d, "logged": (w, d) in logged}
            for w in range(1, weeks + 1) for d in range(1, days + 1)]


def _entry(program_id=70, rpe=None, target=None, make=None, ref="snatch"):
    return {"program_id": program_id, "rpe": rpe, "rpe_target": target, "make_rate": make, "intensity_reference": ref}


def _person(id=7, **kw):
    return {"id": id, "timezone": "UTC", "training_weekdays": None, "last_log": None,
            "competition_date": None, "competition_name": None, **kw}


def _build(athletes=None, **data):
    empty = {"people": [], "programs": [], "sessions": [], "entries": [], "flagged": []}
    return build_roster(athletes or [_athlete()], {**empty, **data})


ALL_OF = lambda weeks: {(w, d) for w in range(1, weeks + 1) for d in (1, 2, 3)}  # noqa: E731


def test_week_adherence_and_sessions_behind():
    # started 22 days ago: week 4; weeks 2 and 3 ended in the last 14 days
    [row] = _build(programs=[_program()], sessions=_sessions(70, 6, logged={(1, 1), (2, 1), (2, 2), (2, 3), (3, 1)}))
    assert row["week"] == 4
    assert row["adherence"] == {"prescribed": 6, "logged": 4, "pct": 67}
    assert row["flags"] == ["4 sessions behind"]            # W1D2, W1D3, W3D2, W3D3; week 4 isn't over


def test_adherence_uses_the_planned_days_when_there_are_any():
    # Mon / Wed / Fri; the block started Monday 14 Dec: Mon, Wed, Fri, Mon 21 fell due by Tuesday 22
    program = _program(start=date(2026, 12, 14))
    [row] = _build(people=[_person(training_weekdays=[0, 2, 4])], programs=[program],
                   sessions=_sessions(70, 6, logged={(1, 1), (1, 3), (2, 1)}))
    assert row["adherence"] == {"prescribed": 4, "logged": 3, "pct": 75}


def test_a_first_week_has_no_adherence_yet():
    [row] = _build(programs=[_program(start=TODAY)], sessions=_sessions(70, 6))
    assert row["adherence"] is None and row["flags"] == []


def test_make_rate_and_rpe_follow_the_outcome_definitions():
    rates = [1.0, 1.0, 1.0, 0.6, 0.6, 0.6]
    entries = [_entry(make=r) for r in rates] + [_entry(make=0.0, ref="row")] + [_entry(rpe=9, target=8)]
    [row] = _build(programs=[_program()], sessions=_sessions(70, 6, ALL_OF(3)), entries=entries)
    assert row["make_rate"]["avg"] == pytest.approx(0.8) and row["make_rate"]["trend"] == "descending"
    assert row["rpe"] == {"avg": 1.0, "trend": None}        # one entry: no trend to read
    [row] = _build(programs=[_program()], sessions=_sessions(70, 6, ALL_OF(3)))
    assert row["make_rate"] is None and row["rpe"] is None  # nothing logged is not 0


def test_block_end_flags():
    over = _program(start=TODAY - timedelta(weeks=6))
    assert _build(programs=[over], sessions=_sessions(70, 6, ALL_OF(5)))[0]["flags"] == ["Block over with 3 sessions unlogged"]
    assert _build(programs=[_program()], sessions=_sessions(70, 6, ALL_OF(6)))[0]["flags"] == ["Block finished: complete it"]


def test_review_flag_skips_sessions_already_trained():
    flagged = [{"program_id": 70, "week_number": 1, "day_number": 1}, {"program_id": 70, "week_number": 5, "day_number": 1}]
    [row] = _build(programs=[_program()], sessions=_sessions(70, 6, ALL_OF(3)), flagged=flagged)
    assert row["flags"] == ["1 session to review"]


@pytest.mark.parametrize("draft, flag", [
    ({}, "Draft waiting to be activated"),
    ({"rationale": None}, "Draft unfinished: still generating, or stopped"),
    ({"rationale": "# Generation Aborted — Cost Limit\nx"}, "Draft stopped: Generation Aborted — Cost Limit"),
])
def test_draft_flags(draft, flag):
    [row] = _build(programs=[_program(80, status="draft", **draft)], sessions=_sessions(80, 6))
    assert row["flags"] == [flag] and row["program"] is None


def test_a_draft_older_than_the_active_program_is_ignored():
    programs = [_program(70), _program(60, status="draft")]
    assert _build(programs=programs, sessions=_sessions(70, 6, ALL_OF(3)))[0]["flags"] == []
    programs[1]["id"] = 90
    assert _build(programs=programs, sessions=_sessions(70, 6, ALL_OF(3)))[0]["flags"] == ["Draft waiting to be activated"]


def test_next_meet_only_when_ahead():
    meet = lambda d: _build(people=[_person(competition_date=d, competition_name="Open")])[0]["meet"]  # noqa: E731
    assert meet(TODAY + timedelta(days=20)) == {"date": TODAY + timedelta(days=20), "name": "Open", "days": 20, "weeks": 2}
    assert meet(TODAY)["days"] == 0 and meet(TODAY - timedelta(days=1)) is None


def test_athletes_needing_attention_come_first():
    athletes = [_athlete(1, "Ann"), _athlete(2, "bo"), _athlete(3, "Cy")]
    programs = [_program(10, 1), _program(20, 2), _program(30, 3)]
    sessions = _sessions(10, 6, ALL_OF(3)) + _sessions(20, 6, ALL_OF(3)) + _sessions(30, 6)
    assert [r["name"] for r in _build(athletes, programs=programs, sessions=sessions)] == ["Cy", "Ann", "bo"]


# ── The page and its queries ─────────────────────────────────────────────────

def _conn(n):
    athletes = [_athlete(i, f"Athlete{i}") for i in range(100, 100 + n)]
    return FakeConn(
        (r"session_version", [{"session_version": 0, "is_admin": False}]),
        (r"ca\.athlete_id\s+WHERE ca\.coach_id", athletes),
        (r"AS last_log", [_person(a["id"], last_log=TODAY, competition_date=TODAY + timedelta(days=5)) for a in athletes]),
        (r"DISTINCT ON \(athlete_id, status\)", [_program(a["id"] * 10, a["id"]) for a in athletes]),
        (r"IS NOT NULL AS logged", [s for a in athletes for s in _sessions(a["id"] * 10, 6, ALL_OF(2))]),
        (r"se\.rpe_target", [_entry(a["id"] * 10, rpe=8, target=8, make=0.9) for a in athletes]),
    )


def test_the_page_asks_the_same_queries_for_one_athlete_or_thirty():
    counts = {}
    for n in (1, 30):
        conn = _conn(n)
        html = web_client({"athlete_id": 1}, conn=conn).get("/coach").text
        assert html.count('action="/coach/switch"') == n and html.count("3 sessions behind") == n
        assert "Week 4 of 6" in html and "90%" in html and "5 days out" in html
        [(_, args)] = conn.sent("AS last_log")
        assert args == (list(range(100, 100 + n)),)          # the linked athletes and nobody else
        counts[n] = len(conn.calls)
    assert counts[1] == counts[30] == 9                      # login, links, five roster queries, briefs, coaches


def test_no_links_no_roster_queries():
    conn = _conn(0)
    html = web_client({"athlete_id": 1}, conn=conn).get("/coach").text
    assert "No athletes yet" in html and "Saved briefs" not in html and not conn.sent("AS last_log")


@pytest.fixture(autouse=True)
def _restore_db_override():
    from web.app import app
    from web.deps import get_db
    before = app.dependency_overrides.get(get_db)
    yield
    if before is None:
        app.dependency_overrides.pop(get_db, None)
    else:
        app.dependency_overrides[get_db] = before
