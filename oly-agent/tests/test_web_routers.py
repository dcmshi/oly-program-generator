# oly-agent/tests/test_web_routers.py
"""
FastAPI route tests using TestClient with mocked DB and query functions.

Authentication uses a properly signed session cookie (same as real sessions)
so the auth middleware works correctly without patching internals.
All tests are mock-based — no live DB or API keys required.

Run: PYTHONUTF8=1 uv run pytest tests/test_web_routers.py
"""

import base64
import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from fastapi.testclient import TestClient

_INTEGRATION = os.getenv("INTEGRATION_TESTS", "").lower() in ("1", "true")


class _Skip(Exception):
    pass


def _integration_only():
    if not _INTEGRATION:
        raise _Skip("set INTEGRATION_TESTS=1 to enable")


# ── App + auth setup ──────────────────────────────────────────────────────────

from web.app import app
from web.deps import get_db, get_settings, limiter

# These tests share one process, so the per-minute limits count across the whole
# file: the 6th test to POST /program/{id}/complete (5/minute) got a 429 that had
# nothing to do with what it was checking. Rate limiting itself is covered by
# test_limiter_serves_requests_when_redis_is_down, which builds its own limiter.
limiter.enabled = False

_mock_conn = MagicMock()


async def _db_override():
    yield _mock_conn


app.dependency_overrides[get_db] = _db_override


@pytest.fixture(autouse=True)
def _athlete_timezone_utc():
    """Routes that date things in the athlete's timezone (the program page's
    current week, UX-10) read it from the DB; `_mock_conn` can't answer an
    await. A test that cares about the zone patches it again inside — the
    innermost patch wins."""
    with patch("web.queries.dashboard.get_athlete_timezone", return_value="UTC"), \
         patch("web.queries.dashboard.get_training_weekdays", return_value=[]), \
         patch("web.queries.share.sources_by_session", return_value={}), \
         patch("web.queries.program.get_flagged_sessions", return_value=set()), \
         patch("web.queries.program.generation_stats", return_value=None), \
         patch("web.queries.dashboard.get_program_to_replace", return_value=None), \
         patch("web.queries.dashboard.get_unlogged_sessions", return_value=[]), \
         patch("web.queries.adapt.preview", return_value={"maxes": None, "adapt": None}), \
         patch("web.routers.program._redose_link", return_value=None):  # FEAT-4 / GEN-3
        yield


def _make_session_cookie(data: dict) -> str:
    """Create a properly signed Starlette session cookie."""
    from itsdangerous import TimestampSigner
    secret = get_settings().secret_key
    signer = TimestampSigner(secret)
    payload = base64.b64encode(json.dumps(data).encode("utf-8"))
    return signer.sign(payload).decode("utf-8")


_AUTH_COOKIE = _make_session_cookie({"athlete_id": 1, "athlete_name": "Test"})

# Default client: authenticated (has a valid session cookie)
_client = TestClient(app, follow_redirects=True)
_client.cookies.set("session", _AUTH_COOKIE)

# Unauthenticated client: no session, no redirect following
_unauthed = TestClient(app, follow_redirects=False)


# ── Fixtures ──────────────────────────────────────────────────────────────────

def _program(status="active", **overrides):
    base = {
        "id": 1, "athlete_id": 1, "name": "Accumulation Block", "status": status,
        "phase": "accumulation", "duration_weeks": 6, "sessions_per_week": 4,
        "start_date": "2026-01-01", "rationale": None, "outcome_summary": None,
    }
    return {**base, **overrides}


def _week_data():
    return [{
        "week_number": 1,
        "sessions": [{
            "id": 1, "week_number": 1, "day_number": 1,
            "session_label": "Snatch Day", "estimated_duration_minutes": 60,
            "focus_area": "snatch", "log_id": None,
            "exercises": [{
                "id": 1, "exercise_order": 1, "exercise_name": "Snatch",
                "sets": 4, "reps": 3, "intensity_pct": 75.0,
                "absolute_weight_kg": 75.0, "rpe_target": 7.5,
                "rest_seconds": 180, "selection_rationale": None,
            }],
        }],
    }]


def _session_detail():
    return {
        "id": 1, "week_number": 1, "day_number": 1,
        "session_label": "Snatch Day", "estimated_duration_minutes": 60,
        "focus_area": "snatch", "program_id": 1, "athlete_id": 1,
        "program_name": "Accumulation Block",
        "exercises": [{
            "id": 1, "exercise_order": 1, "exercise_name": "Snatch",
            "sets": 4, "reps": 3, "intensity_pct": 75.0,
            "absolute_weight_kg": 75.0, "rpe_target": 7.5,
            "rest_seconds": 180, "selection_rationale": None,
        }],
    }


def _log():
    return {
        "id": 10, "session_id": 1, "athlete_id": 1,
        "log_date": "2026-01-01", "overall_rpe": 7.0, "notes": None,
        "session_feel": None,
    }


def _tle():
    return {
        "id": 5, "exercise_name": "Snatch", "weight_kg": 75.0,
        "rpe": 7.0, "reps_per_set": [3, 3, 3], "sets_completed": 3,
        "make_rate": 0.9, "technical_notes": None, "session_exercise_id": 1,
    }


# ── Auth / middleware tests ───────────────────────────────────────────────────

def test_unauthenticated_redirect_to_login():
    """Requests without a session cookie should redirect to /login."""
    r = _unauthed.get("/")
    assert r.status_code in (302, 307), f"Expected redirect, got {r.status_code}"
    assert "/login" in r.headers.get("location", "").lower()


def test_login_page_accessible_without_auth():
    """GET /login should be publicly accessible."""
    r = _unauthed.get("/login")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"


def test_login_invalid_credentials_returns_401():
    with patch("web.routers.auth.async_fetch_one", return_value=None):
        r = _unauthed.post("/login", data={"username": "bad", "password": "bad"})
    assert r.status_code == 401, f"Expected 401, got {r.status_code}"


def test_login_valid_credentials_redirects():
    import bcrypt
    hashed = bcrypt.hashpw(b"secret", bcrypt.gensalt()).decode()
    mock_athlete = {"id": 1, "name": "Test", "password_hash": hashed, "is_admin": True, "session_version": 0}
    client = TestClient(app, follow_redirects=False)
    with patch("web.routers.auth.async_fetch_one", return_value=mock_athlete):
        r = client.post("/login", data={"username": "test", "password": "secret"})
    assert r.status_code == 303, f"Expected 303, got {r.status_code}"
    assert r.headers.get("location") == "/"


def test_htmx_unauthenticated_returns_hx_redirect():
    """HTMX requests from unauthenticated users get HX-Redirect, not 302."""
    r = _unauthed.get("/", headers={"HX-Request": "true"})
    assert r.status_code == 200, f"Expected 200 (HX-Redirect), got {r.status_code}"
    assert r.headers.get("HX-Redirect") == "/login"


# ── Dashboard ─────────────────────────────────────────────────────────────────

def test_dashboard_no_program():
    with patch("web.queries.dashboard.get_active_program", return_value=None):
        with patch("web.queries.program.get_athlete_maxes", return_value=[]):
            with patch("web.queries.dashboard.get_lift_ratios", return_value={}):
                with patch("web.queries.dashboard.get_goal_progress", return_value=None), \
                     patch("web.queries.dashboard.get_athlete_timezone", return_value="UTC"):
                    r = _client.get("/")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"
    assert b"No program" in r.content or b"Generate" in r.content, "Expected no-program state"


def test_dashboard_with_active_program():
    prog = _program()
    with patch("web.queries.dashboard.get_active_program", return_value=prog):
        with patch("web.queries.dashboard.get_current_week_sessions", return_value=[]):
            with patch("web.queries.dashboard.get_adherence", return_value={"prescribed": 0, "logged": 0, "pct": 0}):
                with patch("web.queries.dashboard.get_warnings", return_value=[]):
                    with patch("web.queries.program.get_athlete_maxes", return_value=[]):
                        with patch("web.queries.dashboard.get_lift_ratios", return_value={}):
                            with patch("web.queries.dashboard.get_goal_progress", return_value=None):
                                with patch("web.queries.dashboard.get_athlete_timezone", return_value="UTC"):
                                    r = _client.get("/")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"
    assert b"Accumulation Block" in r.content
    assert b"Draft \xe2\x80\x94 review it" not in r.content


def test_dashboard_marks_a_draft_and_keeps_panels_swappable():
    """QA-1: a draft says so; Goal Progress / Lift Ratios carry ids for the max routes' OOB swaps."""
    from contextlib import ExitStack
    with ExitStack() as stack:
        for target, value in (("get_active_program", _program(status="draft")), ("get_current_week_sessions", []),
                              ("get_adherence", {"prescribed": 0, "logged": 0, "pct": 0}), ("get_warnings", []),
                              ("get_lift_ratios", {}), ("get_goal_progress", None), ("get_athlete_timezone", "UTC"),
                              ("get_saved_session_count", 0)):
            stack.enter_context(patch(f"web.queries.dashboard.{target}", return_value=value))
        stack.enter_context(patch("web.queries.program.get_athlete_maxes", return_value=[]))
        r = _client.get("/")
    assert "Draft — review it and activate it" in r.text
    assert 'id="goal-progress"' in r.text and 'id="lift-ratios"' in r.text
    assert "hx-swap-oob" not in r.text                     # only the max routes swap out-of-band


def _dashboard(program, sessions=(), unlogged=(), session_detail=None, saved=0, prescribed=0):
    """`unlogged`: (id, week, day) of the program's unlogged sessions, in order."""
    from contextlib import ExitStack
    with ExitStack() as stack:
        for target, value in (("get_active_program", program), ("get_current_week_sessions", list(sessions)),
                              ("get_unlogged_sessions", [{"id": i, "week_number": w, "day_number": d}
                                                         for i, w, d in unlogged]),
                              ("get_adherence", {"prescribed": prescribed, "logged": 0, "pct": 0}), ("get_warnings", []),
                              ("get_lift_ratios", {}), ("get_goal_progress", None),
                              ("get_saved_session_count", saved)):
            stack.enter_context(patch(f"web.queries.dashboard.{target}", return_value=value))
        stack.enter_context(patch("web.queries.program.get_athlete_maxes", return_value=[]))
        detail = stack.enter_context(patch("web.queries.log_session.get_session_with_exercises",
                                           return_value=session_detail))
        return _client.get("/"), detail


def _session(sid, day, logged=False):
    return {"id": sid, "day_number": day, "session_label": f"Day {day}", "estimated_duration_minutes": 60,
            "focus_area": "snatch", "log_id": 9 if logged else None, "overall_rpe": None}


def test_dashboard_puts_the_next_unlogged_session_first_with_its_exercises():
    """UX-4: the next session to train, with its exercises, at the top."""
    detail = {"id": 12, "week_number": 1, "day_number": 2, "session_label": "Clean day",
              "exercises": [{"exercise_name": "Clean", "sets": 4, "reps": 2, "absolute_weight_kg": 90.0,
                             "complex_id": None, "notes": None}]}
    r, fetch = _dashboard(_program(), sessions=[_session(11, 1, logged=True), _session(12, 2)],
                          unlogged=[(12, 1, 2)], session_detail=detail)
    assert r.status_code == 200 and "Next session · Week 1 · Day 2" in r.text
    assert "Clean day" in r.text and "90 kg" in r.text and 'href="/log/12"' in r.text
    assert fetch.call_args.args[1] == 12


def test_dashboard_rolls_the_next_session_into_next_week():
    from shared.timeutil import today_in_tz
    r, fetch = _dashboard(_program(start_date=today_in_tz("UTC").isoformat()),    # week 1 of 6
                          sessions=[_session(11, 1, logged=True)], unlogged=[(21, 2, 1)],
                          session_detail={"id": 21, "week_number": 2, "day_number": 1,
                                          "session_label": "W2", "exercises": []})
    assert fetch.call_args.args[1] == 21 and "Next session · Week 2 · Day 1" in r.text
    assert "behind)" not in r.text


def test_dashboard_offers_the_skipped_sessions_first():
    """UX-18: a week behind, the next session is the oldest unlogged one, with the count behind."""
    from datetime import timedelta

    from shared.timeutil import today_in_tz
    start = (today_in_tz("UTC") - timedelta(days=15)).isoformat()                 # week 3 of 6
    r, fetch = _dashboard(_program(start_date=start), unlogged=[(12, 2, 3), (13, 2, 4), (21, 3, 1)],
                          session_detail={"id": 12, "week_number": 2, "day_number": 3, "session_label": "Late one",
                                          "exercises": []})
    assert fetch.call_args.args[1] == 12 and "Next session · Week 2 · Day 3" in r.text
    assert "(2 behind)" in r.text and "Block finished" not in r.text


def test_dashboard_prompts_to_complete_a_finished_block():
    """UX-19: everything logged, or the last week is past — and neither for a program with no sessions."""
    from datetime import timedelta

    from shared.timeutil import today_in_tz
    utc_today = today_in_tz("UTC")               # the athlete's day here, not this machine's
    today = utc_today.isoformat()
    r, fetch = _dashboard(_program(start_date=today), prescribed=8)
    assert "Block finished" in r.text and "Review and complete" in r.text
    fetch.assert_not_called()
    r, _ = _dashboard(_program(start_date=today))
    assert "Review and complete" not in r.text
    detail = {"id": 9, "week_number": 6, "day_number": 4, "session_label": "Last", "exercises": []}
    for days, over in ((41, False), (42, True)):                                  # 6 weeks = 42 days
        start = (utc_today - timedelta(days=days)).isoformat()
        r, _ = _dashboard(_program(start_date=start), unlogged=[(9, 6, 4)], session_detail=detail, prescribed=24)
        assert ("6 weeks are over" in r.text and "1 session is still unlogged" in " ".join(r.text.split())) is over


def test_dashboard_shows_a_draft_as_a_draft():
    """UX-15: no week maths, no adherence and no logging for a draft."""
    draft = _program(status="draft", generation_params={"resume": {"plan": {}}},
                     rationale="# Generation Aborted — Cost Limit\n…", duration_weeks=4, sessions_per_week=4)
    r, fetch = _dashboard(draft, saved=6)
    assert "6 of 16 sessions generated" in r.text and "Generation Aborted — Cost Limit" in r.text
    assert "Week 1 of" not in r.text and "Log session" not in r.text and "Adherence" not in r.text
    fetch.assert_not_called()
    clean = _program(status="draft", generation_params={"resume": {"plan": {}}}, rationale="# Why\n…")
    r, _ = _dashboard(clean, saved=16)
    assert "Nothing is scheduled until it is activated" in r.text


def test_dashboard_query_never_prefers_an_eval_draft():
    import asyncio

    from web.queries import dashboard as dq
    seen = {}

    async def fake(conn, sql, *params):
        seen["sql"] = sql
    with patch("web.async_db.async_fetch_one", fake):
        asyncio.run(dq.get_active_program(MagicMock(), 1))
    order = seen["sql"].split("ORDER BY", 1)[1]
    assert order.index("'active'") < order.index("[baseline:") < order.index("created_at DESC")


# ── Program list ──────────────────────────────────────────────────────────────

def test_program_list_empty():
    with patch("web.queries.program.get_all_programs", return_value=[]):
        r = _client.get("/program")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"
    assert b"No programs" in r.content or b"Generate" in r.content


def test_program_list_with_programs():
    with patch("web.queries.program.get_all_programs", return_value=[_program()]):
        r = _client.get("/program")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"
    assert b"Accumulation Block" in r.content


def test_program_list_labels_the_rpe_deviation():
    """QA-1: "RPE 0.0" read as an RPE of zero; it is the average deviation from target."""
    done = _program(status="completed", outcome_summary={"adherence_pct": 100.0, "avg_make_rate": 1.0,
                                                         "avg_rpe_deviation": 0.0, "make_rate_by_lift": {}})
    with patch("web.queries.program.get_all_programs", return_value=[done]):
        r = _client.get("/program")
    text = " ".join(r.text.split())
    assert "RPE vs target 0.0" in text


