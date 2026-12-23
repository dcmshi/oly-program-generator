# tests/test_clock_boundaries.py
"""
TEST-35: date logic at the edges of a day, on a stopped clock (factories.fixed_clock).

At 23:30 UTC the server and an athlete in Auckland are on different dates, and
at 02:00 UTC the server is a day ahead of one in Los Angeles. Everything dated
for the athlete — activation, age, the weeks to a meet — follows the athlete.
"""

import asyncio
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import assess
import coach
import macrocycle
import pytest
import weight_resolver
from demographics import age_from_dob
from models import AthleteContext
from tests.factories import fixed_clock, web_client

from shared.config import Settings
from shared.timeutil import today_in_tz

AUCKLAND, LOS_ANGELES = "Pacific/Auckland", "America/Los_Angeles"


# ── The clock itself ─────────────────────────────────────────────────────────

@pytest.mark.parametrize(("utc", "zone", "local"), [
    ("2026-03-01T23:30", "UTC", date(2026, 3, 1)),
    ("2026-03-01T23:30", AUCKLAND, date(2026, 3, 2)),
    ("2026-03-01T23:30", LOS_ANGELES, date(2026, 3, 1)),
    ("2026-03-02T02:00", LOS_ANGELES, date(2026, 3, 1)),
    ("2028-02-28T23:30", AUCKLAND, date(2028, 2, 29)),          # into the leap day
    ("2028-02-29T23:30", AUCKLAND, date(2028, 3, 1)),           # and out of it
    ("2026-12-31T23:30", AUCKLAND, date(2027, 1, 1)),
    ("2026-03-01T23:30", None, date(2026, 3, 1)),               # no zone, or a bad one: UTC
    ("2026-03-01T23:30", "Mars/Olympus", date(2026, 3, 1)),
])
def test_today_in_tz(utc, zone, local):
    with fixed_clock(utc):
        assert today_in_tz(zone) == local


def test_the_fixed_clock_is_undone():
    with fixed_clock("2001-01-01T12:00", macrocycle):
        assert macrocycle.date.today() == date(2001, 1, 1) and isinstance(date(2026, 1, 1), macrocycle.date)
    assert macrocycle.date is date and today_in_tz("UTC").year >= 2026


# ── Activation ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize(("utc", "zone", "start"), [
    ("2026-03-01T23:30", AUCKLAND, date(2026, 3, 2)),
    ("2026-03-02T02:00", LOS_ANGELES, date(2026, 3, 1)),
    ("2028-02-28T23:30", AUCKLAND, date(2028, 2, 29)),
])
def test_week_one_starts_on_the_athletes_today(utc, zone, start):
    from web.deps import limiter
    draft = {"id": 5, "athlete_id": 1, "name": "Block", "status": "draft", "phase": "accumulation",
             "duration_weeks": 4, "sessions_per_week": 4, "start_date": date(2026, 1, 1),
             "rationale": "# Goals\nBuild.", "generation_params": {}, "outcome_summary": None}
    client = web_client({"athlete_id": 1, "athlete_name": "T"})
    with fixed_clock(utc), patch.object(limiter, "enabled", False), \
         patch("web.queries.program.get_program", new=AsyncMock(return_value=draft)), \
         patch("web.queries.dashboard.get_athlete_timezone", new=AsyncMock(return_value=zone)), \
         patch("web.queries.program.activate_program", new=AsyncMock()) as activate:
        assert client.post("/program/5/activate").status_code == 200
    assert activate.await_args.args[-1] == start


def test_the_program_week_turns_over_on_the_athletes_midnight():
    from web.routers.dashboard import _current_week
    start = date(2026, 2, 23)                                      # seven days before 2 March
    with fixed_clock("2026-03-01T23:30"):
        assert _current_week(start, 4, today_in_tz("UTC")) == 1
        assert _current_week(start, 4, today_in_tz(AUCKLAND)) == 2


