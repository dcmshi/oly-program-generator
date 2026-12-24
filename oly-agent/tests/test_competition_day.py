"""FEAT-7: competition-day attempts and warm-ups (competition_day.py)."""

from datetime import date
from unittest.mock import patch

import pytest
from competition_day import competition_plan, plan_attempts, warmup_plan

from shared.constants import COMP_THIRD_JUMP_MAX_KG, COMP_WARMUP_SETS


def test_attempts_from_the_best():
    a = plan_attempts("snatch", 100.0)
    assert (a["first"], a["second"], a["third"]) == (93.0, 97.0, 100.0)
    assert a["third_basis"] == "best" and a["opener_pct"] == 93.0
    j1, j2 = a["jumps"]
    assert j1 >= j2                                          # never a bigger jump on the way up


def test_third_jump_is_capped_per_lift():
    for lift in ("snatch", "clean_and_jerk"):
        a = plan_attempts(lift, 300.0)
        assert a["jumps"][1] == COMP_THIRD_JUMP_MAX_KG[lift]


def test_goal_is_the_third_only_within_reach():
    assert plan_attempts("clean_and_jerk", 120.0, target=123.0)["third"] == 123.0
    far = plan_attempts("clean_and_jerk", 120.0, target=140.0)
    assert far["third"] == 120.0 and far["third_basis"] == "best"
    assert plan_attempts("clean_and_jerk", 120.0, target=110.0)["third_basis"] == "best"
    with pytest.raises(ValueError):
        plan_attempts("snatch", 0)


def test_warmups_climb_from_half_the_best_to_below_the_opener():
    sets = warmup_plan("snatch", 100.0, 93.0)
    kgs = [s["kg"] for s in sets]
    assert kgs[0] == 50.0 and kgs[-1] == 84.0 and kgs == sorted(set(kgs))
    assert len(sets) == COMP_WARMUP_SETS
    assert [s["reps"] for s in sets[:3]] == [2, 2, 1]
    assert sets[-1]["attempts_out"] == 3 and sets[0]["attempts_out"] == 3 + 3 * (len(sets) - 1)
    assert warmup_plan("clean_and_jerk", 100.0, 93.0)[-1]["kg"] == 87.0     # 94 % of the opener


def test_plan_reports_a_missing_lift_and_the_total():
    plan = competition_plan({"snatch": 80.0}, {"competition_date": date(2027, 3, 1), "target_snatch_kg": 82})
    assert plan["missing"] == ["clean_and_jerk"] and plan["planned_total"] is None
    assert plan["lifts"][0]["third"] == 82.0
    both = competition_plan({"snatch": 80.0, "clean_and_jerk": 100.0})
    assert both["planned_total"] == 180.0


def test_page_renders_from_recorded_maxes_only():
    from tests.test_web_routers import _client
    maxes = [{"exercise_name": "Snatch", "weight_kg": 70.5, "date_achieved": None, "is_estimated": False},
             {"exercise_name": "Clean & Jerk", "weight_kg": 92.0, "date_achieved": None, "is_estimated": False},
             {"exercise_name": "Back Squat", "weight_kg": 120.0, "date_achieved": None, "is_estimated": True}]
    goal = {"competition_date": date(2027, 3, 6), "competition_name": "Spring Open",
            "target_snatch_kg": None, "target_cj_kg": None}
    with patch("web.queries.program.get_athlete_maxes", return_value=maxes), \
         patch("web.queries.dashboard.get_athlete_timezone", return_value="UTC"), \
         patch("web.queries.profile.get_active_goal", return_value=goal):
        r = _client.get("/competition")
    assert r.status_code == 200
    assert "Spring Open" in r.text and "6 Mar 2027" in r.text
    assert "Clean &amp; Jerk" in r.text and "opener" in r.text