# ── Program detail ────────────────────────────────────────────────────────────

def test_program_detail_renders():
    with patch("web.queries.program.get_program", return_value=_program()):
        with patch("web.queries.program.get_program_weeks", return_value=_week_data()):
            with patch("web.queries.program.get_program_volume_by_week", return_value=[]):
                r = _client.get("/program/1")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"
    assert b"Accumulation Block" in r.content


def test_program_detail_opens_the_current_week_of_an_active_program():
    """UX-10: the week the athlete is in opens, not always week 1; a draft opens week 1."""
    import re
    from datetime import timedelta

    from shared.timeutil import today_in_tz
    weeks = [{**w, "week_number": n} for n in (1, 2, 3) for w in _week_data()]
    start = (today_in_tz("UTC") - timedelta(days=15)).isoformat()   # day 15 → week 3

    def open_weeks(status):
        with patch("web.queries.program.get_program",
                   return_value=_program(status=status, start_date=start, duration_weeks=3)), \
             patch("web.queries.program.get_program_weeks", return_value=weeks), \
             patch("web.queries.program.get_program_volume_by_week", return_value=[]), \
             patch("web.queries.dashboard.get_athlete_timezone", return_value="UTC"):
            r = _client.get("/program/1")
        assert r.status_code == 200
        return re.findall(r"<details[^>]*\sopen\b[^>]*>\s*<summary[^>]*>\s*<div[^>]*>\s*"
                          r'<h2 class="text-lg font-semibold">Week (\d+)</h2>', r.text)

    assert open_weeks("active") == ["3"]
    assert open_weeks("draft") == ["1"]


def test_program_detail_shows_the_coach_brief_only_when_present():
    """COACH-1: generation_params.coach is rendered as the program's brief."""
    coach = {"phase": "intensification", "sessions_per_week": 3, "strength_limiters": [],
             "lift_emphasis": "cj_biased", "technical_faults": ["slow_turnover"],
             "injuries": ["left knee"], "note": "No max singles before week 4"}
    for params, expected in (({"model": "m", "coach": coach}, True), ({"model": "m"}, False), (None, False)):
        with patch("web.queries.program.get_program", return_value=_program(generation_params=params)), \
             patch("web.queries.program.get_program_weeks", return_value=_week_data()), \
             patch("web.queries.program.get_program_volume_by_week", return_value=[]):
            r = _client.get("/program/1")
        assert r.status_code == 200
        assert ("Coach&#39;s brief" in r.text or "Coach's brief" in r.text) is expected
    with patch("web.queries.program.get_program", return_value=_program(generation_params={"coach": coach})), \
         patch("web.queries.program.get_program_weeks", return_value=_week_data()), \
         patch("web.queries.program.get_program_volume_by_week", return_value=[]):
        text = " ".join(_client.get("/program/1").text.split())
    for fragment in ("Phase:</span> intensification", "Sessions per week:</span> 3",
                     "Strength limiters:</span> none", "Injuries:</span> left knee",
                     "Note:</span> No max singles before week 4",
                     "Lift emphasis:</span> C&amp;J-biased",                 # form labels, not raw values
                     "Technical faults:</span> Slow turnover"):
        assert fragment in text, fragment


def _program_page(program, weeks=None, volume=(), **extra):
    """GET the program page; `extra` patches the route's other reads by dotted name under web.queries."""
    from contextlib import ExitStack
    with ExitStack() as stack:
        for target, value in (("program.get_program", program), ("program.get_program_weeks", weeks or _week_data()),
                              ("program.get_program_volume_by_week", list(volume)),
                              *((k.replace("__", "."), v) for k, v in extra.items())):
            stack.enter_context(patch(f"web.queries.{target}", return_value=value))
        r = _client.get("/program/1")
    assert r.status_code == 200, r.text[:300]
    return " ".join(r.text.split())


def test_activating_names_the_program_it_replaces():
    """UX-29, with the draft's own warning first when it has one."""
    import html
    draft = _program(status="draft", rationale="# Review Before Activating\n1 session(s)…")
    replaces = {"name": 'Base "A"', "unlogged": 3}
    text = html.unescape(_program_page(draft, dashboard__get_program_to_replace=replaces))
    assert "Activate anyway? This replaces your active program \"Base \"A\"\", which has 3 unlogged sessions." in text
    text = html.unescape(_program_page(_program(status="draft"), dashboard__get_program_to_replace={**replaces, "unlogged": 0}))
    assert 'hx-confirm="This replaces your active program "Base "A"". It will be marked superseded."' in text
    assert "Activate anyway…" not in text
    assert "This replaces" not in _program_page(_program(status="draft"))


def test_completing_says_how_many_sessions_are_unlogged():
    """UX-30."""
    weeks = _week_data()
    second = {**weeks[0]["sessions"][0], "id": 2, "day_number": 2, "log_id": 7}
    weeks[0]["sessions"].append(second)
    assert "1 of 2 sessions logged — complete anyway?" in _program_page(_program(), weeks)
    assert "Every session is logged" in _program_page(_program(), [{"week_number": 1, "sessions": [second]}])
    from web.app import templates
    swapped = templates.get_template("partials/program_actions.html").render(program=_program())
    assert "Mark this program as complete" in swapped                 # the swap after Activate has no counts


def test_program_page_marks_the_next_and_the_flagged_sessions():
    """UX-25 / UX-47: a flagged session links to Checks; without an audit it is only marked."""
    weeks = _week_data()
    weeks[0]["sessions"].insert(0, {**weeks[0]["sessions"][0], "id": 5, "day_number": 0, "log_id": 3})
    text = _program_page(_program(), weeks)
    assert text.count('id="next"') == 1 and text.index('id="next"') > text.index("✓ Logged")
    assert "Needs review" not in text and 'id="next"' not in _program_page(_program(status="draft"), weeks)
    audit = {"counts": {"error": 1, "warning": 0}, "findings": [
        {"severity": "error", "check": "slots", "message": "m", "week": 1, "day": 1, "exercise": None}]}
    flagged = {"program__get_flagged_sessions": {(1, 1)}}
    text = _program_page(_program(status="draft", generation_params={"audit": audit}), weeks, **flagged)
    assert text.count("Needs review") == 1 and 'href="#checks"' in text and 'id="checks"' in text
    text = _program_page(_program(status="draft"), weeks, **flagged)
    assert text.count("Needs review") == 1 and 'href="#checks"' not in text


def test_week_header_shows_the_weeks_comp_lift_range_and_deload():
    """UX-73: working sets of every session; warm-ups, accessories and complexes left out."""
    def ex(name, pct, comp=True, warm=False, complex_id=None):
        return {"id": 1, "exercise_order": 1, "exercise_name": name, "sets": 3, "reps": 2, "intensity_pct": pct,
                "absolute_weight_kg": 80.0, "rpe_target": 8.0, "rest_seconds": 120, "selection_rationale": None,
                "is_comp_lift": comp, "is_warmup": warm, "complex_id": complex_id}
    base = _week_data()[0]["sessions"][0]
    weeks = [{"week_number": 1, "sessions": [
        {**base, "id": 1, "exercises": [ex("Snatch", 55, warm=True), ex("Snatch", 70), ex("Snatch Pull", 100, comp=False)]},
        {**base, "id": 2, "day_number": 2, "exercises": [ex("Clean & Jerk", 85.5), ex("Complex", 90, complex_id=4)]}]},
             {"week_number": 2, "sessions": [{**base, "id": 3, "week_number": 2, "exercises": [ex("Snatch", 65)]}]}]
    params = {"resume": {"plan": {"weekly_targets": [{"week_number": 1, "is_deload": False},
                                                     {"week_number": 2, "is_deload": True}]}}}
    text = _program_page(_program(generation_params=params), weeks)
    assert "comp lifts 70–85.5%" in text and "comp lifts 65%" in text
    assert text.count(">Deload</span>") == 1 and text.index(">Deload</span>") > text.index("Week 2</h2>")
    assert "comp lifts" not in _program_page(_program())               # rows without the flag


def test_program_table_prints_rpe_once_and_keeps_the_gym_data_on_a_phone():
    """UX-48 / UX-59."""
    weeks = _week_data()
    row = weeks[0]["sessions"][0]["exercises"][0]
    text = _program_page(_program(), weeks)
    assert "75% · RPE 7.5 · 3 min rest" in text and ">7.5</td>" in text
    row.update(absolute_weight_kg=None, rpe_target=8, rest_seconds=100, intensity_pct=None)
    text = _program_page(_program(), weeks)
    assert "load by feel\">RPE 8.0</span>" in text and "RPE RPE" not in text and "RPE 8 · 100 s rest" in text


def test_volume_chart_is_named_and_in_the_viewers_unit():
    """UX-55 / UX-67."""
    volume = [{"week": 1, "prescribed": 1000, "actual": None}, {"week": 2, "prescribed": 1200, "actual": 900}]
    text = _program_page(_program(), volume=volume)
    assert "Week 1: 1000 kg prescribed. Week 2: 1200 kg prescribed, 900 kg logged." in text
    assert '"100000 kg".split' in text
    client = TestClient(app)
    client.cookies.set("session", _make_session_cookie({"athlete_id": 1, "athlete_name": "Test", "unit": "lb"}))
    with patch("web.queries.program.get_program", return_value=_program()), \
         patch("web.queries.program.get_program_weeks", return_value=_week_data()), \
         patch("web.queries.program.get_program_volume_by_week", return_value=volume):
        r = client.get("/program/1")
    assert '"220462 lb".split' in r.text


def test_program_page_opens_only_the_content_for_print():
    """UX-69: the weeks and the rationale carry data-print-open; "Why" and Checks don't."""
    import re
    weeks = _week_data()
    weeks[0]["sessions"][0]["exercises"][0]["selection_rationale"] = "Because."
    text = _program_page(_program(rationale="# Why\nText"), weeks)
    assert len(re.findall(r"<details data-print-open", text)) == 2
    assert text.count("<details") > 2 and "afterprint" in text and "beforeprint" in text


def test_program_detail_404_for_missing():
    with patch("web.queries.program.get_program", return_value=None):
        r = _client.get("/program/999")
    assert r.status_code == 404, f"Expected 404, got {r.status_code}"


def test_program_activate():
    # a draft can be activated (audit5 web-L1 requires draft status)
    from shared.timeutil import today_in_tz
    with patch("web.queries.program.activate_program", return_value=None) as mock_activate, \
         patch("web.queries.dashboard.get_athlete_timezone", return_value="Pacific/Kiritimati"):
        with patch("web.queries.program.get_program", side_effect=[_program(status="draft"), _program(status="active")]):
            r = _client.post("/program/1/activate")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"
    # BUG-13: week 1 starts on activation, in the athlete's timezone
    assert mock_activate.call_args.args[1:] == (1, 1, today_in_tz("Pacific/Kiritimati"))


def test_program_abandon():
    with patch("web.queries.program.get_program", return_value=_program(status="active")):
        with patch("web.queries.program.abandon_program", return_value=None):
            r = _client.post("/program/1/abandon")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"


# ── Ownership checks (IDOR regression tests) ──────────────────────────────────

def test_program_detail_404_for_unowned():
    with patch("web.queries.program.get_program", return_value=_program(athlete_id=2)):
        r = _client.get("/program/1")
    assert r.status_code == 404, f"Expected 404, got {r.status_code}"


def test_redose_maxes_applies_the_fresh_preview_and_reloads():
    """FEAT-4: the route recomputes the preview, writes it, records it."""
    from redose import RowChange
    change = RowChange(id=9, week_number=3, day_number=1, exercise_name="Snatch", old_pct=80, new_pct=80,
                       old_sets=4, new_sets=4, old_kg=80.0, new_kg=84.0)
    found = {"maxes": {"changes": [change], "lines": [], "sessions": 1}, "adapt": None}
    with patch("web.queries.program.get_program", return_value=_program(status="active")), \
         patch("web.queries.adapt.preview", return_value=found), \
         patch("web.queries.adapt.apply_changes", return_value=1) as mock_apply, \
         patch("web.queries.adapt.record", return_value=None) as mock_record:
        r = _client.post("/program/1/redose-maxes")
    assert r.status_code == 200 and r.headers["HX-Redirect"] == "/program/1"
    assert mock_apply.call_args.args[1:] == (1, [change])
    assert mock_record.call_args.kwargs["adaptation"] is None


def test_adapt_409_when_not_active_or_nothing_to_change():
    """GEN-3: only the active program, and only while the logs still call for it."""
    with patch("web.queries.program.get_program", return_value=_program(status="completed")), \
         patch("web.queries.adapt.apply_changes") as mock_apply:
        assert _client.post("/program/1/adapt").status_code == 409
    with patch("web.queries.program.get_program", return_value=_program(status="active")), \
         patch("web.queries.adapt.apply_changes") as mock_apply:      # fixture preview: nothing
        assert _client.post("/program/1/adapt").status_code == 409
    assert not mock_apply.called


def _swap_row(**kw):
    row = {"id": 5, "exercise_name": "Power Snatch", "exercise_id": 3, "intensity_pct": 75,
           "intensity_reference": "snatch", "absolute_weight_kg": 75.0, "complex_id": None, "notes": None,
           "session_id": 9, "week_number": 2, "day_number": 1, "program_id": 1, "athlete_id": 1,
           "status": "active", "phase": "accumulation", "movement_family": "snatch", "logged": False}
    return {**row, **kw}


def test_exercise_swap_stays_in_the_offered_list():
    """FEAT-1: a swap must be one of the same-family options; it re-doses the row."""
    opts = ["Hang Snatch", "Snatch"]
    with patch("web.queries.session_edit.editable_exercise", return_value=_swap_row()), \
         patch("web.queries.session_edit.swap_options", return_value=opts), \
         patch("web.queries.adapt.effective_maxes", return_value={"snatch": 100.0}), \
         patch("web.queries.session_edit.apply_swap", return_value=None) as mock_swap:
        form = _client.get("/program/1/exercise/5/swap")
        bad = _client.post("/program/1/exercise/5/swap", data={"exercise_name": "Back Squat"})
        ok = _client.post("/program/1/exercise/5/swap", data={"exercise_name": "Hang Snatch"})
    assert form.status_code == 200 and "Hang Snatch" in form.text
    assert bad.status_code == 422
    assert ok.status_code == 200 and ok.headers["HX-Redirect"] == "/program/1"
    assert mock_swap.call_count == 1 and mock_swap.call_args.args[2] == "Hang Snatch"


def test_exercise_swap_refused_on_logged_or_finished_or_unowned():
    for row, code in ((_swap_row(logged=True), 409), (_swap_row(status="completed"), 409),
                      (_swap_row(athlete_id=2), 404), (None, 404)):
        with patch("web.queries.session_edit.editable_exercise", return_value=row), \
             patch("web.queries.session_edit.apply_swap") as mock_swap:
            r = _client.post("/program/1/exercise/5/swap", data={"exercise_name": "Snatch"})
        assert r.status_code == code and not mock_swap.called, (row, r.status_code)


def test_session_regenerate_submits_a_job_and_polls_to_the_program():
    sess = {"id": 9, "session_label": "Snatch", "athlete_id": 1, "status": "draft",
            "resumable_plan": True, "logged": False}
    with patch("web.queries.session_edit.editable_session", return_value=sess), \
         patch("web.jobs.submit_session_regeneration", return_value="job9") as submit:
        r = _client.post("/program/1/session/2/1/regenerate", data={"note": "  no jerks  "})
    assert r.status_code == 200 and "/regenerate/job9" in r.text
    assert submit.call_args.args[1:4] == (1, 2, 1) and submit.call_args.kwargs["note"] == "no jerks"
    with patch("web.jobs.get_job_status", return_value={"status": "done", "error": None}):
        done = _client.get("/program/1/session/2/1/regenerate/job9")
    assert done.headers["HX-Redirect"] == "/program/1"
    with patch("web.jobs.get_job_status", return_value={"status": "failed", "error": "No new version"}):
        failed = _client.get("/program/1/session/2/1/regenerate/job9")
    assert "No new version" in failed.text and "hx-trigger" not in failed.text