# ── Age ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize(("today", "age"), [
    (date(2026, 2, 28), 17), (date(2026, 3, 1), 18),               # no 29 February: it falls on 1 March
    (date(2028, 2, 28), 19), (date(2028, 2, 29), 20),
])
def test_a_leap_day_birthday(today, age):
    assert age_from_dob(date(2008, 2, 29), today) == age


def test_a_birthday_starts_at_the_athletes_midnight():
    row = {"date_of_birth": date(2008, 3, 2)}
    with fixed_clock("2026-03-01T23:30", assess):
        ages = {zone: assess.athlete_demographics({**row, "timezone": zone})["age_years"]
                for zone in (AUCKLAND, "UTC", LOS_ANGELES)}
    assert ages == {AUCKLAND: 18, "UTC": 17, LOS_ANGELES: 17}


# ── Weeks to a meet ──────────────────────────────────────────────────────────
# A meet four weeks from the server's date is 27 days, so three whole weeks, from
# an athlete who is already on the next day.

_NIGHT = "2026-03-01T23:30"
_MEET = date(2026, 3, 1) + timedelta(weeks=4)


def _athlete(zone):
    return {"id": 1, "name": "T", "level": "intermediate", "sessions_per_week": 4, "technical_faults": [],
            "injuries": [], "timezone": zone}


@pytest.mark.parametrize(("zone", "weeks"), [("UTC", 4), (AUCKLAND, 3)])
def test_assess_counts_the_weeks_from_the_athletes_today(zone, weeks):
    goal = {"goal": "competition", "is_active": True, "priority": 1, "competition_date": _MEET}
    with fixed_clock(_NIGHT, assess), patch("assess.fetch_all", return_value=[]), \
         patch("assess.fetch_one", side_effect=[_athlete(zone), goal, None]):
        assert assess.assess(1, MagicMock()).weeks_to_competition == weeks


def _context(zone):
    return AthleteContext(athlete=_athlete(zone), level="intermediate", maxes={}, active_goal=None,
                          previous_program=None, recent_logs=[], technical_faults=[], injuries=[],
                          sessions_per_week=4, weeks_to_competition=None)


@pytest.mark.parametrize(("zone", "weeks"), [("UTC", 4), (AUCKLAND, 3)])
def test_a_coachs_meet_date_counts_from_the_athletes_today(zone, weeks):
    with fixed_clock(_NIGHT, coach):
        ctx = coach.apply_constraints(_context(zone), coach.CoachConstraints(competition_date=_MEET))
    assert ctx.weeks_to_competition == weeks


def test_a_coach_can_name_today_as_the_meet_day():
    """02:00 UTC on 2 March is still 1 March for the athlete."""
    with fixed_clock("2026-03-02T02:00", coach):
        ctx = coach.apply_constraints(_context(LOS_ANGELES),
                                      coach.CoachConstraints(competition_date=date(2026, 3, 1)))
    assert ctx.weeks_to_competition == 0


@pytest.mark.parametrize(("zone", "weeks"), [("UTC", 4), (AUCKLAND, 3)])
def test_the_macrocycle_is_refitted_from_the_athletes_today(zone, weeks):
    """Completing a block at 23:30 UTC lays the tail out over the weeks the athlete has left."""
    from web.queries import program as pq
    blocks = [{"phase": p, "weeks": 4, "note": ""} for p in ("accumulation", "intensification", "realization")]
    row = {**_athlete(zone), "athlete_id": 1, "macrocycle_id": 3, "macrocycle_block_index": 1,
           "status": "completed", "blocks": blocks, "competition_date": _MEET}
    macro_row = {**row, "id": 3, "status": "active"}
    fitted = []

    def one(conn, sql, *args):
        return macro_row if "FROM macrocycles" in sql else row

    def fit(level, completed_phase, weeks_left):
        fitted.append(weeks_left)
        return [{"phase": "realization", "weeks": max(1, weeks_left), "note": ""}]
    with fixed_clock(_NIGHT, macrocycle), patch("macrocycle.fetch_one", side_effect=one), \
         patch("shared.db.fetch_one", side_effect=one), patch("macrocycle.execute"), \
         patch("shared.db.get_connection", return_value=MagicMock()), patch("macrocycle._meet_tail", fit):
        info = asyncio.run(pq.advance_macrocycle(5, MagicMock(phase_verdict=None)))
    assert info["macrocycle_id"] == 3 and fitted == [weeks]


