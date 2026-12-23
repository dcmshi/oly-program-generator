# tests/test_program_calendar.py
"""FEAT-15: the active program as a month grid and as an .ics download."""

import re
from contextlib import ExitStack
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, patch

import pytest
from tests.factories import web_client
from web.program_calendar import build_ics, dated_sessions, exercise_line, month_grids, why_no_dates
from web.units import display_unit_var

MON_WED_FRI = [0, 2, 4]
NOW = datetime(2026, 3, 1, 9, 30, tzinfo=UTC)


def _program(**over):
    return {"id": 7, "athlete_id": 1, "name": "Block 1", "status": "active", "start_date": date(2026, 3, 30),
            "sessions_per_week": 3, "duration_weeks": 2, "phase": "accumulation", **over}


def _exercise(**over):
    return {"exercise_name": "Snatch", "sets": 5, "reps": 2, "intensity_pct": 78.0, "absolute_weight_kg": 80.0,
            "rpe_target": 8.0, "notes": None, "complex_id": None, "is_warmup": False,
            "selection_rationale": "PRIVATE RATIONALE", **over}


def _session(week, day, **over):
    return {"id": week * 10 + day, "week_number": week, "day_number": day, "session_label": f"Label {week}.{day}",
            "log_id": None, "exercises": [_exercise()], **over}


def _weeks(*extra):
    return [{"week_number": w, "sessions": [_session(w, d) for d in (1, 2, 3)] + [s for s in extra if s["week_number"] == w]}
            for w in (1, 2)]


# ── The file ─────────────────────────────────────────────────────────────────

def _unfold(ics: str) -> list[str]:
    assert ics.endswith("\r\n") and "\n" not in ics.replace("\r\n", "")
    return ics.replace("\r\n ", "").split("\r\n")[:-1]


def test_one_all_day_event_per_session():
    dated, undated = dated_sessions(_program(), _weeks(), MON_WED_FRI)
    lines = _unfold(build_ics(_program(), dated, NOW))
    assert not undated and lines[0] == "BEGIN:VCALENDAR" and lines[-1] == "END:VCALENDAR"
    assert lines.count("BEGIN:VEVENT") == lines.count("END:VEVENT") == 6
    assert [x for x in lines if x.startswith("DTSTART")] == [
        f"DTSTART;VALUE=DATE:{d}" for d in ("20260330", "20260401", "20260403", "20260406", "20260408", "20260410")]
    assert "DTEND;VALUE=DATE:20260331" in lines                     # the end date is exclusive
    assert "SUMMARY:Label 1.1" in lines and "DTSTAMP:20260301T093000Z" in lines
    assert "DESCRIPTION:Week 1\\, day 1\\nSnatch 5×2 @ 80 kg (78%)" in lines
    assert "PRIVATE" not in "".join(lines)


def test_uids_are_stable_and_distinct():
    def uids(now):
        ics = build_ics(_program(), dated_sessions(_program(), _weeks(), MON_WED_FRI)[0], now)
        return re.findall("UID:(.*)\r\n", ics)
    first = uids(NOW)
    assert first == uids(datetime(2027, 1, 1, tzinfo=UTC)) and len(set(first)) == 6
    assert first[0] == "program-7-w1-d1@oly-agent"


def test_text_is_escaped_and_long_lines_fold_between_characters():
    label = "Snatch; heavy, \\ day\nEND:VEVENT " + "é" * 90
    dated = [(date(2026, 3, 30), _session(1, 1, session_label=label))]
    ics = build_ics(_program(name="A, B"), dated, NOW)
    assert all(len(line.encode()) <= 75 for line in ics.split("\r\n"))
    lines = _unfold(ics)
    assert "SUMMARY:Snatch\\; heavy\\, \\\\ day\\nEND:VEVENT " + "é" * 90 in lines
    assert lines.count("END:VEVENT") == 1 and "X-WR-CALNAME:A\\, B" in lines


def test_an_exercise_line_uses_the_viewers_unit_and_the_complex_scheme():
    token = display_unit_var.set("lb")
    try:
        assert exercise_line(_exercise(is_warmup=True)) == "Snatch 5×2 @ 176 lb (78%), warm-up"
    finally:
        display_unit_var.reset(token)
    assert exercise_line(_exercise(complex_id=3, notes="complex 1+2")) == "Snatch 5×(1+2) @ 80 kg (78%)"
    assert exercise_line(_exercise(absolute_weight_kg=None, intensity_pct=None)) == "Snatch 5×2 @ RPE 8"