def test_session_regenerate_refused_without_a_plan_snapshot():
    sess = {"id": 9, "session_label": "Snatch", "athlete_id": 1, "status": "active",
            "resumable_plan": False, "logged": False}
    with patch("web.queries.session_edit.editable_session", return_value=sess), \
         patch("web.jobs.submit_session_regeneration") as submit:
        r = _client.post("/program/1/session/2/1/regenerate", data={"note": ""})
    assert r.status_code == 409 and not submit.called


def test_program_activate_404_for_unowned():
    with patch("web.queries.program.get_program", return_value=_program(athlete_id=2)):
        with patch("web.queries.program.activate_program", return_value=None) as mock_activate:
            r = _client.post("/program/1/activate")
    assert r.status_code == 404, f"Expected 404, got {r.status_code}"
    assert not mock_activate.called, "activate_program must not run for unowned program"


def test_program_complete_409_when_not_active():
    """audit5 web-L1: completing an already-completed program re-stamps
    updated_at and can win the previous-program pick (AGT-H2 class) — the
    endpoint must reject a non-active status."""
    with patch("web.queries.program.get_program", return_value=_program(status="completed")):
        with patch("web.queries.program.complete_program", return_value=None) as mock_complete:
            r = _client.post("/program/1/complete")
    assert r.status_code == 409, f"Expected 409, got {r.status_code}"
    assert not mock_complete.called, "complete must not run on a non-active program"


def test_program_activate_409_when_not_draft():
    with patch("web.queries.program.get_program", return_value=_program(status="completed")):
        with patch("web.queries.program.activate_program", return_value=None) as mock_activate:
            r = _client.post("/program/1/activate")
    assert r.status_code == 409, f"Expected 409, got {r.status_code}"
    assert not mock_activate.called, "activate must not run on a non-draft program"


def test_profile_update_invalid_level_422():
    """audit5 web-L7: an out-of-vocabulary enum value must 422, not 500 at asyncpg."""
    with patch("web.queries.profile.get_athlete", return_value=_full_athlete()), \
         patch("web.queries.profile.get_active_goal", return_value=None), \
         patch("web.queries.profile.update_profile", return_value=None) as mock_up:
        r = _client.post("/profile/update", data={"name": "T", "level": "wizard"})
    assert r.status_code == 422, f"Expected 422, got {r.status_code}"
    assert not mock_up.called


def test_program_complete_404_for_unowned():
    with patch("web.queries.program.get_program", return_value=_program(athlete_id=2)):
        with patch("web.queries.program.complete_program", return_value=None) as mock_complete:
            r = _client.post("/program/1/complete")
    assert r.status_code == 404, f"Expected 404, got {r.status_code}"
    assert not mock_complete.called, "complete_program must not run for unowned program"


def test_program_abandon_404_for_unowned():
    with patch("web.queries.program.get_program", return_value=_program(athlete_id=2)):
        with patch("web.queries.program.abandon_program", return_value=None) as mock_abandon:
            r = _client.post("/program/1/abandon")
    assert r.status_code == 404, f"Expected 404, got {r.status_code}"
    assert not mock_abandon.called, "abandon_program must not run for unowned program"


def test_program_delete_404_for_unowned():
    with patch("web.queries.program.get_program", return_value=_program(athlete_id=2)):
        with patch("web.queries.program.delete_program", return_value=None) as mock_delete:
            r = _client.delete("/program/1")
    assert r.status_code == 404, f"Expected 404, got {r.status_code}"
    assert not mock_delete.called, "delete_program must not run for unowned program"


def test_program_delete_owned_succeeds():
    with patch("web.queries.program.get_program", return_value=_program(athlete_id=1)):
        with patch("web.queries.program.delete_program", return_value=None) as mock_delete:
            r = _client.delete("/program/1")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"
    assert mock_delete.called, "delete_program should run for owned program"


def _delete_with_job(status_name, program_status="draft", job_id="jid"):
    """DELETE /program/1 with the athlete's in-flight guard naming a job in
    `status_name` (an arq JobStatus member name)."""
    from arq.jobs import JobStatus
    from web import jobs
    job = MagicMock()

    async def _status():
        return JobStatus[status_name]
    job.status = _status

    async def _inflight(athlete_id):
        return job_id
    with patch("web.queries.program.get_program", return_value=_program(status=program_status)), \
         patch("web.queries.program.delete_program", return_value=None) as mock_delete, \
         patch.object(jobs, "_arq_pool", MagicMock()), \
         patch.object(jobs, "get_inflight_job_id", _inflight), \
         patch("arq.jobs.Job", return_value=job):
        r = _client.delete("/program/1", headers={"HX-Request": "true"})
    return r, mock_delete


def test_program_delete_refuses_a_draft_while_its_generation_runs():
    """BUG-10: deleting the draft the worker is writing made its next session
    save hit the FK, after the session had been paid for."""
    for status in ("queued", "in_progress", "deferred"):
        r, mock_delete = _delete_with_job(status)
        assert r.status_code == 409, (status, r.status_code)
        assert not mock_delete.called
        assert "generation is running" in r.text
    # a finished job behind a stale guard doesn't block, nor does a non-draft
    r, mock_delete = _delete_with_job("complete")
    assert r.status_code == 200 and mock_delete.called
    r, mock_delete = _delete_with_job("in_progress", program_status="completed")
    assert r.status_code == 200 and mock_delete.called
    r, mock_delete = _delete_with_job("in_progress", job_id=None)
    assert r.status_code == 200 and mock_delete.called


def test_log_form_404_for_unowned_session():
    unowned = {**_session_detail(), "athlete_id": 2}
    with patch("web.queries.log_session.get_session_with_exercises", return_value=unowned):
        r = _client.get("/log/1")
    assert r.status_code == 404, f"Expected 404, got {r.status_code}"


def test_submit_session_log_404_for_unowned_session():
    unowned = {**_session_detail(), "athlete_id": 2}
    with patch("web.queries.log_session.get_session_with_exercises", return_value=unowned):
        with patch("web.queries.log_session.create_session_log", return_value=10) as mock_create:
            r = _client.post("/log/1", data={"overall_rpe": "7", "notes": ""})
    assert r.status_code == 404, f"Expected 404, got {r.status_code}"
    assert not mock_create.called, "create_session_log must not run for unowned session"


def test_delete_exercise_log_404_for_unowned_log():
    unowned_log = {**_log(), "athlete_id": 2}
    with patch("web.queries.log_session.get_log_by_id", return_value=unowned_log):
        with patch("web.queries.log_session.delete_exercise_log", return_value=None) as mock_delete:
            r = _client.delete("/log/10/exercise/5")
    assert r.status_code == 404, f"Expected 404, got {r.status_code}"
    assert not mock_delete.called, "delete_exercise_log must not run for unowned log"


def test_update_exercise_log_404_for_unowned_log():
    unowned_log = {**_log(), "athlete_id": 2}
    with patch("web.queries.log_session.get_log_by_id", return_value=unowned_log):
        with patch("web.queries.log_session.update_exercise_log", return_value=None) as mock_update:
            r = _client.post("/log/10/exercise/5", data={"weight_kg": "80"})
    assert r.status_code == 404, f"Expected 404, got {r.status_code}"
    assert not mock_update.called, "update_exercise_log must not run for unowned log"


# ── Session log ───────────────────────────────────────────────────────────────

def test_log_form_renders():
    with patch("web.queries.log_session.get_session_with_exercises", return_value=_session_detail()):
        with patch("web.queries.log_session.get_existing_log", return_value=None):
            with patch("web.routers.log_session.get_athlete_timezone", return_value="UTC"):
                r = _client.get("/log/1")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"
    assert b"Snatch Day" in r.content


def test_log_form_404_for_missing_session():
    with patch("web.queries.log_session.get_session_with_exercises", return_value=None):
        r = _client.get("/log/999")
    assert r.status_code == 404, f"Expected 404, got {r.status_code}"


def test_log_form_shows_existing_log():
    with patch("web.queries.log_session.get_session_with_exercises", return_value=_session_detail()):
        with patch("web.queries.log_session.get_existing_log", return_value=_log()):
            with patch("web.queries.log_session.get_logged_exercises", return_value=[_tle()]):
                with patch("web.routers.log_session.get_athlete_timezone", return_value="UTC"):
                    r = _client.get("/log/1")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"


def test_submit_session_log_creates_new_log():
    with patch("web.queries.log_session.get_session_with_exercises", return_value=_session_detail()):
        with patch("web.queries.log_session.get_existing_log", side_effect=[None, _log()]):
            with patch("web.queries.log_session.create_session_log", return_value=10):
                with patch("web.queries.log_session.get_logged_exercises", return_value=[]):
                    with patch("web.routers.log_session.get_athlete_timezone", return_value="UTC"):
                        r = _client.post("/log/1", data={"overall_rpe": "7", "notes": ""})
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"


def test_submit_session_log_updates_existing():
    with patch("web.queries.log_session.get_session_with_exercises", return_value=_session_detail()):
        with patch("web.queries.log_session.get_existing_log", side_effect=[_log(), _log()]):
            with patch("web.queries.log_session.update_session_log", return_value=None):
                with patch("web.queries.log_session.get_logged_exercises", return_value=[]):
                    with patch("web.routers.log_session.get_athlete_timezone", return_value="UTC"):
                        r = _client.post("/log/1", data={"overall_rpe": "8", "notes": ""})
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"


def test_delete_exercise_log():
    with patch("web.queries.log_session.delete_exercise_log", return_value=None):
        with patch("web.queries.log_session.get_log_by_id", return_value=_log()):
            with patch("web.queries.log_session.get_session_with_exercises", return_value=_session_detail()):
                with patch("web.queries.log_session.get_logged_exercises", return_value=[]):
                    r = _client.delete("/log/10/exercise/5")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"


def test_update_exercise_log():
    with patch("web.queries.log_session.update_exercise_log", return_value=None):
        with patch("web.queries.log_session.get_exercise_log_entry", return_value=_tle()):
            with patch("web.queries.log_session.get_log_by_id", return_value=_log()):
                with patch("web.queries.log_session.maybe_promote_max", return_value=None):
                    r = _client.post(
                        "/log/10/exercise/5",
                        data={"weight_kg": "80", "rpe": "7.5", "sets_completed": "3", "reps_per_set": "3,3,3"},
                    )
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"


# ── Maxes ─────────────────────────────────────────────────────────────────────

def _max_panel_patches(stack, tz="UTC"):
    """The max routes re-render Goal Progress + Lift Ratios out-of-band (QA-1)."""
    stack.enter_context(patch("web.queries.program.get_athlete_maxes", return_value=[]))
    stack.enter_context(patch("web.queries.dashboard.get_goal_progress", return_value=None))
    stack.enter_context(patch("web.queries.dashboard.get_lift_ratios", return_value=[]))
    stack.enter_context(patch("web.queries.dashboard.get_athlete_timezone", return_value=tz))


def test_update_max_success():
    from contextlib import ExitStack
    with ExitStack() as stack, patch("web.queries.program.upsert_athlete_max", return_value=(False, 80.0)):
        _max_panel_patches(stack)
        r = _client.post("/program/maxes/update", data={"exercise_name": "Snatch", "weight_kg": "85"})
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"
    assert 'id="goal-progress" hx-swap-oob="true"' in r.text and 'id="lift-ratios" hx-swap-oob="true"' in r.text


def test_update_max_in_pounds_converts_and_dates_in_the_athlete_timezone():
    """QA-1: 155 lb → 70.3 kg; the max is dated in the athlete's timezone."""
    from contextlib import ExitStack

    from shared.timeutil import today_in_tz
    with ExitStack() as stack, patch("web.queries.program.upsert_athlete_max", return_value=(True, 70.0)) as up:
        _max_panel_patches(stack, tz="Pacific/Kiritimati")
        r = _client.post("/program/maxes/update", data={"exercise_name": "Snatch", "weight_kg": "155", "unit": "lb"})
    assert r.status_code == 200
    _, _, name, kg, day = up.call_args.args
    assert (name, kg) == ("Snatch", 70.3)
    assert day == today_in_tz("Pacific/Kiritimati")
    assert "New PR — Snatch: 70.3" in r.text and 'value="lb" selected' in r.text


def test_update_max_rejects_an_implausible_value_without_saving():
    from contextlib import ExitStack
    with ExitStack() as stack, patch("web.queries.program.upsert_athlete_max") as up:
        _max_panel_patches(stack)
        r = _client.post("/program/maxes/update", data={"exercise_name": "Snatch", "weight_kg": "700"})
    assert r.status_code == 200 and "isn&#39;t plausible" in r.text
    assert not up.called


# ── CSV export formula injection (W-M2) ─────────────────────────────────────────

def test_csv_safe_neutralizes_and_preserves():
    """_csv_safe prefixes formula triggers on str cells but leaves numerics."""
    from web.routers.export import _csv_safe
    assert _csv_safe("=1+1") == "'=1+1"
    assert _csv_safe("+cmd") == "'+cmd"
    assert _csv_safe("-cmd") == "'-cmd"
    assert _csv_safe("@x") == "'@x"
    assert _csv_safe("\tx") == "'\tx"
    assert _csv_safe("normal note") == "normal note"
    assert _csv_safe("") == ""
    # numeric cells (e.g. a negative weight deviation) must stay numeric
    assert _csv_safe(-2.5) == -2.5
    assert _csv_safe(5) == 5


def test_export_log_csv_neutralizes_formula_injection():
    """W-M2: a malicious note in the training log is neutralized in the export
    so it can't execute as a formula when opened in Excel/Sheets."""
    malicious_row = {
        "log_date": "2026-01-01", "program_name": "Block",
        "week_number": 1, "day_number": 1, "session_label": "Day 1",
        "session_rpe": None, "duration_min": None, "bodyweight_kg": None,
        "sleep_quality": None, "stress_level": None,
        "session_notes": '=HYPERLINK("http://evil","x")',
        "exercise_name": "Snatch", "sets_completed": 3,
        "reps_per_set": [2, 2, 2], "weight_kg": 70.0,
        "prescribed_weight_kg": None, "weight_deviation_kg": -2.5,
        "exercise_rpe": None, "rpe_deviation": None, "make_rate": None,
        "technical_notes": "@SUM(1+1)",
    }
    with patch("web.routers.export.get_full_training_log", return_value=[malicious_row]):
        r = _client.get("/export/log.csv")
    assert r.status_code == 200, r.status_code
    body = r.text
    assert "'=HYPERLINK" in body, "session_notes formula not neutralized"
    assert "'@SUM(1+1)" in body, "technical_notes formula not neutralized"
    # negative numeric deviation must remain numeric (not quoted as text)
    assert "-2.5" in body and "'-2.5" not in body


# ── ARQ Redis DSN normalization (ENV1) ──────────────────────────────────────────

