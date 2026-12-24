# tests/test_block_report.py
"""FEAT-28: the printable block report, from the stored outcome only."""

from unittest.mock import AsyncMock, patch

from tests.test_coach_web import ACTING, _client
from tests.test_web_routers import _full_athlete, _program

OUTCOME = {
    "adherence_pct": 91.7, "avg_rpe_deviation": None, "avg_make_rate": None, "make_rate_by_lift": {}, "avg_weekly_reps": 90.0,
    "rpe_trend": "stable", "make_rate_trend": "stable", "maxes_delta": {"Snatch": 2.5}, "athlete_feedback": "Knees felt good",
    "phase_verdict": {"prev_phase": "accumulation", "next_phase": "intensification", "prev_label": "Accumulation",
                      "next_label": "Intensification", "advanced": True, "reason": "r", "adjustments": [],
                      "checks": [{"metric": "Adherence", "display": "92%", "threshold": "≥ 70%", "passed": True},
                                 {"metric": "Make rate", "display": "not logged", "threshold": "≥ 75%", "passed": True,
                                  "skipped": True}]},
}
VOLUME = [{"week": 1, "prescribed": 1000, "actual": 900}, {"week": 2, "prescribed": 1200, "actual": None}]


def _report(session=None, **program):
    with patch("web.queries.coach.is_linked", new=AsyncMock(return_value=True)), \
         patch("web.queries.program.get_program", new=AsyncMock(return_value=_program(**program))), \
         patch("web.queries.profile.get_athlete", new=AsyncMock(return_value=_full_athlete())), \
         patch("web.queries.program.get_program_volume_by_week", new=AsyncMock(return_value=VOLUME)):
        return _client(session or {"athlete_id": 1}).get("/program/1/report")


def test_a_completed_block():
    r = _report(status="completed", outcome_summary=OUTCOME)
    assert r.status_code == 200
    for text in ("Snatch: +2.5 kg", "Knees felt good", "Intensification", "(need ≥ 75%)", "900 kg", "90%", "Print or save as PDF"):
        assert text in r.text, text
    assert r.text.count("not logged") == 4        # RPE, make rate, its check, week 2's volume


def test_an_unfinished_block_has_no_outcome():
    r = _report(status="active", outcome_summary=None)
    assert r.status_code == 200 and "worked out when the program is completed" in r.text and "Program Outcome" not in r.text
    r = _report(status="completed", outcome_summary=None)
    assert "without its results being worked out" in r.text


def test_only_the_athlete_or_the_coach_acting_as_them():
    assert _report(athlete_id=7, status="completed", outcome_summary=OUTCOME).status_code == 404
    assert _report(ACTING, athlete_id=7, status="completed", outcome_summary=OUTCOME).status_code == 200
    assert _report(ACTING, athlete_id=1, status="completed", outcome_summary=OUTCOME).status_code == 404