# ── The grid ─────────────────────────────────────────────────────────────────

def test_the_grid_covers_each_month_of_the_block_and_marks_today():
    dated, _ = dated_sessions(_program(), _weeks(), MON_WED_FRI)
    march, april = month_grids(dated, date(2026, 4, 1))
    assert (march["title"], april["title"]) == ("March 2026", "April 2026")
    assert all(len(w) == 7 for m in (march, april) for w in m["weeks"])
    days = [d for w in april["weeks"] for d in w if d]
    assert [d["date"].day for d in days] == list(range(1, 31))
    assert [d["date"].day for d in days if d["today"]] == [1]
    assert {d["date"].day for d in days if d["sessions"]} == {1, 3, 6, 8, 10}
    assert april["weeks"][0][:2] == [None, None]                    # 1 April 2026 is a Wednesday
    assert month_grids([], date(2026, 4, 1)) == []


def test_a_block_over_new_year_gets_both_months():
    p = _program(start_date=date(2026, 12, 28))
    dated, _ = dated_sessions(p, _weeks(), MON_WED_FRI)
    assert [m["title"] for m in month_grids(dated, date(2026, 1, 1))] == ["December 2026", "January 2027"]


@pytest.mark.parametrize(("program", "weekdays", "says"), [
    (_program(status="draft"), MON_WED_FRI, "draft"), (_program(status="completed"), MON_WED_FRI, "no longer active"),
    (_program(start_date=None), MON_WED_FRI, "start date"), (_program(), [], "no training days"),
    (_program(), [2], "only 1 training day."), (_program(), [0, 2], "only 2 training days."),
])
def test_why_there_are_no_dates(program, weekdays, says):
    assert says in why_no_dates(program, weekdays)
    assert why_no_dates(_program(), MON_WED_FRI) == ""


# ── The routes ───────────────────────────────────────────────────────────────

def _get(path, program=None, weekdays=MON_WED_FRI, weeks=None, **session):
    client = web_client({"athlete_id": 1, "athlete_name": "T", **session}, follow=False)
    with ExitStack() as stack:
        for target, value in (("web.queries.program.get_program_head", program or _program()),
                              ("web.queries.program.get_program_weeks", weeks or _weeks()),
                              ("web.queries.dashboard.get_training_weekdays", weekdays),
                              ("web.queries.dashboard.get_athlete_timezone", "UTC")):
            stack.enter_context(patch(target, new=AsyncMock(return_value=value)))
        stack.enter_context(patch("web.routers.calendar.today_in_tz", return_value=date(2026, 4, 1)))
        return client.get(path)


def test_the_download_is_an_attachment_in_the_viewers_unit():
    r = _get("/program/7/calendar.ics", program=_program(name="Блок 1"), unit="lb")
    assert r.status_code == 200 and r.headers["content-type"] == "text/calendar; charset=utf-8"
    assert r.headers["content-disposition"] == \
        "attachment; filename=\"1.ics\"; filename*=UTF-8''%D0%91%D0%BB%D0%BE%D0%BA%201.ics"
    assert "176 lb" in r.text


def test_the_page_marks_today_logged_sessions_and_those_without_a_date():
    weeks = _weeks(_session(2, 4, session_label="Max test"))
    weeks[0]["sessions"][0]["log_id"] = 5
    r = _get("/program/7/calendar", weeks=weeks)
    text = " ".join(r.text.split())
    assert r.status_code == 200 and text.count("Today</span>") == 1
    assert text.count("✓") == 1 and 'title="Label 1.1 (logged)"' in text and 'href="/log/11"' in text
    assert "Without a date" in text and "Week 2, day 4: Max test" in text
    assert 'href="/program/7/calendar.ics"' in text


def test_without_dates_the_file_sends_you_to_the_page_that_says_why():
    r = _get("/program/7/calendar.ics", weekdays=[])
    assert r.status_code == 303 and r.headers["location"] == "/program/7/calendar"
    page = _get("/program/7/calendar", weekdays=[])
    assert page.status_code == 200 and "no training days" in page.text and 'href="/profile"' in page.text
    assert "calendar.ics" not in page.text


@pytest.mark.parametrize("path", ["/program/7/calendar", "/program/7/calendar.ics"])
def test_another_athletes_program_is_not_found(path):
    assert _get(path, program=_program(athlete_id=2)).status_code == 404