def test_resolve_redis_dsn_forces_ipv4_localhost():
    """ENV1: localhost DSNs are rewritten to 127.0.0.1 (Windows IPv6/ARQ 1s
    timeout), preserving scheme/userinfo/port/path; other hosts pass through."""
    from web.jobs import resolve_redis_dsn
    assert resolve_redis_dsn("") == "redis://127.0.0.1:6379"                 # blank → default
    assert resolve_redis_dsn("redis://localhost:6379") == "redis://127.0.0.1:6379"
    assert resolve_redis_dsn("redis://localhost") == "redis://127.0.0.1"
    assert resolve_redis_dsn("redis://:secret@localhost:6379") == "redis://:secret@127.0.0.1:6379"
    assert resolve_redis_dsn("redis://user:pw@localhost:6380/0") == "redis://user:pw@127.0.0.1:6380/0"
    # non-localhost hosts are untouched
    assert resolve_redis_dsn("redis://redis.prod:6379") == "redis://redis.prod:6379"
    assert resolve_redis_dsn("redis://10.0.0.5:6379") == "redis://10.0.0.5:6379"


# ── WEB-H2: /setup must render (form.getlist on a plain dict crashed Jinja) ────

def test_setup_page_get_renders():
    r = _client.get("/setup")
    assert r.status_code == 200, f"GET /setup returned {r.status_code}"


def test_setup_validation_error_rerenders_422():
    """POST /setup with missing fields must re-render the form (422), not 500."""
    r = _client.post("/setup", data={"username": "", "password": ""})
    assert r.status_code == 422, f"Expected 422 re-render, got {r.status_code}"


def test_setup_rerender_preserves_strength_limiters():
    """Multi-select limiter picks survive a validation-error re-render."""
    import re
    r = _client.post("/setup", data={
        "username": "", "password": "",
        "strength_limiters": ["squat_limited", "pull_limited"],
    })
    assert r.status_code == 422, f"Expected 422, got {r.status_code}"
    checked = re.findall(r'value="(squat_limited|pull_limited)"[^>]*checked', r.text)
    assert sorted(checked) == ["pull_limited", "squat_limited"], \
        f"re-render should keep both limiters checked, got {checked}"


# ── WEB-M1: admin pages must render with the app's custom filters ─────────────

_ADMIN_COOKIE = _make_session_cookie({"athlete_id": 1, "athlete_name": "Test", "is_admin": True})
_admin_client = TestClient(app, follow_redirects=True)
_admin_client.cookies.set("session", _ADMIN_COOKIE)


def _admin_in_db():
    """`is_admin` counts from the database, not the cookie (SEC-1)."""
    return patch("web.auth.load_account", return_value={"session_version": 0, "is_admin": True})


def _job_row():
    from datetime import datetime
    return {
        "program_id": 1, "athlete_name": "Test", "phase": "accumulation",
        "program_status": "draft", "successful_sessions": 4, "failed_sessions": 0,
        "total_cost_usd": 0.5, "duration_seconds": 60,
        "started_at": datetime(2026, 1, 1, 10, 0), "last_error": None,
    }


def test_admin_jobs_page_renders():
    with patch("web.routers.admin.get_recent_jobs", return_value=[_job_row()]), _admin_in_db():
        r = _admin_client.get("/admin/jobs")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"
    assert b"Accumulation</span>" in r.content                                  # the shared badge (UX-65)


def test_admin_job_detail_null_cost_renders():
    """WEB-M1 (filters) + WEB-L8 (footer sum over a NULL cost row)."""
    rows = [
        {"week_number": 1, "day_number": 1, "attempt_number": 1, "status": "failed",
         "model": None, "input_tokens": None, "output_tokens": None,
         "estimated_cost_usd": None, "error_message": "boom", "validation_errors": None},
        {"week_number": 1, "day_number": 1, "attempt_number": 2, "status": "success",
         "model": "m", "input_tokens": 10, "output_tokens": 5,
         "estimated_cost_usd": 0.01, "error_message": None, "validation_errors": None},
    ]
    with patch("web.routers.admin.get_job_detail", return_value=rows), _admin_in_db():
        r = _admin_client.get("/admin/jobs/1")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"
    assert b"$0.0100" in r.content


def test_admin_jobs_403_for_non_admin():
    r = _client.get("/admin/jobs")
    assert r.status_code == 403, f"Expected 403, got {r.status_code}"


# ── WEB-M3: profile must use setup's canonical option vocabularies ────────────

def _full_athlete():
    return {
        "id": 1, "name": "Test", "email": None, "username": "test",
        "level": "intermediate", "biological_sex": None, "bodyweight_kg": 80.0,
        "height_cm": None, "date_of_birth": None, "weight_class": None,
        "training_age_years": 2.0, "sessions_per_week": 4,
        "session_duration_minutes": 90, "available_equipment": ["barbell"],
        "technical_faults": ["bar_crashing"], "injuries": None, "notes": None,
        "lift_emphasis": "balanced", "strength_limiters": [],
        "competition_experience": "none", "timezone": "UTC",
    }


def test_profile_renders_canonical_fault_options():
    with patch("web.queries.profile.get_athlete", return_value=_full_athlete()), \
         patch("web.queries.profile.get_active_goal", return_value=None):
        r = _client.get("/profile")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"
    assert b'value="bar_crashing"' in r.content, \
        "profile must render setup's canonical fault slugs"
    assert b'value="soft_catch"' not in r.content, \
        "divergent profile-only fault slugs must be gone"
    assert b'value="jerk_blocks"' in r.content, \
        "profile must render setup's canonical equipment slugs"
    assert b'value="jerk_rack"' not in r.content


# ── WEB-M4: _safe_back open-redirect bypasses ────────────────────────────────

def test_safe_back_rejects_protocol_relative_urls():
    from web.routers.history import _safe_back
    assert _safe_back("//evil.com") == "/"
    assert _safe_back("/\\evil.com") == "/"
    assert _safe_back("http://evil.com") == "/"
    assert _safe_back("/program/1") == "/program/1"
    assert _safe_back("/") == "/"


def test_safe_back_rejects_control_char_smuggling():
    """audit2-M2: browsers strip TAB/LF/CR before URL parsing, so '/\\t/evil.com'
    becomes '//evil.com' client-side — the check must reject control chars."""
    from web.routers.history import _safe_back
    assert _safe_back("/\t/evil.com") == "/"
    assert _safe_back("/\n/evil.com") == "/"
    assert _safe_back("/\r/evil.com") == "/"
    assert _safe_back("/pro\tgram/1") == "/"


# ── audit2-M1: max promotion must not bypass the parse_float guard ───────────

def test_exercise_log_nan_weight_never_promotes():
    """WEB-L4 guarded the stored row, but the promotion branch re-parsed the
    raw form value with bare float() — nan is truthy and beats any stored max,
    poisoning athlete_maxes (audit2-M1). It now reads the stored weight, which
    is 0 for nan (end to end in test_log_page.py)."""
    with patch("web.queries.log_session.get_log_by_id", return_value=_log()), \
         patch("web.queries.log_session.create_exercise_log", return_value=5), \
         patch("web.queries.log_session.maybe_promote_max", return_value=None) as mock_promote, \
         patch("web.queries.log_session.get_session_with_exercises", return_value=_session_detail()), \
         patch("web.queries.log_session.get_logged_exercises", return_value=[]), \
         patch("web.queries.log_session.get_exercise_log_entry", return_value={**_tle(), "weight_kg": 0.0}):
        r = _client.post("/log/10/exercise", data={
            "exercise_name": "Snatch", "session_exercise_id": "1",
            "weight_kg": "nan", "sets_completed": "1", "reps_per_set": "1",
        })
    assert r.status_code == 200, r.status_code
    assert not mock_promote.called, "nan weight must never reach maybe_promote_max (audit2-M1)"


def test_exercise_log_promotes_with_the_log_date_and_stored_make_rate():
    """BUG-12: the promotion was dated with the server's today and ignored the
    make rate; it now gets the log's own date and the stored (bounded) rate."""
    from datetime import date
    from decimal import Decimal
    tle = {**_tle(), "make_rate": Decimal("0.00"), "weight_kg": Decimal("105.0")}
    with patch("web.queries.log_session.get_log_by_id", return_value=_log()), \
         patch("web.queries.log_session.create_exercise_log", return_value=5), \
         patch("web.queries.log_session.maybe_promote_max", return_value=None) as mock_promote, \
         patch("web.queries.log_session.get_session_with_exercises", return_value=_session_detail()), \
         patch("web.queries.log_session.get_logged_exercises", return_value=[]), \
         patch("web.queries.log_session.get_exercise_log_entry", return_value=tle):
        r = _client.post("/log/10/exercise", data={
            "exercise_name": "Snatch", "session_exercise_id": "1",
            "weight_kg": "105", "sets_completed": "1", "reps_per_set": "1", "make_rate": "0",
        })
    assert r.status_code == 200, r.status_code
    args, kwargs = mock_promote.call_args
    assert args[3] == 105.0 and args[4] == date(2026, 1, 1)
    assert kwargs["make_rate"] == 0.0

    with patch("web.queries.log_session.get_log_by_id", return_value=_log()), \
         patch("web.queries.log_session.update_exercise_log", return_value=None), \
         patch("web.queries.log_session.maybe_promote_max", return_value=None) as mock_promote, \
         patch("web.queries.log_session.get_exercise_log_entry", return_value=_tle()):
        r = _client.post("/log/10/exercise/5", data={"weight_kg": "106"})
    assert r.status_code == 200
    args, kwargs = mock_promote.call_args
    assert args[4] == date(2026, 1, 1) and kwargs["make_rate"] == 0.9


def test_update_exercise_log_inf_weight_never_promotes():
    with patch("web.queries.log_session.get_log_by_id", return_value=_log()), \
         patch("web.queries.log_session.update_exercise_log", return_value=None), \
         patch("web.queries.log_session.maybe_promote_max", return_value=None) as mock_promote, \
         patch("web.queries.log_session.get_exercise_log_entry", return_value={**_tle(), "weight_kg": 0.0}):
        r = _client.post("/log/10/exercise/5", data={"weight_kg": "inf"})
    assert r.status_code == 200, r.status_code
    assert not mock_promote.called, "inf weight must never reach maybe_promote_max (audit2-M1)"


# ── audit2-L4: profile error re-render must keep the submitted input ─────────

def test_profile_error_rerender_preserves_submitted_values():
    """audit2-L4 + audit3-H1: the form always submits date_of_birth (pre-filled),
    and the template calls .isoformat() on it — the re-render must not 500 on
    the raw form string."""
    with patch("web.queries.profile.get_athlete", return_value=_full_athlete()), \
         patch("web.queries.profile.get_active_goal", return_value=None), \
         patch("web.queries.profile.update_profile", return_value=None):
        r = _client.post("/profile/update", data={
            "name": "Edited Name Not Saved Yet",
            "level": "advanced",
            "date_of_birth": "1990-05-01",  # audit3-H1: this crashed the re-render
            "bodyweight_kg": "82.5",
            "timezone": "Mars/Olympus",  # forces the 422 re-render
        })
    assert r.status_code == 422, f"Expected 422 re-render, got {r.status_code}"
    assert b"Edited Name Not Saved Yet" in r.content, \
        "a bad timezone must not wipe the user's other edits (audit2-L4)"
    assert b"1990-05-01" in r.content, "submitted DOB must survive the re-render"


# ── WEB-M7: >72-byte passwords must not 500 (bcrypt 5.x raises) ──────────────

def test_verify_password_over_72_bytes_returns_false():
    from web.auth import hash_password, verify_password
    h = hash_password("short-enough")
    assert verify_password("a" * 73, h) is False


def test_login_long_password_401_not_500():
    import bcrypt
    hashed = bcrypt.hashpw(b"secret12", bcrypt.gensalt()).decode()
    mock_athlete = {"id": 1, "name": "T", "password_hash": hashed, "is_admin": False}
    with patch("web.routers.auth.async_fetch_one", return_value=mock_athlete):
        r = _unauthed.post("/login", data={"username": "u", "password": "a" * 100})
    assert r.status_code == 401, f"Expected 401, got {r.status_code}"


def test_setup_long_password_422_with_message():
    with patch("web.queries.setup.username_taken", return_value=False):
        r = _client.post("/setup", data={
            "username": "newuser", "password": "a" * 80, "confirm_password": "a" * 80,
            "name": "N", "level": "beginner",
        })
    assert r.status_code == 422, f"Expected 422, got {r.status_code}"
    assert b"72" in r.content, "error message should mention the 72-byte limit"


def test_profile_password_change_long_new_password_no_500():
    import bcrypt
    hashed = bcrypt.hashpw(b"currentpw", bcrypt.gensalt()).decode()
    with patch("web.queries.profile.get_athlete", return_value=_full_athlete()), \
         patch("web.queries.profile.get_active_goal", return_value=None), \
         patch("web.routers.profile.async_fetch_one", return_value={"password_hash": hashed}):
        r = _client.post("/profile/password", data={
            "current_password": "currentpw",
            "new_password": "a" * 80, "confirm_password": "a" * 80,
        })
    assert r.status_code < 500, f"Expected non-500, got {r.status_code}"
    assert b"72" in r.content, "error message should mention the 72-byte limit"


# ── WEB-L1: timezone must be validated at save time ───────────────────────────

def test_profile_update_rejects_unknown_timezone():
    with patch("web.queries.profile.get_athlete", return_value=_full_athlete()), \
         patch("web.queries.profile.get_active_goal", return_value=None), \
         patch("web.queries.profile.update_profile", return_value=None) as mock_up:
        r = _client.post("/profile/update", data={
            "name": "T", "level": "intermediate", "timezone": "Mars/Olympus",
        })
    assert r.status_code == 422, f"Expected 422, got {r.status_code}"
    assert not mock_up.called, "a typo'd timezone must not be saved (WEB-L1)"


# ── WEB-L2: duplicate generation submits get a 409 fragment ───────────────────

def test_generate_run_conflict_when_inflight():
    import web.jobs as _jobs
    with patch("web.jobs.submit_generation", side_effect=_jobs.GenerationInFlightError("busy")):
        r = _client.post("/generate/run", data={})
    assert r.status_code == 409, f"Expected 409, got {r.status_code}"


# ── WEB-L5: cross-origin state-changing requests are rejected ─────────────────

def test_cross_origin_post_rejected():
    r = _unauthed.post("/login", data={"username": "u", "password": "pppppppp"},
                       headers={"Origin": "http://evil.example"})
    assert r.status_code == 403, f"Expected 403, got {r.status_code}"


def test_same_origin_post_allowed():
    with patch("web.routers.auth.async_fetch_one", return_value=None):
        r = _unauthed.post("/login", data={"username": "u", "password": "pppppppp"},
                           headers={"Origin": "http://testserver"})
    assert r.status_code == 401, f"Expected 401 (login path), got {r.status_code}"


# ── WEB-L6: chunked bodies must respect the 64 KB cap ─────────────────────────

