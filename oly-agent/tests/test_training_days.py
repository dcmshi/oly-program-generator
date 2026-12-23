# tests/test_training_days.py
"""Training weekdays (UX-25): the calendar, the profile field that stores them,
and the dates on the dashboard and the program page."""

import re
from datetime import date
from unittest.mock import patch

import pytest
from tests.factories import fixed_clock
from tests.test_web_routers import (
    _athlete_timezone_utc,  # noqa: F401  (the autouse fixture that answers the shared queries)
    _client,
    _dashboard,
    _full_athlete,
    _program,
    _session,
    _week_data,
)
from web.training_days import session_calendar, too_few_weekdays, training_weekdays

MON_WED_FRI = [0, 2, 4]


def _active(start, per_week=3, **over):
    return {"status": "active", "start_date": start, "sessions_per_week": per_week, **over}


# ── The calendar ─────────────────────────────────────────────────────────────

def test_sessions_fall_on_the_chosen_days_from_the_start_date_on():
    day = session_calendar(_active(date(2026, 3, 2)), MON_WED_FRI)                # a Monday
    assert [day(1, n) for n in (1, 2, 3)] == [date(2026, 3, 2), date(2026, 3, 4), date(2026, 3, 6)]
    assert day(3, 1) == date(2026, 3, 16)


@pytest.mark.parametrize("start", [date(2026, 3, d) for d in range(2, 9)])
def test_every_session_stays_in_its_program_week_and_in_order(start):
    """Whatever weekday the program was activated on: week 2 day 1 never comes before week 1's last."""
    day = session_calendar(_active(start), MON_WED_FRI)
    days = [day(w, d) for w in (1, 2, 3) for d in (1, 2, 3)]
    assert days == sorted(set(days)) and days[0] >= start
    assert all((d - start).days // 7 + 1 == w for d, w in zip(days, (1, 1, 1, 2, 2, 2, 3, 3, 3), strict=True))
    assert {d.weekday() for d in days} == set(MON_WED_FRI)


def test_no_dates_without_enough_days_or_a_running_program():
    start = date(2026, 3, 2)
    assert session_calendar(_active(start), [])(1, 1) is None
    assert session_calendar(_active(start, per_week=4), MON_WED_FRI)(1, 1) is None
    assert session_calendar(_active(start, status="draft"), MON_WED_FRI)(1, 1) is None
    assert session_calendar(_active(None), MON_WED_FRI)(1, 1) is None
    assert too_few_weekdays(_active(start, per_week=4), MON_WED_FRI)
    assert not too_few_weekdays(_active(start), MON_WED_FRI) and not too_few_weekdays(_active(start), [])
    spare = session_calendar(_active(start, per_week=2), MON_WED_FRI)
    assert spare(1, 3) == date(2026, 3, 6) and spare(1, 4) is None                # a max test on an extra day


def test_only_known_weekdays_are_kept():
    assert training_weekdays(["4", "0", "4", "7", "-1", "x"]) == [0, 4]
    assert training_weekdays([2, 0]) == [0, 2]
    assert training_weekdays(None) == training_weekdays("024") == training_weekdays({"0": 1}) == []


# ── The profile ──────────────────────────────────────────────────────────────

def _post_profile(**form):
    with patch("web.queries.profile.get_athlete", return_value=_full_athlete()), \
         patch("web.queries.profile.get_active_goal", return_value=None), \
         patch("web.queries.profile.update_profile") as save:
        return _client.post("/profile/update", data={"name": "T", "level": "advanced", **form},
                            follow_redirects=False), save


def _checked(html):
    return re.findall(r'name="pref_training_weekdays" value="(\d)"\s+checked', html)


def test_the_profile_saves_the_days_and_none_by_default():
    r, save = _post_profile(pref_training_weekdays=["4", "0", "9"])
    assert r.status_code == 303 and save.call_args.args[2]["prefs"]["training_weekdays"] == [0, 4]
    _, save = _post_profile()
    assert save.call_args.args[2]["prefs"]["training_weekdays"] == []


def test_a_rejected_save_keeps_the_days_typed():
    r, save = _post_profile(pref_training_weekdays=["1", "3"], pref_deload_style="none", timezone="Mars/Olympus")
    assert r.status_code == 422 and _checked(r.text) == ["1", "3"]
    assert re.search(r'value="none"\s+selected', r.text)                          # and the other preferences
    save.assert_not_called()


@pytest.mark.parametrize(("days", "hint"), [([], False), ([0, 2, 4], True), ([0, 1, 3, 4], False)])
def test_the_profile_says_when_there_are_too_few_days(days, hint):
    athlete = {**_full_athlete(), "sessions_per_week": 4, "exercise_preferences": {"prefs": {"training_weekdays": days}}}
    with patch("web.queries.profile.get_athlete", return_value=athlete), \
         patch("web.queries.profile.get_active_goal", return_value=None):
        r = _client.get("/profile")
    assert _checked(r.text) == [str(d) for d in days] and ("Not used yet" in r.text) is hint
    form = r.text.split('action="/profile/update"')[1].split("</form>")[0]
    assert 'name="form_athlete_id"' in form and "pref_training_weekdays" in form   # BUG-41


# ── The pages ────────────────────────────────────────────────────────────────

def _text(r):
    return " ".join(re.sub(r"<[^>]+>", " ", r.text).split())


def _dashboard_with(days):
    program = _program(start_date="2026-03-04", sessions_per_week=3)               # a Wednesday
    detail = {"id": 13, "week_number": 1, "day_number": 3, "session_label": "Third", "exercises": []}
    with fixed_clock("2026-03-05T12:00"), patch("web.queries.dashboard.get_training_weekdays", return_value=days):
        r, _ = _dashboard(program, sessions=[_session(11, 1), _session(13, 3)], unlogged=[(13, 1, 3)],
                          session_detail=detail)
    return _text(r)


def test_the_dashboard_dates_the_next_session_and_the_week():
    text = _dashboard_with(MON_WED_FRI)
    assert "Day 1 · Wed 4 Mar 2026" in text and "Day 3 · Mon 9 Mar 2026" in text
    assert "Week 1 · Day 3 Mon 9 Mar 2026" in text
    assert "Mar 2026" not in _dashboard_with([]) and "Mar 2026" not in _dashboard_with([0, 2])


def _program_page(days, status="active"):
    program = _program(status=status, start_date="2026-03-04", sessions_per_week=3)
    with fixed_clock("2026-03-05T12:00"), patch("web.queries.dashboard.get_training_weekdays", return_value=days), \
         patch("web.queries.program.get_program", return_value=program), \
         patch("web.queries.program.get_program_weeks", return_value=_week_data()), \
         patch("web.queries.program.get_program_volume_by_week", return_value=[]):
        r = _client.get("/program/1")
    assert r.status_code == 200
    return _text(r)


def test_the_program_page_dates_each_session_of_a_running_program():
    assert "Day 1 · Wed 4 Mar 2026" in _program_page(MON_WED_FRI)
    assert "Wed 4 Mar" not in _program_page([]) and "Sessions show no dates" not in _program_page([])
    assert "Wed 4 Mar" not in _program_page(MON_WED_FRI, status="draft")           # it starts when activated
    few = _program_page([0, 2])
    assert "Sessions show no dates: this program trains 3 days a week" in few and "Wed 4 Mar" not in few