def _projected(comp_date, **today):
    from weight_resolver import apply_projected_maxes
    goal = {"competition_date": comp_date, "target_snatch_kg": 110}
    return apply_projected_maxes({"snatch": 100.0}, goal, "realization", **today)["snatch"]


def test_the_goals_targets_end_the_day_after_the_meet():
    """audit2-L6: a stale goal must not set realization loads."""
    with fixed_clock("2026-03-01T12:00", weight_resolver):
        assert (_projected(date(2026, 3, 1)), _projected(date(2026, 2, 28))) == (110.0, 100.0)


def test_meet_day_ends_at_the_athletes_midnight():
    """02:00 UTC on 2 March is still meet day, 1 March, in Los Angeles."""
    with fixed_clock("2026-03-02T02:00", weight_resolver):
        assert _projected(date(2026, 3, 1), today=today_in_tz(LOS_ANGELES)) == 110.0


@pytest.mark.parametrize(("zone", "kg"), [("UTC", 100.0), (LOS_ANGELES, 110.0)])
def test_the_web_apps_effective_maxes_follow_the_athletes_day(zone, kg):
    from web.queries import adapt
    goal = {"competition_date": date(2026, 3, 1), "target_snatch_kg": 110}
    with fixed_clock("2026-03-02T02:00", weight_resolver), \
         patch("web.queries.dashboard.get_athlete_timezone", new=AsyncMock(return_value=zone)), \
         patch("web.queries.profile.get_active_goal", new=AsyncMock(return_value=goal)), \
         patch("web.queries.program.get_athlete_maxes",
               new=AsyncMock(return_value=[{"exercise_name": "Snatch", "weight_kg": 100}])):
        assert asyncio.run(adapt.effective_maxes(MagicMock(), 1, "realization")) == {"snatch": kg}


# ── A program's own dates ────────────────────────────────────────────────────

@pytest.mark.parametrize(("utc", "zone", "day"), [
    ("2026-03-01T23:30", AUCKLAND, date(2026, 3, 2)),
    ("2026-03-02T02:00", LOS_ANGELES, date(2026, 3, 1)),
])
def test_a_program_is_dated_and_ended_on_the_athletes_day(utc, zone, day):
    import feedback
    import orchestrator
    plan = SimpleNamespace(phase="accumulation", duration_weeks=4, sessions_per_week=4)
    outcome = MagicMock(athlete_id=1, program_id=5, adherence_pct=90.0, avg_rpe_deviation=None, avg_make_rate=None,
                        make_rate_by_lift={}, avg_weekly_reps=0.0, rpe_trend="stable", make_rate_trend="stable",
                        maxes_delta={}, athlete_feedback=None, phase_verdict=None)
    with fixed_clock(utc, orchestrator, feedback), \
         patch("orchestrator.program_store.insert_program", return_value=5) as insert, \
         patch("shared.db.fetch_one", return_value={"timezone": zone}), patch("feedback.execute") as execute:
        orchestrator._create_program_record(MagicMock(), 1, _context(zone), plan, Settings(), None,
                                            macrocycle=None, resume_record={})
        feedback.save_outcome(outcome, MagicMock())
    assert insert.call_args.kwargs["start_date"] == day
    assert insert.call_args.kwargs["name"] == f"Accumulation Block — {day}"
    assert execute.call_args.args[2][1:] == (day, 5) and "CURRENT_DATE" not in execute.call_args.args[1]