def test_chunked_body_over_cap_rejected():
    def gen():
        for _ in range(200):  # 200 KB, no Content-Length
            yield b"x" * 1024

    r = _unauthed.post("/login", content=gen(),
                       headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 413, f"Expected 413, got {r.status_code}"


# ── WEB-L7: unknown usernames must still burn a bcrypt verify ─────────────────

def test_login_unknown_user_still_runs_bcrypt():
    with patch("web.routers.auth.async_fetch_one", return_value=None), \
         patch("web.routers.auth.verify_password", return_value=False) as vp:
        r = _unauthed.post("/login", data={"username": "ghost", "password": "x" * 10})
    assert r.status_code == 401
    assert vp.called, "dummy verify must run for unknown users (WEB-L7 timing oracle)"


# ── WEB-L10: enum columns must 422, not 500 at asyncpg ───────────────────────

def test_profile_goals_rejects_unknown_goal():
    with patch("web.queries.profile.get_athlete", return_value=_full_athlete()), \
         patch("web.queries.profile.get_active_goal", return_value=None), \
         patch("web.queries.profile.upsert_goal", return_value=None) as mock_upsert:
        r = _client.post("/profile/goals", data={"goal": "mars_colonization"})
    assert r.status_code == 422, f"Expected 422, got {r.status_code}"
    assert not mock_upsert.called, "an invalid goal must never reach the enum column"


def test_profile_goals_accepts_full_db_vocabulary():
    """The profile select used to offer 3 of the 6 enum values, so saving the
    goal form silently downgraded a work_capacity/pr_attempt goal."""
    with patch("web.queries.profile.get_athlete", return_value=_full_athlete()), \
         patch("web.queries.profile.get_active_goal", return_value=None), \
         patch("web.queries.profile.upsert_goal", return_value=None) as mock_upsert:
        r = _client.post("/profile/goals", data={"goal": "work_capacity"})
    assert r.status_code == 200, f"Expected 200 after redirect, got {r.status_code}"
    assert mock_upsert.called


def test_profile_renders_all_goal_options():
    with patch("web.queries.profile.get_athlete", return_value=_full_athlete()), \
         patch("web.queries.profile.get_active_goal", return_value=None):
        r = _client.get("/profile")
    for value in ("general_strength", "competition_prep", "technique_focus",
                  "pr_attempt", "work_capacity", "return_to_sport"):
        assert f'value="{value}"'.encode() in r.content, \
            f"profile goal select is missing DB enum value {value}"


def _setup_form(**overrides):
    base = {
        "username": "newguy", "password": "pppppppp", "confirm_password": "pppppppp",
        "name": "New Guy", "level": "intermediate",
    }
    return {**base, **overrides}


def test_setup_rejects_unknown_goal_type():
    with patch("web.queries.setup.username_taken", return_value=False), \
         patch("web.queries.setup.create_athlete", return_value=1) as mock_create:
        r = _client.post("/setup", data=_setup_form(goal_type="world_domination"))
    assert r.status_code == 422, f"Expected 422, got {r.status_code}"
    assert not mock_create.called, "no athlete should be created on a bad goal"


def test_setup_rejects_unknown_biological_sex():
    with patch("web.queries.setup.username_taken", return_value=False), \
         patch("web.queries.setup.create_athlete", return_value=1) as mock_create:
        r = _client.post("/setup", data=_setup_form(biological_sex="helicopter"))
    assert r.status_code == 422, f"Expected 422, got {r.status_code}"
    assert not mock_create.called


def _session_of(response) -> dict:
    """Decode the signed Starlette session cookie a response sets."""
    from itsdangerous import TimestampSigner
    raw = response.cookies.get("session")
    return json.loads(base64.b64decode(TimestampSigner(get_settings().secret_key).unsign(raw)))


def test_setup_starts_a_fresh_session():
    """BUG-22: an admin creating an account while logged in handed it is_admin —
    /setup set athlete_id / athlete_name over the old session without clearing it."""
    client = TestClient(app, follow_redirects=False)
    client.cookies.set("session", _make_session_cookie(
        {"athlete_id": 1, "athlete_name": "Admin", "is_admin": True, "acting_athlete_id": 3}))
    with patch("web.queries.setup.username_taken", return_value=False), \
         patch("web.queries.setup.create_athlete", return_value=42), \
         patch("web.queries.setup.create_maxes", return_value=None), \
         patch("web.queries.setup.create_goal", return_value=None):
        r = client.post("/setup", data=_setup_form())
    assert r.status_code == 303, r.status_code
    assert _session_of(r) == {"athlete_id": 42, "athlete_name": "New Guy"}


def test_setup_and_profile_check_the_unconstrained_fields():
    """BUG-22: lift_emphasis / competition_experience / weight_class are VARCHAR
    columns and training_age_years NUMERIC(4,1) — the form's options and max
    were client-side only."""
    bad = ({"lift_emphasis": "all_snatch"}, {"competition_experience": "olympic_gold"},
           {"weight_class": "x" * 30}, {"training_age_years": "500"})
    for fields in bad:
        with patch("web.queries.setup.username_taken", return_value=False), \
             patch("web.queries.setup.create_athlete", return_value=1) as mock_create:
            r = _client.post("/setup", data=_setup_form(**fields))
        assert r.status_code == 422 and not mock_create.called, fields
        with patch("web.queries.profile.get_athlete", return_value=_full_athlete()), \
             patch("web.queries.profile.get_active_goal", return_value=None), \
             patch("web.queries.profile.update_profile", return_value=None) as mock_up:
            r = _client.post("/profile/update", data={"name": "T", "level": "intermediate", **fields})
        assert r.status_code == 422 and not mock_up.called, fields

    captured = {}

    async def _update(conn, athlete_id, data):
        captured.update(data)
    with patch("web.queries.profile.update_profile", side_effect=_update), \
         patch("web.queries.profile.get_athlete", return_value=_full_athlete()), \
         patch("web.queries.profile.get_active_goal", return_value=None):
        r = _client.post("/profile/update", data={
            "name": "T", "level": "intermediate", "lift_emphasis": "cj_biased",
            "competition_experience": "national", "weight_class": "+109", "training_age_years": "6.5",
            "technical_faults": ["slow_turnover", "made_up_fault", "slow_turnover"],
            "strength_limiters": ["squat_limited", "bogus"],
            "available_equipment": ["blocks", "spaceship"],
        })
    assert r.status_code == 200, r.status_code          # redirected to the profile page
    assert captured["technical_faults"] == ["slow_turnover"]
    assert captured["strength_limiters"] == ["squat_limited"]
    assert captured["available_equipment"] == ["blocks"]
    assert (captured["lift_emphasis"], captured["weight_class"]) == ("cj_biased", "+109")


# ── WEB-M9: a Redis outage must not 500 every rate-limited route ──────────────

def test_limiter_serves_requests_when_redis_is_down():
    """slowapi/redis connect lazily, so the try/except around the Limiter
    constructor never fires — with REDIS_URL set and Redis down, the first
    request to any limited route (login included) raised ConnectionError → 500.
    The limiter must degrade to in-memory counters and still enforce limits."""
    import redis
    from fastapi import FastAPI, Request
    from slowapi import _rate_limit_exceeded_handler
    from slowapi.errors import RateLimitExceeded
    from web.deps import _init_limiter

    dead = MagicMock()
    dead.redis_url = "redis://127.0.0.1:6399"  # nothing is listening here
    with patch("web.deps.get_settings", return_value=dead):
        lim = _init_limiter()

    # Refuse the socket at once: a real connect to a closed Windows port waits
    # out redis-py's retries, which made this test take ~6 s (CLEAN-11).
    def _refused(*_a, **_k):
        raise redis.exceptions.ConnectionError("Connection refused (mocked)")

    probe = FastAPI()
    probe.state.limiter = lim
    probe.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

    @probe.get("/probe")
    @lim.limit("2/minute")
    async def _probe(request: Request):
        return {"ok": True}

    client = TestClient(probe)
    with patch("redis.connection.AbstractConnection.connect", _refused):
        codes = [client.get("/probe").status_code for _ in range(3)]
    assert codes[:2] == [200, 200], f"Redis outage must not break the route, got {codes}"
    assert codes[2] == 429, f"limits must still be enforced in memory, got {codes}"


# ── FE-H1: completing a program must not emit a second #status-badge ──────────

def _outcome(**overrides):
    from models import ProgramOutcome
    base = {
        "program_id": 1, "athlete_id": 1, "maxes_delta": {"Snatch": 2.5},
        "sessions_prescribed": 24, "sessions_completed": 20, "adherence_pct": 83.0,
        "avg_rpe_deviation": 0.4, "avg_make_rate": 0.82,
        "make_rate_by_lift": {"snatch": 0.8}, "phase_verdict": {},
        "avg_weekly_reps": 200.0, "rpe_trend": "stable", "make_rate_trend": "stable",
        "athlete_feedback": None,
    }
    return ProgramOutcome(**{**base, **overrides})


def test_complete_emits_single_oob_status_badge():
    """The header badge said 'active' while the swapped fragment said
    'completed', with both carrying id="status-badge"."""
    with patch("web.queries.program.get_program", return_value=_program(status="active")):
        with patch("web.queries.program.complete_program", return_value=_outcome()):
            r = _client.post("/program/1/complete")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"
    body = r.text
    n_badges = body.count('id="status-badge"')
    assert n_badges == 1, f"expected exactly one #status-badge, got {n_badges}"
    assert 'hx-swap-oob="true"' in body, "the badge must be swapped out-of-band into the header"
    assert ">Completed</span>" in body


def test_complete_with_no_make_rate_logged_renders_not_logged():
    """DOG-2h: a block with no make rate logged stores None — the complete
    endpoint's log line and the outcome card must not format it as a number."""
    from feedback import _compute_phase_verdict
    verdict = _compute_phase_verdict("accumulation", 83.0, None, 0.4)
    with patch("web.queries.program.get_program", return_value=_program(status="active")):
        with patch("web.queries.program.complete_program",
                   return_value=_outcome(avg_make_rate=None, make_rate_by_lift={}, phase_verdict=verdict)):
            r = _client.post("/program/1/complete")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"
    assert "Program Outcome" in r.text and "not logged" in r.text
    assert "↑ Advanced" in r.text                      # the missing make rate did not hold the phase


def test_an_outcome_without_rpe_reads_not_logged_everywhere():
    """A null RPE average is "not logged" on the outcome card, the program list
    and the re-dose card, never "+0.00" or "on target"."""
    from types import SimpleNamespace

    from feedback import _compute_phase_verdict
    from redose import Adaptation
    from web.app import templates
    verdict = _compute_phase_verdict("accumulation", 83.0, 0.82, None)
    with patch("web.queries.program.get_program", return_value=_program(status="active")), \
         patch("web.queries.program.complete_program",
               return_value=_outcome(avg_rpe_deviation=None, phase_verdict=verdict)):
        r = _client.post("/program/1/complete")
    assert r.status_code == 200
    card = " ".join(r.text.split())
    assert '<p class="text-xs text-ink-faint">not logged</p>' in card and "actual − target" not in card
    assert "↑ Advanced" in card and "+0.00" not in card

    done = _program(status="completed", outcome_summary=_stored_outcome(avg_rpe_deviation=None))
    with patch("web.queries.program.get_all_programs", return_value=[done]):
        listed = _client.get("/program").text
    assert "RPE not logged" in listed and "RPE vs target" not in listed

    def redose_card(rpe):
        cut = Adaptation(-3.0, 0.0, ["Intensity ceiling -3.0% (low make rate)"], 4, rpe, 0.5)
        html = templates.get_template("partials/redose_cards.html").render(
            program=SimpleNamespace(id=1), redose={"maxes": None, "adapt": {
                "adaptation": cut, "sessions": 2, "lines": [], "changes": []}})
        return " ".join(html.split())
    assert "RPE not logged, make rate 50%." in redose_card(None)
    assert "RPE +0.0 against target, make rate 50%." in redose_card(0.0)


def test_complete_response_keeps_export_controls_alive():
    """FE-H2: the complete response used to replace #program-actions wholesale,
    taking the Export CSV / Export PDF controls with it. It must now fill
    #outcome-area and leave the actions region to the page."""
    with patch("web.queries.program.get_program", return_value=_program(status="active")):
        with patch("web.queries.program.complete_program", return_value=_outcome()):
            r = _client.post("/program/1/complete")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"
    assert "Program Outcome" in r.text
    assert "Export CSV" in r.text, "the export controls must survive completion"


def test_program_detail_has_outcome_area_target():
    with patch("web.queries.program.get_program", return_value=_program()):
        with patch("web.queries.program.get_program_weeks", return_value=_week_data()):
            with patch("web.queries.program.get_program_volume_by_week", return_value=[]), \
                 patch("web.queries.dashboard.get_athlete_timezone", return_value="UTC"):
                r = _client.get("/program/1")
    assert r.status_code == 200
    assert 'id="outcome-area"' in r.text, "complete's hx-target must exist in the page"
    assert 'hx-target="#outcome-area"' in r.text
    assert "Export CSV" in r.text


def test_program_detail_header_badge_is_not_oob():
    """The full page renders the badge in place — an hx-swap-oob attribute
    there would make htmx relocate it on any later swap."""
    with patch("web.queries.program.get_program", return_value=_program()):
        with patch("web.queries.program.get_program_weeks", return_value=_week_data()):
            with patch("web.queries.program.get_program_volume_by_week", return_value=[]), \
                 patch("web.queries.dashboard.get_athlete_timezone", return_value="UTC"):
                r = _client.get("/program/1")
    assert r.status_code == 200
    assert 'id="status-badge"' in r.text
    assert "hx-swap-oob" not in r.text


# ── FE-L6: Logout must not render for anonymous visitors ──────────────────────

def _render_base(session):
    """Render base.html directly — every route behind it requires auth, so an
    anonymous render can't be reached through the app."""
    from types import SimpleNamespace

    from web.app import templates
    return templates.get_template("base.html").render(
        request=SimpleNamespace(session=session)
    )


def test_logout_hidden_without_a_session():
    html = _render_base({})
    assert "/logout" not in html, \
        "the Logout form rendered unconditionally — latent today, wrong the first " \
        "time a semi-public page extends base"
    assert "/profile" not in html


def test_logout_shown_for_a_logged_in_athlete():
    html = _render_base({"athlete_id": 1, "athlete_name": "Test"})
    assert html.count('action="/logout"') == 2, "desktop and mobile nav both have one"
    assert "Test" in html, "the profile link shows the athlete name"


def test_nav_marks_the_section_being_viewed():
    """UX-20: once per nav (desktop, mobile); a sub-page marks its section, not the dashboard."""
    import re
    with patch("web.queries.program.get_all_programs", return_value=[]):
        listing = _client.get("/program").text
    with patch("web.queries.program.get_program", return_value=_program()), \
         patch("web.queries.program.get_program_weeks", return_value=_week_data()), \
         patch("web.queries.program.get_program_volume_by_week", return_value=[]):
        detail = _client.get("/program/1").text
    for page in (listing, detail):
        assert re.findall(r'<a href="([^"]+)" aria-current="page"', page) == ["/program", "/program"]
        assert 'href="#main"' in page and '<main id="main"' in page


def test_nav_links_still_render_for_anonymous():
    """Only the identity controls are guarded; the nav itself is unchanged."""
    html = _render_base({})
    assert "Dashboard" in html and "Programs" in html and "Generate" in html


# ── FE-L2 / FE-L3: local assets must all be served ────────────────────────────

def test_compiled_css_is_served_with_the_palette_in_it():
    r = _unauthed.get("/static/tailwind.css")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"
    assert "text/css" in r.headers.get("content-type", "")
    # Tailwind emits colours as space-separated rgb triplets for opacity support:
    # paper #FDFBF8 and navy #1C2B3A.
    assert "253 251 248" in r.text, "the paper surface must reach the browser"
    assert "28 43 58" in r.text, "the navy must reach the browser"


def test_theme_css_is_gone():
    """Its two component classes moved into the Tailwind build so they can use
    theme(); a stale link would 404 and take the busy-state CSS with it."""
    r = _unauthed.get("/static/theme.css")
    assert r.status_code == 404, f"expected theme.css to be removed, got {r.status_code}"
    tpl_dir = Path(__file__).parent.parent / "web" / "templates"
    stale = [p.name for p in tpl_dir.rglob("*.html") if "theme.css" in p.read_text(encoding="utf-8")]
    assert not stale, f"templates still link the deleted theme.css: {stale}"


def test_every_local_asset_a_template_references_exists():
    """The whole point of vendoring is that no page depends on a third party, so
    a typo'd /static path would be a silently broken page instead of a fallback."""
    import re
    tpl_dir = Path(__file__).parent.parent / "web" / "templates"
    refs = set()
    for tpl in tpl_dir.rglob("*.html"):
        text = tpl.read_text(encoding="utf-8")
        refs |= set(re.findall(r'(?:href|src)="(/static/[^"{]+)"', text))
        refs |= {f"/static/{name}" for name in re.findall(r"static_url\('([^']+)'\)", text)}
    assert refs, "expected the templates to reference local assets"
    for path in sorted(refs):
        r = _unauthed.get(path)
        assert r.status_code == 200, f"{path} is referenced but not served ({r.status_code})"


def test_no_page_loads_a_third_party_asset():
    """cdn.tailwindcss.com (a dev-only in-browser compiler), unpkg, jsdelivr and
    Google Fonts each broke or degraded every page when unreachable."""
    import re
    tpl_dir = Path(__file__).parent.parent / "web" / "templates"
    offenders = {}
    for tpl in tpl_dir.rglob("*.html"):
        external = re.findall(r'(?:href|src)="(https?://[^"]+)"', tpl.read_text(encoding="utf-8"))
        if external:
            offenders[tpl.name] = external
    assert not offenders, f"templates still load remote assets: {offenders}"


def test_compiled_css_covers_the_classes_templates_use():
    """The Play CDN generated utilities on the fly; a compiled build only
    contains what the content globs found, so a class in a file Tailwind isn't
    scanning would silently have no styles."""
    css = (Path(__file__).parent.parent / "web" / "static" / "tailwind.css").read_text(encoding="utf-8")
    # One representative of each variant kind the templates rely on.
    for cls in (r"print\:hidden", r"print\:table-cell", r"sm\:group-hover\:opacity-100",
                r"sm\:focus\:opacity-100", r"hover\:bg-red-500", r"sm\:table-cell",
                "animate-spin", "divide-line-faint"):
        assert cls in css, f"compiled tailwind.css is missing {cls}"
    # An arbitrary value Tailwind has to normalise: calc(100%-2rem) is invalid CSS
    # without spaces around the operator.
    assert "calc(100% - 2rem)" in css


# ── FE-M9: rendered pages must have unique, resolvable field ids ──────────────

def _check_label_targets(html, page):
    import re
    from collections import Counter
    ids = re.findall(r'<(?:input|select|textarea)\b[^>]*\bid="([^"]+)"', html)
    dupes = {i: n for i, n in Counter(ids).items() if n > 1}
    assert not dupes, f"{page} renders duplicate field ids: {dupes}"
    dangling = [f for f in re.findall(r'<label\b[^>]*\bfor="([^"]+)"', html) if f not in ids]
    assert not dangling, f"{page} has label for= values matching no field: {dangling}"


def test_profile_page_label_targets_resolve():
    _check_label_targets(_render_profile(), "/profile")


def test_setup_page_label_targets_resolve():
    _check_label_targets(_render_setup(), "/setup")


def test_log_page_label_targets_resolve_with_repeated_rows():
    """Two logged exercises plus the add-exercise form share field names, so the
    per-row ids have to keep them apart."""
    two_rows = [_tle(), {**_tle(), "id": 6, "exercise_name": "Clean"}]
    with patch("web.queries.log_session.get_session_with_exercises", return_value=_session_detail()), \
         patch("web.queries.log_session.get_existing_log", return_value=_log()), \
         patch("web.queries.log_session.get_logged_exercises", return_value=two_rows), \
         patch("web.routers.log_session.get_athlete_timezone", return_value="UTC"):
        r = _client.get("/log/1")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"
    _check_label_targets(r.text, "/log/1")


# ── FE-M7: setup and profile must not drift ───────────────────────────────────

def _render_setup():
    r = _client.get("/setup")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"
    return r.text


def _render_profile():
    with patch("web.queries.profile.get_athlete", return_value=_full_athlete()), \
         patch("web.queries.profile.get_active_goal", return_value=None):
        r = _client.get("/profile")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"
    return r.text


def test_both_forms_use_the_weight_class_select():
    """Setup was a free-text box whose placeholder taught the wrong format
    ("102+" rather than the "+109" the profile select actually stores)."""
    for name, html in (("setup", _render_setup()), ("profile", _render_profile())):
        assert 'name="weight_class" id="weight_class"' in html, f"{name} is not using the shared select"
        assert 'placeholder="e.g. 89, 96, 102+"' not in html, f"{name} still has the wrong-format hint"
        assert 'data-sex="male"' in html and 'data-sex="female"' in html, \
            f"{name} must render both class sets so the filter can switch them"


def test_weight_class_options_switch_without_a_reload():
    """Profile rendered options from the *saved* biological_sex, so changing the
    select did nothing until save + reload."""
    html = _render_profile()
    assert 'id="biological_sex"' in html, "the filter script keys off this id"
    assert "sexSelect.addEventListener('change', applySex)" in html


def test_form_bounds_come_from_one_source():
    """Bodyweight max was 250 in setup and 300 in profile; height step 0.1 vs
    0.5; duration max 240 vs 300; training age 40 vs 50."""
    from web.options import FIELD_BOUNDS
    setup_html, profile_html = _render_setup(), _render_profile()
    for field, b in FIELD_BOUNDS.items():
        attrs = f'min="{b["min"]}" max="{b["max"]}" step="{b["step"]}"'
        assert attrs in setup_html, f"setup {field} does not use the shared bounds ({attrs})"
        assert attrs in profile_html, f"profile {field} does not use the shared bounds ({attrs})"


def test_setup_uses_multi_value_checkbox_names():
    html = _render_setup()
    for field in ("available_equipment", "technical_faults", "strength_limiters"):
        assert f'name="{field}"' in html, f"setup should post {field} as a multi-value field"
    assert 'name="equip_' not in html, "the per-option equip_<val> convention is gone"
    assert 'name="fault_' not in html, "the per-option fault_<val> convention is gone"


def test_setup_stores_multi_value_equipment_and_faults():
    captured = {}

    async def _create(conn, data, pw_hash):
        captured.update(data)
        return 7

    # A successful setup writes a new athlete_id into the session, so this runs
    # on its own client — reusing _client would re-authenticate every later test
    # as the athlete created here.
    client = TestClient(app, follow_redirects=False)
    with patch("web.queries.setup.username_taken", return_value=False), \
         patch("web.queries.setup.create_athlete", side_effect=_create), \
         patch("web.queries.setup.create_maxes", return_value=None), \
         patch("web.queries.setup.create_goal", return_value=None):
        r = client.post("/setup", data=_setup_form(
            available_equipment=["barbell", "blocks", "not_a_real_thing"],
            technical_faults=["slow_turnover", "made_up_fault"],
            strength_limiters=["squat_limited"],
        ))
    assert r.status_code == 303, f"Expected 303, got {r.status_code}"
    assert captured["available_equipment"] == ["barbell", "blocks"], \
        f"unknown equipment must be dropped, got {captured['available_equipment']}"
    assert captured["technical_faults"] == ["slow_turnover"], \
        f"a slug outside FAULT_OPTIONS stops matching retrieve.py, got {captured['technical_faults']}"
    assert captured["strength_limiters"] == ["squat_limited"]


def test_setup_stores_a_valid_timezone_and_rejects_an_unknown_one():
    """DOG-2k: setup collects the timezone like profile does — validated with
    the same helper and handed to create_athlete."""
    captured = {}

    async def _create(conn, data, pw_hash):
        captured.update(data)
        return 7

    client = TestClient(app, follow_redirects=False)       # a success logs this client in
    with patch("web.queries.setup.username_taken", return_value=False), \
         patch("web.queries.setup.create_athlete", side_effect=_create), \
         patch("web.queries.setup.create_maxes", return_value=None), \
         patch("web.queries.setup.create_goal", return_value=None):
        r = client.post("/setup", data=_setup_form(timezone=" America/Chicago "))
    assert r.status_code == 303, f"Expected 303, got {r.status_code}"
    assert captured["timezone"] == "America/Chicago"

    with patch("web.queries.setup.username_taken", return_value=False), \
         patch("web.queries.setup.create_athlete", return_value=1) as mock_create:
        r = _client.post("/setup", data=_setup_form(timezone="Mars/Olympus_Mons"))
    assert r.status_code == 422 and not mock_create.called
    assert "Unknown timezone" in r.text
    assert 'value="Mars/Olympus_Mons"' in r.text                # the typo is echoed back to fix
    page = _client.get("/setup").text
    assert 'name="timezone"' in page and "resolvedOptions().timeZone" in page


def test_setup_error_rerender_rechecks_every_multi_value_field():
    import re
    with patch("web.queries.setup.username_taken", return_value=False), \
         patch("web.queries.setup.create_athlete", return_value=1):
        r = _client.post("/setup", data=_setup_form(
            level="wizard",
            available_equipment=["blocks"],
            technical_faults=["slow_turnover"],
            strength_limiters=["squat_limited"],
        ))
    assert r.status_code == 422, f"Expected 422, got {r.status_code}"
    for value in ("blocks", "slow_turnover", "squat_limited"):
        tag = re.search(rf'<input[^>]*value="{value}"[^>]*>', r.text)
        assert tag, f"{value} is missing from the re-rendered form"
        assert "checked" in tag.group(0), f"{value} lost its checked state: {tag.group(0)}"


def test_out_of_range_session_duration_falls_back():
    """The form and the query now read the same bounds, so a value the form
    would reject can't slip past into the DB either."""
    from web.formparse import parse_int
    from web.options import FIELD_BOUNDS
    b = FIELD_BOUNDS["session_duration_minutes"]
    assert parse_int(str(b["max"] + 100), lo=b["min"], hi=b["max"]) is None
    assert parse_int(str(b["min"] - 10), lo=b["min"], hi=b["max"]) is None
    assert parse_int("90", lo=b["min"], hi=b["max"]) == 90


# ── FE-M5: generate page copy + resuming an in-flight job ─────────────────────

def _generate_page_patches(stack, athlete=None, goal=None):
    """The generate page's profile + exercise queries (COACH-1 pre-fill)."""
    stack.enter_context(patch("web.queries.profile.get_athlete", return_value=athlete or _full_athlete()))
    stack.enter_context(patch("web.queries.profile.get_active_goal", return_value=goal))
    stack.enter_context(patch("web.routers.generate.async_fetch_all",
                              return_value=[{"name": "Snatch"}, {"name": "Jerk from Rack"}]))


def test_generate_page_resumes_polling_for_an_inflight_job():
    """Polling only lived in the swapped partial, so navigating away from
    /generate and back while a job ran showed no sign of it."""
    from contextlib import ExitStack
    with ExitStack() as stack, \
         patch("web.queries.program.get_all_programs", return_value=[]), \
         patch("web.queries.program.get_macrocycle_view", return_value=None), \
         patch("web.jobs.get_inflight_job_id", return_value="abc123"):
        _generate_page_patches(stack)
        r = _client.get("/generate")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"
    assert 'hx-get="/generate/status/abc123"' in r.text, "must resume polling the running job"
    assert 'hx-trigger="every 3s"' in r.text


def test_generate_page_idle_when_nothing_is_running():
    from contextlib import ExitStack
    with ExitStack() as stack, \
         patch("web.queries.program.get_all_programs", return_value=[]), \
         patch("web.queries.program.get_macrocycle_view", return_value=None), \
         patch("web.jobs.get_inflight_job_id", return_value=None):
        _generate_page_patches(stack)
        r = _client.get("/generate")
    assert r.status_code == 200
    assert "/generate/status/" not in r.text, "no poller without a job"


# ── COACH-1: coach constraints on the generate form ──────────────────────────

def test_generate_page_prefills_the_coach_form_from_the_profile():
    from contextlib import ExitStack
    from datetime import date
    athlete = {**_full_athlete(), "sessions_per_week": 5, "lift_emphasis": "cj_biased",
               "strength_limiters": ["squat_limited"], "injuries": ["left knee", "lower back"],
               "exercise_preferences": {"avoid": ["Jerk from Rack"]}}
    with ExitStack() as stack, \
         patch("web.queries.program.get_all_programs", return_value=[]), \
         patch("web.queries.program.get_macrocycle_view", return_value=None), \
         patch("web.jobs.get_inflight_job_id", return_value=None):
        _generate_page_patches(stack, athlete=athlete, goal={"competition_date": date(2026, 12, 5)})
        r = _client.get("/generate")
    assert r.status_code == 200
    text = " ".join(r.text.split())
    assert 'name="coach_mode"' in text and "Coach constraints" in text
    assert 'value="5"' in text and 'value="cj_biased" selected' in text
    assert 'name="coach_strength_limiters" value="squat_limited" class="rounded" checked' in text
    assert 'name="coach_strength_limiters" value="pull_limited" class="rounded" >' in text
    assert 'value="left knee, lower back"' in text and 'value="Jerk from Rack"' in text
    assert 'value="2026-12-05"' in text and '<option value="Snatch">' in text


def test_generate_run_sends_only_the_changed_coach_fields():
    athlete = {**_full_athlete(), "sessions_per_week": 4, "lift_emphasis": "balanced",
               "strength_limiters": [], "technical_faults": [], "injuries": None,
               "exercise_preferences": {}, "timezone": "UTC"}
    with patch("web.queries.profile.get_athlete", return_value=athlete), \
         patch("web.queries.profile.get_active_goal", return_value=None), \
         patch("web.jobs.submit_generation", return_value="job1") as submit:
        r = _client.post("/generate/run", data={
            "coach_mode": "on", "coach_phase": "intensification", "coach_sessions_per_week": "3",
            "coach_lift_emphasis": "balanced", "coach_injuries": "left knee",
            "coach_avoid_exercises": "", "coach_note": "No max singles before week 4",
        })
    assert r.status_code == 200, r.text
    assert submit.call_args.kwargs["coach"] == {
        "phase": "intensification", "sessions_per_week": 3, "injuries": ["left knee"],
        "note": "No max singles before week 4"}


def test_generate_run_without_coach_mode_sends_no_constraints():
    with patch("web.jobs.submit_generation", return_value="job1") as submit:
        r = _client.post("/generate/run", data={"coach_phase": "realization", "coach_note": "ignored"})
    assert r.status_code == 200
    assert submit.call_args.kwargs["coach"] is None


def test_generate_run_rejects_bad_coach_input_and_phase_with_macrocycle():
    athlete = {**_full_athlete(), "timezone": "UTC"}
    with patch("web.queries.profile.get_athlete", return_value=athlete), \
         patch("web.queries.profile.get_active_goal", return_value=None), \
         patch("web.jobs.submit_generation", return_value="job1") as submit:
        bad = _client.post("/generate/run", data={"coach_mode": "on", "coach_sessions_per_week": "12"})
        clash = _client.post("/generate/run", data={"coach_mode": "on", "coach_phase": "realization",
                                                    "macrocycle": "on"})
    assert bad.status_code == 422 and "Sessions per week" in bad.text
    assert clash.status_code == 422 and "macrocycle" in clash.text
    assert not submit.called


def test_profile_update_saves_injuries_as_a_list():
    """asyncpg rejects a str for the text[] column — every profile save naming
    an injury 500'd before COACH-1."""
    with patch("web.queries.profile.get_athlete", return_value=_full_athlete()), \
         patch("web.queries.profile.get_active_goal", return_value=None), \
         patch("web.queries.profile.update_profile", return_value=None) as up:
        _client.post("/profile/update", data={"name": "T", "level": "intermediate", "timezone": "UTC",
                                              "injuries": "left knee,\nlower back"})
    assert up.called and up.call_args.args[2]["injuries"] == ["left knee", "lower back"]


def test_generate_page_copy_has_no_hardcoded_pipeline_numbers():
    """"16 LLM calls", "~5 minutes", "~$0.50" drift the moment the pipeline
    changes, and nothing recomputes them."""
    tpl_dir = Path(__file__).parent.parent / "web" / "templates"
    for name in ("generate.html", "partials/generate_result.html"):
        text = (tpl_dir / name).read_text(encoding="utf-8")
        for stale in ("16 LLM calls", "~5 minutes", "$0.50"):
            assert stale not in text, f"{name} still hardcodes {stale!r}"


def test_get_inflight_job_id_ignores_the_unstamped_guard():
    """submit_generation claims the guard with "1" before it knows the job id."""
    import asyncio
    from unittest.mock import AsyncMock

    from web import jobs

    async def probe(value):
        pool = MagicMock()
        pool.get = AsyncMock(return_value=value)
        with patch.object(jobs, "_arq_pool", pool):
            return await jobs.get_inflight_job_id(1)

    assert asyncio.run(probe(b"1")) is None
    assert asyncio.run(probe(None)) is None
    assert asyncio.run(probe(b"job-42")) == "job-42"
    assert asyncio.run(probe("job-42")) == "job-42"


def test_get_inflight_job_id_survives_a_redis_outage():
    import asyncio
    from unittest.mock import AsyncMock

    from web import jobs

    pool = MagicMock()
    pool.get = AsyncMock(side_effect=ConnectionError("redis is down"))
    with patch.object(jobs, "_arq_pool", pool):
        assert asyncio.run(jobs.get_inflight_job_id(1)) is None


# ── FE-M1: base.html must declare every block its children define ─────────────

def test_child_template_blocks_all_exist_in_base():
    """log_session.html defined {% block extra_js %} but base.html declared only
    title and content, so Jinja silently dropped the script."""
    import re
    tpl_dir = Path(__file__).parent.parent / "web" / "templates"
    base = (tpl_dir / "base.html").read_text(encoding="utf-8")
    declared = set(re.findall(r"{%-?\s*block\s+(\w+)", base))
    missing = {}
    for child in tpl_dir.glob("*.html"):
        text = child.read_text(encoding="utf-8")
        if 'extends "base.html"' not in text:
            continue
        for name in re.findall(r"{%-?\s*block\s+(\w+)", text):
            if name not in declared:
                missing.setdefault(child.name, []).append(name)
    assert not missing, f"blocks never rendered by base.html: {missing}"


def test_log_session_script_reaches_the_page():
    with patch("web.queries.log_session.get_session_with_exercises", return_value=_session_detail()):
        with patch("web.queries.log_session.get_existing_log", return_value=None):
            with patch("web.routers.log_session.get_athlete_timezone", return_value="UTC"):
                r = _client.get("/log/1")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"
    assert "closest('[data-rest]')" in r.text, "the extra_js block must render"


# ── FE-H4: status changes must re-render the action buttons ───────────────────

def test_activate_response_drops_the_activate_button():
    with patch("web.queries.program.activate_program", return_value=None), \
         patch("web.queries.dashboard.get_athlete_timezone", return_value="UTC"):
        with patch("web.queries.program.get_program",
                   side_effect=[_program(status="draft"), _program(status="active")]):
            r = _client.post("/program/1/activate")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"
    assert '/program/1/activate"' not in r.text, "the Activate button must be gone after activating"
    assert "Complete program" in r.text, "an active program can be completed"
    assert 'id="program-actions"' in r.text, "the response must replace the actions region"
    assert 'hx-swap-oob="true"' in r.text, "the header badge must update too"


def test_abandon_response_leaves_no_action_buttons():
    with patch("web.queries.program.get_program", return_value=_program(status="active")):
        with patch("web.queries.program.abandon_program", return_value=None):
            r = _client.post("/program/1/abandon")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"
    assert "Complete program" not in r.text
    assert '/program/1/abandon"' not in r.text, "the Abandon button must be gone after abandoning"
    assert "Export CSV" in r.text, "exports stay available on an abandoned program"
    assert ">Abandoned</span>" in r.text


def test_abandon_409_when_already_completed():
    """abandon was the only status endpoint without a guard, so it happily
    flipped a completed program to abandoned and stranded its outcome."""
    with patch("web.queries.program.get_program", return_value=_program(status="completed")):
        with patch("web.queries.program.abandon_program", return_value=None) as mock_abandon:
            r = _client.post("/program/1/abandon")
    assert r.status_code == 409, f"Expected 409, got {r.status_code}"
    assert not mock_abandon.called, "abandon must not run on a completed program"


def test_abandon_409_when_already_abandoned():
    with patch("web.queries.program.get_program", return_value=_program(status="abandoned")):
        with patch("web.queries.program.abandon_program", return_value=None) as mock_abandon:
            r = _client.post("/program/1/abandon")
    assert r.status_code == 409, f"Expected 409, got {r.status_code}"
    assert not mock_abandon.called


def test_complete_response_refreshes_action_buttons_out_of_band():
    with patch("web.queries.program.get_program", return_value=_program(status="active")):
        with patch("web.queries.program.complete_program", return_value=_outcome()):
            r = _client.post("/program/1/complete")
    assert r.status_code == 200
    assert 'id="program-actions" hx-swap-oob="true"' in r.text, \
        "the actions region must be refreshed out-of-band, not left showing Complete/Abandon"
    assert "Complete program" not in r.text
    assert "Export CSV" in r.text


# ── FE-L4: one copy of the outcome card ───────────────────────────────────────

def _stored_outcome(**overrides):
    """What feedback.save_outcome() actually persists — note there is no
    sessions_completed/sessions_prescribed in the JSONB."""
    base = {
        "adherence_pct": 83.0, "avg_rpe_deviation": 0.4, "avg_make_rate": 0.82,
        "make_rate_by_lift": {"snatch": 0.8}, "avg_weekly_reps": 200.0,
        "rpe_trend": "stable", "make_rate_trend": "stable",
        "maxes_delta": {"Snatch": 2.5}, "athlete_feedback": "felt strong",
        "phase_verdict": None,
    }
    return {**base, **overrides}


def test_completed_program_page_renders_the_shared_card():
    """program.html carried a near-identical 90-line copy of the card that had
    already drifted — it showed neither the session count nor athlete_feedback."""
    prog = _program(status="completed", outcome_summary=_stored_outcome())
    with patch("web.queries.program.get_program", return_value=prog), \
         patch("web.queries.program.get_program_weeks", return_value=_week_data()), \
         patch("web.queries.program.get_program_volume_by_week", return_value=[]):
        r = _client.get("/program/1")
    assert r.status_code == 200, f"Expected 200, got {r.status_code}"
    assert r.text.count("Program Outcome") == 1, "the card must render exactly once"
    # Fields the old inline copy was missing.
    assert "felt strong" in r.text, "athlete_feedback only existed in the partial"
    assert "RPE trend" in r.text
    assert "Max changes during this block" in r.text


def test_stored_outcome_omits_the_session_count_gracefully():
    """The JSONB has no sessions_prescribed, so an unguarded template would
    render a bare "/ sessions"."""
    prog = _program(status="completed", outcome_summary=_stored_outcome())
    with patch("web.queries.program.get_program", return_value=prog), \
         patch("web.queries.program.get_program_weeks", return_value=_week_data()), \
         patch("web.queries.program.get_program_volume_by_week", return_value=[]):
        r = _client.get("/program/1")
    assert "sessions" not in r.text.split("Adherence")[1][:200], \
        "the session count must be skipped when the stored summary lacks it"


def test_complete_response_still_shows_the_session_count():
    """The dataclass does carry it, so the same card shows it there."""
    with patch("web.queries.program.get_program", return_value=_program(status="active")), \
         patch("web.queries.program.complete_program", return_value=_outcome()):
        r = _client.post("/program/1/complete")
    assert r.status_code == 200
    assert "20/24 sessions" in r.text, "the dataclass path must keep the count"


def test_outcome_card_is_not_duplicated_in_the_templates():
    tpl_dir = Path(__file__).parent.parent / "web" / "templates"
    with_heading = sorted(
        p.name for p in tpl_dir.rglob("*.html")
        if "Program Outcome</h2>" in p.read_text(encoding="utf-8")
    )
    assert with_heading == ["outcome_card.html"], \
        f"the outcome card markup should live in one file, found it in {with_heading}"


# ── FE-H3: HTMX failures must surface instead of doing nothing ────────────────

def test_base_pages_carry_htmx_error_handler():
    with patch("web.queries.program.get_all_programs", return_value=[]):
        r = _client.get("/program")
    assert r.status_code == 200
    for marker in ('id="htmx-error-toast"', 'id="htmx-error-message"',
                   "htmx:responseError", "htmx:sendError"):
        assert marker in r.text, f"base.html is missing {marker}"


def test_rejected_action_returns_a_showable_message():
    """The toast renders the response body, so a rejected action has to answer
    with a short human-readable reason rather than a full error page."""
    with patch("web.queries.program.get_program", return_value=_program(status="completed")):
        with patch("web.queries.program.activate_program", return_value=None):
            r = _client.post("/program/1/activate", headers={"HX-Request": "true"})
    assert r.status_code == 409
    body = r.text.strip()
    assert 0 < len(body) <= 400, f"body must be short enough to show in a toast, got {len(body)}"
    assert "draft" in body.lower(), f"expected a reason, got {body!r}"


def test_generation_conflict_returns_a_showable_message():
    from web import jobs
    with patch("web.jobs.submit_generation", side_effect=jobs.GenerationInFlightError("busy")):
        r = _client.post("/generate/run", headers={"HX-Request": "true"})
    assert r.status_code == 409
    assert "already" in r.text.lower(), f"expected an explanation, got {r.text!r}"
    assert len(r.text.strip()) <= 400


# ── Runner ─────────────────────────────────────────────────────────────────────

# ── SHARE-1: downloadable shareable page ────────────────────────────────────────

def _share_data(n=1):
    progs = [{"id": 40 + i, "name": f"Block {i}", "phase": "accumulation", "status": "draft", "duration_weeks": 5,
              "sessions_per_week": 4, "start_date": "2026-10-11", "rationale": "**Why** this block.",
              "coach": None, "model": "openai/gpt-6.1-sol", "macrocycle": None, "macrocycle_block_index": None,
              "generation_cost_usd": 0.2, "sessions": []} for i in range(n)]
    return {"athlete": {"name": "T", "level": "advanced", "bodyweight_kg": 77.0, "weight_class": "81",
                        "training_age_years": 3.0, "sessions_per_week": 4, "technical_faults": []},
            "maxes": {"Snatch": 70.5}, "previous": None, "programs": progs}


def test_share_page_downloads_a_self_contained_file():
    with patch("web.queries.share.build_share_data", return_value=_share_data(2)) as build, \
         patch("web.queries.dashboard.get_athlete_timezone", return_value="UTC"):
        r = _client.get("/program/share.html", params=[("ids", 40), ("ids", 41)])
    assert r.status_code == 200
    assert build.call_args.args[1:] == (1, [40, 41])            # the session's athlete, the requested ids
    assert r.headers["content-disposition"] == 'attachment; filename="oly-program-40-41.html"'
    assert "<title>Oly Agent · 2 programs, side by side</title>" in r.text
    assert "url('data:font/woff2;base64," in r.text and "/static/" not in r.text   # no requests
    assert '"name": "Block 1"' in r.text and "openai/gpt-6.1-sol" in r.text
    assert "\\u003cstrong" not in r.text and "**Why** this block." in r.text   # raw data; the page renders it


def test_share_page_is_404_for_a_program_that_is_not_yours():
    with patch("web.queries.share.build_share_data", return_value=None):
        r = _client.get("/program/share.html", params=[("ids", 999)])
    assert r.status_code == 404


def test_share_page_caps_the_number_of_programs():
    with patch("web.queries.share.build_share_data") as build:
        r = _client.get("/program/share.html", params=[("ids", i) for i in range(1, 9)])
    assert r.status_code == 422 and not build.called


def test_share_page_needs_at_least_one_id():
    assert _client.get("/program/share.html").status_code == 422


def test_share_page_has_no_hardcoded_block_text_and_prints_every_week():
    """UX-52."""
    src = (Path(__file__).parent.parent / "web" / "templates" / "share_page.html").read_text(encoding="utf-8")
    assert "Blocks 2 and 3" not in src and "Math.round(kg)} kg" not in src
    assert ".ph-general_prep" in src and "@media print" in src and "beforeprint" in src


def test_program_actions_link_to_the_share_page():
    with patch("web.queries.program.get_program", return_value=_program()), \
         patch("web.queries.program.get_program_weeks", return_value=_week_data()), \
         patch("web.queries.program.get_program_volume_by_week", return_value=[]), \
         patch("web.queries.dashboard.get_athlete_timezone", return_value="UTC"):
        r = _client.get("/program/1")
    assert 'href="/program/share.html?ids=1"' in r.text


# ── RESUME-1: resume a stopped generation ────────────────────────────────────

_RESUMABLE = {"generation_params": {"resume": {"plan": {}}}}


def test_is_resumable_only_for_stopped_drafts_with_a_resume_record():
    from web.queries.program import is_resumable
    assert is_resumable(_program("draft", **_RESUMABLE))                                  # raised: no rationale
    assert is_resumable(_program("draft", rationale="# Generation Aborted — Cost Limit\n…", **_RESUMABLE))
    assert is_resumable(_program("draft", rationale="# Generation Warning\n2 session(s)…", **_RESUMABLE))
    assert is_resumable(_program("draft", rationale="[Rationale generation failed: flex]", **_RESUMABLE))
    assert is_resumable(_program("draft", rationale="# Partial Program — Session Cap\nCapped.\n\n"
                                                    "[Rationale generation failed: flex]", **_RESUMABLE))
    assert not is_resumable(_program("draft", rationale="# Overview\nA finished program.", **_RESUMABLE))
    assert not is_resumable(_program("active", **_RESUMABLE))
    assert not is_resumable(_program("draft", generation_params={"model": "m"}))   # made before RESUME-1
    assert not is_resumable(None)


def test_program_resume_submits_a_resume_job_and_shows_the_button():
    with patch("web.queries.program.get_program", return_value=_program("draft", **_RESUMABLE)), \
         patch("web.jobs.submit_generation", return_value="job9") as submit:
        r = _client.post("/program/1/resume")
    assert r.status_code == 200 and "job9" in r.text
    assert submit.call_args.kwargs["resume_program_id"] == 1
    from web.app import templates
    html = templates.get_template("partials/program_actions.html").render(program=_program("draft", **_RESUMABLE))
    assert "/program/1/resume" in html
    html = templates.get_template("partials/program_actions.html").render(
        program=_program("draft", rationale="# Overview\nDone.", **_RESUMABLE))
    assert "/program/1/resume" not in html


def test_program_resume_rejects_unowned_finished_or_busy():
    with patch("web.queries.program.get_program", return_value=_program("draft", athlete_id=2, **_RESUMABLE)), \
         patch("web.jobs.submit_generation") as submit:
        assert _client.post("/program/1/resume").status_code == 404
    submit.assert_not_called()
    with patch("web.queries.program.get_program",
               return_value=_program("draft", rationale="# Overview\nDone.", **_RESUMABLE)):
        assert _client.post("/program/1/resume").status_code == 409
    from web import jobs as _jobs
    with patch("web.queries.program.get_program", return_value=_program("draft", **_RESUMABLE)), \
         patch("web.jobs.submit_generation", side_effect=_jobs.GenerationInFlightError("busy")):
        r = _client.post("/program/1/resume")
    assert r.status_code == 409 and "already running" in r.text


# ── UX-2 / GEN-4: the generation status partial ──────────────────────────────

_RESUME_PARAMS = {"resume": {"plan": {}}}


def _status(job, program=None, draft=None, progress=None):
    with patch("web.jobs.get_job_status", return_value=job), \
         patch("web.queries.program.get_program", return_value=program), \
         patch("web.queries.program.latest_stopped_draft", return_value=draft), \
         patch("web.queries.program.generation_progress", return_value=progress):
        return _client.get("/generate/status/jid")


def test_status_names_a_cost_stop_instead_of_reporting_success():
    stopped = _program(status="draft", id=42, generation_params=_RESUME_PARAMS,
                       rationale="# Generation Aborted — Cost Limit\nStopped before W3D1.")
    r = _status({"status": "done", "program_id": 42, "error": None, "duration_seconds": 500}, program=stopped)
    assert "Stopped before the end: Generation Aborted — Cost Limit" in r.text
    assert "Program generated" not in r.text and 'href="/program/42"' in r.text


def test_status_reports_a_clean_program_as_generated():
    done = _program(status="draft", id=42, generation_params=_RESUME_PARAMS, rationale="# Why this block\n…")
    r = _status({"status": "done", "program_id": 42, "error": None, "duration_seconds": 300}, program=done)
    assert "Program generated" in r.text and "Stopped" not in r.text
    assert "Review &amp; activate" in r.text                            # UX-33
    r = _status({"status": "done", "program_id": None, "error": None, "duration_seconds": 3})
    assert "Test run finished" in r.text and "Program generated" not in r.text


def test_a_failed_job_links_the_draft_it_left():
    draft = _program(status="draft", id=43, generation_params=_RESUME_PARAMS, rationale=None)
    r = _status({"status": "failed", "program_id": None, "error": "Program generation failed.",
                 "duration_seconds": None}, draft=draft)
    assert "Generation failed" in r.text and 'href="/program/43"' in r.text
    assert "Generation stopped before the end" in r.text


def test_a_continued_job_is_polled_on_its_new_id():
    r = _status({"status": "running", "job_id": "j2", "continued": True, "program_id": 42,
                 "error": None, "duration_seconds": 570})
    assert 'hx-get="/generate/status/j2"' in r.text and "continuing" in r.text


def test_a_running_job_shows_sessions_saved_and_spend():
    from decimal import Decimal
    r = _status({"status": "running", "program_id": None, "error": None, "duration_seconds": None},
                progress={"program_id": 42, "planned": 24, "saved": 9, "spent": Decimal("0.3125")})
    assert "9 of 24 sessions" in r.text and "$0.31" in r.text
    r = _status({"status": "running", "program_id": None, "error": None, "duration_seconds": None})
    assert "sessions" not in r.text                                  # before PLAN has inserted the draft


def test_program_page_shows_the_stored_audit():
    """FEAT-3: generation_params.audit reaches the user, errors first."""
    audit = {"version": 2, "counts": {"error": 1, "warning": 1, "info": 0}, "findings": [
        {"severity": "warning", "check": "drift", "message": "snatch family changed", "week": 2, "day": 1,
         "exercise": None},
        {"severity": "error", "check": "ceiling", "message": "above the week's ceiling 85%", "week": 3, "day": 2,
         "exercise": "Snatch"},
        {"severity": "info", "check": "x", "message": "not shown", "week": None, "day": None, "exercise": None},
    ]}
    with patch("web.queries.program.get_program",
               return_value=_program(status="draft", generation_params={"audit": audit})), \
         patch("web.queries.program.get_program_weeks", return_value=_week_data()), \
         patch("web.queries.program.get_program_volume_by_week", return_value=[]):
        text = " ".join(_client.get("/program/1").text.split())
    assert "Checks: <span class=\"text-red-700\">1 error</span>" in text and "1 warning" in text
    assert text.index("above the week&#39;s ceiling") < text.index("snatch family changed")
    assert "W3D2 · Snatch: above" in text and "not shown" not in text
    with patch("web.queries.program.get_program", return_value=_program(generation_params={"model": "m"})), \
         patch("web.queries.program.get_program_weeks", return_value=_week_data()), \
         patch("web.queries.program.get_program_volume_by_week", return_value=[]):
        assert "Checks:" not in _client.get("/program/1").text      # programs made before the audit


def test_program_page_explains_each_exercise_with_its_cited_sources():
    """FEAT-2: the selection rationale, labels taken out, and the sources they name."""
    weeks = _week_data()
    weeks[0]["sessions"][0]["exercises"][0]["selection_rationale"] = "Builds turnover speed [C2, C3]."
    sources = {"1-1": {"C2": {"title": "Olympic Weightlifting", "author": "Everett", "type": "book"},
                       "C3": {"title": "Olympic Weightlifting", "author": "Everett", "type": "book"}}}
    with patch("web.queries.program.get_program", return_value=_program()), \
         patch("web.queries.program.get_program_weeks", return_value=weeks), \
         patch("web.queries.program.get_program_volume_by_week", return_value=[]), \
         patch("web.queries.share.sources_by_session", return_value=sources):
        text = " ".join(_client.get("/program/1").text.split())
    assert "Builds turnover speed.</p>" in text and "[C2" not in text
    assert text.count("Olympic Weightlifting · Everett") == 1                 # one line per source


def test_exercise_why_reads_label_lists_and_bare_numbers():
    from web.queries.share import exercise_why
    srcs = {"C1": {"title": "A", "author": None, "type": "book"}, "C4": {"title": "B", "author": "x", "type": "web"}}
    out = exercise_why({"selection_rationale": "Fixes the pull [C1] and the catch [4]."}, srcs)
    assert out["why"] == "Fixes the pull and the catch." and [s["title"] for s in out["sources"]] == ["A", "B"]
    assert exercise_why({"selection_rationale": None}, srcs) is None



# ── BUG-42: a session can't be logged while it is being regenerated ──────────

def _submit_log(slot, existing=None):
    with patch("web.queries.log_session.get_session_with_exercises", return_value=_session_detail()), \
         patch("web.queries.log_session.get_existing_log", side_effect=[existing, _log()]), \
         patch("web.queries.log_session.create_session_log", return_value=10) as create, \
         patch("web.queries.log_session.update_session_log", return_value=None), \
         patch("web.queries.log_session.get_logged_exercises", return_value=[]), \
         patch("web.routers.log_session.get_athlete_timezone", return_value="UTC"), \
         patch("web.jobs.running_regeneration", return_value=slot):
        return _client.post("/log/1", data={"overall_rpe": "7"}, headers={"HX-Request": "true"}), create


def test_logging_a_session_being_regenerated_is_refused():
    r, create = _submit_log({"program_id": 1, "week": 1, "day": 1})
    assert r.status_code == 409 and "being regenerated" in r.text and not create.called
    r, create = _submit_log({"program_id": 1, "week": 2, "day": 1})            # another session's regenerate
    assert r.status_code == 200 and create.called
    r, _ = _submit_log({"program_id": 1, "week": 1, "day": 1}, existing=_log())   # editing a saved log
    assert r.status_code == 200


# ── BUG-44: a program name outside Latin-1 still exports ─────────────────────

def test_program_csv_export_with_a_non_latin_name():
    def disposition(name):
        with patch("web.routers.export.get_program_for_export", return_value=(_program(name=name), [])):
            r = _client.get("/export/program/1.csv")
        assert r.status_code == 200, name
        return r.headers["content-disposition"]
    assert disposition("Block 1: Base") == 'attachment; filename="Block 1 Base.csv"'
    assert disposition("Программа 强 2") == (
        'attachment; filename="2.csv"; '
        "filename*=UTF-8''%D0%9F%D1%80%D0%BE%D0%B3%D1%80%D0%B0%D0%BC%D0%BC%D0%B0%20%E5%BC%BA%202.csv")
    assert disposition("强").startswith('attachment; filename="program.csv"; filename*=')
    assert disposition("!!!") == 'attachment; filename="program.csv"'


# ── BUG-46: a draft still being written can't be activated ───────────────────

def _activate(running, **program):
    draft = _program(status="draft", **program)
    with patch("web.queries.program.get_program", side_effect=[draft, _program()]), \
         patch("web.queries.program.activate_program", return_value=None) as act, \
         patch("web.jobs.generation_running", return_value=running):
        return _client.post("/program/1/activate", headers={"HX-Request": "true"}), act


def test_activate_409_while_the_draft_is_being_generated():
    resumed = {"rationale": "# Generation Aborted — Time Limit", "generation_params": {"resume": {"plan": {}}}}
    for unfinished in ({"rationale": None}, resumed):
        r, act = _activate(True, **unfinished)
        assert r.status_code == 409 and "generation is running" in r.text and not act.called
        r, act = _activate(False, **unfinished)
        assert r.status_code == 200 and act.called
    r, act = _activate(True, rationale="# Why this block")         # finished; the job is another draft's
    assert r.status_code == 200 and act.called


# ── BUG-48: the generate page and a session regenerate ───────────────────────

_REGEN = {"program_id": 5, "week": 2, "day": 3}


def test_generate_page_shows_a_regenerate_as_one():
    from contextlib import ExitStack
    with ExitStack() as stack, \
         patch("web.queries.program.get_all_programs", return_value=[]), \
         patch("web.queries.program.get_macrocycle_view", return_value=None), \
         patch("web.jobs.get_inflight_job_id", return_value="abc123"), \
         patch("web.jobs.running_regeneration", return_value=_REGEN):
        _generate_page_patches(stack)
        r = _client.get("/generate")
    text = " ".join(r.text.split())
    assert "Regenerating week 2 day 3 of" in text and 'hx-get="/generate/status/abc123"' in text


def test_status_of_a_regenerate_never_claims_a_program():
    draft = _program(status="draft", id=43, generation_params=_RESUME_PARAMS, rationale=None)
    done = _status({"status": "done", "program_id": 5, "error": None, "regen": {**_REGEN, "ok": True}})
    assert "Regenerated" in done.text and "Program generated" not in done.text and "hx-get" not in done.text
    failed = _status({"status": "failed", "program_id": 5, "error": "No new version", "regen": _REGEN}, draft=draft)
    assert "No new version" in failed.text and "The session was not changed" in failed.text
    assert "/program/43" not in failed.text                                    # an unrelated stopped draft


# ── BUG-50 / BUG-51 / SEC-2: setup ───────────────────────────────────────────

def test_setup_rejects_an_implausible_max_and_a_long_email():
    for fields, message in (({"max_snatch": "1050"}, "Snatch max"), ({"max_snatch": "-80"}, "Snatch max"),
                            ({"max_clean_and_jerk": "nan"}, "Clean &amp; Jerk max"),
                            ({"email": "a" * 300 + "@x.org"}, "Email must be")):
        with patch("web.queries.setup.username_taken", return_value=False), \
             patch("web.queries.setup.create_athlete", return_value=1) as create:
            r = _client.post("/setup", data=_setup_form(**fields))
        assert r.status_code == 422 and message in r.text and not create.called, fields


def test_setup_username_race_is_a_form_error():
    import asyncpg
    with patch("web.queries.setup.username_taken", return_value=False), \
         patch("web.queries.setup.create_athlete", side_effect=asyncpg.UniqueViolationError("dup")), \
         patch("web.queries.setup.create_maxes", return_value=None) as maxes:
        r = _client.post("/setup", data=_setup_form(max_snatch="100"))
    assert r.status_code == 422 and "is already taken" in r.text and not maxes.called


def _setup_requests(login_exists, session=None):
    client = TestClient(app, follow_redirects=False)
    if session:
        client.cookies.set("session", _make_session_cookie(session))
    with patch.object(get_settings(), "allow_signup", False), \
         patch("web.queries.setup.any_login_exists", return_value=login_exists), \
         patch("web.queries.setup.username_taken", return_value=False), \
         patch("web.queries.setup.create_athlete", return_value=42) as create, \
         patch("web.queries.setup.create_maxes", return_value=None):
        return client.get("/setup"), client.post("/setup", data=_setup_form()), create


def test_closed_signup_blocks_visitors_only():
    page, post, create = _setup_requests(login_exists=True)
    assert page.status_code == post.status_code == 303 and not create.called
    assert page.headers["location"] == post.headers["location"] == "/login?error=signup_closed"
    assert "New accounts are closed" in _unauthed.get("/login?error=signup_closed").text
    # a plain logged-in athlete is no exception
    assert not _setup_requests(login_exists=True, session={"athlete_id": 1})[2].called


def test_closed_signup_keeps_first_run_and_admin_setup_open():
    for login_exists, session in ((False, None), (True, {"athlete_id": 1})):
        with _admin_in_db():
            page, post, create = _setup_requests(login_exists, session)
        assert page.status_code == 200 and post.headers["location"] == "/" and create.called


# ── PERF-10 / PERF-16 / SEC-5 ────────────────────────────────────────────────

def test_the_dummy_hash_costs_what_a_real_one_does():
    import bcrypt
    from web.routers.auth import _TIMING_DUMMY_HASH
    assert _TIMING_DUMMY_HASH.split("$")[:3] == bcrypt.gensalt().decode().split("$")[:3]
    assert bcrypt.checkpw(b"timing-equalizer-dummy", _TIMING_DUMMY_HASH.encode())


def test_login_checks_the_password_off_the_event_loop():
    import asyncio
    seen = []

    def verify(plain, hashed):
        try:
            asyncio.get_running_loop()
            seen.append("loop")
        except RuntimeError:
            seen.append("thread")
        return False
    with patch("web.routers.auth.async_fetch_one", return_value=None), \
         patch("web.routers.auth.verify_password", side_effect=verify):
        _unauthed.post("/login", data={"username": "ghost", "password": "x" * 10})
    assert seen == ["thread"]


def test_pages_and_assets_are_compressed():
    for path in ("/login", "/static/tailwind.css"):
        r = _unauthed.get(path, headers={"Accept-Encoding": "gzip"})
        assert r.status_code == 200 and r.headers.get("content-encoding") == "gzip", path
        assert "Accept-Encoding" in r.headers.get("vary", ""), path
    assert "content-encoding" not in _unauthed.get("/login", headers={"Accept-Encoding": "identity"}).headers


def test_the_csp_allows_only_what_the_templates_use():
    import re
    csp = _unauthed.get("/login").headers["content-security-policy"]
    for directive in ("default-src 'self'", "object-src 'none'", "base-uri 'self'", "frame-ancestors 'none'"):
        assert directive in csp
    assert "unsafe-eval" not in csp
    # what would need 'unsafe-eval': hx-on, js: values, an hx-trigger filter
    needs_eval = re.compile(r"hx-on|hx-va(ls|rs)=.js:|hx-trigger=.[^>]*\[")
    templates = Path(__file__).parent.parent / "web" / "templates"
    assert not [p.name for p in templates.rglob("*.html") if needs_eval.search(p.read_text(encoding="utf-8"))]


def test_allow_signup_setting_defaults_to_open():
    from shared.config import Settings
    for value, expected in ((None, True), ("", True), ("true", True), ("false", False), ("0", False), ("No", False)):
        with patch.dict(os.environ, {} if value is None else {"ALLOW_SIGNUP": value}):
            if value is None:
                os.environ.pop("ALLOW_SIGNUP", None)
            assert Settings().allow_signup is expected, value


def test_login_offers_signup_only_when_it_is_open():
    link = 'href="/setup"'
    assert link in _unauthed.get("/login").text
    with patch.object(get_settings(), "allow_signup", False):
        with patch("web.routers.auth.get_async_pool", return_value=MagicMock()):
            for exists in (True, False):                             # False: a new install's first account
                with patch("web.routers.auth.any_login_exists", return_value=exists):
                    assert (link in _unauthed.get("/login").text) is not exists
        with patch("web.routers.auth.get_async_pool", side_effect=RuntimeError("no pool")):
            r = _unauthed.get("/login")
            assert r.status_code == 200 and link not in r.text


def test_a_log_whose_program_was_deleted_has_no_session_form():
    def remove(session):
        with patch("web.queries.log_session.get_log_by_id", return_value={**_log(), "session_id": None}), \
             patch("web.queries.log_session.delete_exercise_log", return_value=None), \
             patch("web.queries.log_session.get_session_with_exercises", return_value=session), \
             patch("web.queries.log_session.get_logged_exercises", return_value=[_tle()]):
            return _client.delete("/log/10/exercise/5").text
    assert "/log/session/" not in remove(None) and 'hx-post="/log/10/exercise"' in remove(None)
    assert 'hx-post="/log/session/1/exercise"' in remove(_session_detail())
