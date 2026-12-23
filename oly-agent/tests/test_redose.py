"""FEAT-4 / GEN-3: mid-block re-dosing in code (redose.py)."""

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from max_test import build_max_test_session
from redose import Adaptation, adaptation_from_logs, apply_adaptation, redose_for_maxes, summarize
from web.queries.session_edit import apply_swap

from shared.constants import MIDBLOCK_ADAPT_MIN_INTENSITY_PCT, MIDBLOCK_ADAPT_MIN_LOGGED_SESSIONS
from shared.formulas import round_kg


def _row(i, name, ref, pct, kg, sets=4, week=2, day=1):
    return {"id": i, "exercise_name": name, "intensity_reference": ref, "intensity_pct": pct,
            "absolute_weight_kg": kg, "sets": sets, "reps": 2, "week_number": week, "day_number": day}


# ── FEAT-4: maxes ────────────────────────────────────────────────────────────

def test_redose_recomputes_kg_from_the_new_max():
    rows = [_row(1, "Snatch", "snatch", 80, 80.0), _row(2, "Back Squat", "back_squat", 75, 112.5)]
    changes = redose_for_maxes(rows, {"snatch": 105.0, "back_squat": 150.0})
    assert [(c.id, c.old_kg, c.new_kg) for c in changes] == [(1, 80.0, 84.0)]
    assert changes[0].new_pct == 80 and changes[0].new_sets == 4


def test_redose_is_idempotent_and_never_blanks_a_load():
    rows = [_row(1, "Snatch", "snatch", 80, 80.0),
            _row(2, "Farmer Carry", None, None, 40.0),            # coach load, no %
            _row(3, "Clean Pull", "clean", 90, 90.0)]              # no clean max known
    assert redose_for_maxes(rows, {"snatch": 100.0}) == []


def test_redose_fills_a_missing_kg_when_the_max_now_exists():
    changes = redose_for_maxes([_row(1, "Jerk", "jerk", 70, None)], {"jerk": 120.0})
    assert changes[0].new_kg == 84.0


def test_max_test_and_swapped_loads_are_what_a_redose_computes():
    """Both rounded `max * pct / 100` themselves; `kg_for` multiplies by
    `pct / 100`, which lands on the other side of some ties, so an unchanged
    max was offered as a 0.5 kg change."""
    ctx = SimpleNamespace(maxes={})
    for max_kg in (n / 2 for n in range(40, 601)):
        ctx.maxes = {"snatch": max_kg, "clean_and_jerk": max_kg}
        rows = [{**ex, "id": i, "week_number": 1, "day_number": 5}
                for i, ex in enumerate(build_max_test_session(ctx, {}))]
        assert len(rows) == 18 and redose_for_maxes(rows, ctx.maxes) == [], max_kg

    ties = 0
    for max_kg in range(20, 200):
        for pct in (Decimal("62.50"), Decimal("77.50"), Decimal("82.50"), Decimal("102.50")):
            maxes = {"snatch": float(max_kg)}
            row = {"id": 1, "exercise_name": "Snatch", "intensity_reference": "snatch", "intensity_pct": pct,
                   "absolute_weight_kg": Decimal("1")}
            with patch("web.queries.session_edit.async_fetch_one", new=AsyncMock()) as update:
                asyncio.run(apply_swap(MagicMock(), row, "Power Snatch", maxes))
            (kg,) = [a for a in update.await_args.args if isinstance(a, float)]
            assert redose_for_maxes([_row(1, "Power Snatch", "snatch", pct, kg)], maxes) == [], (max_kg, pct)
            ties += kg != round_kg(max_kg * float(pct) / 100)
    assert ties                       # the sweep covers loads the old formula rounded the other way


# ── GEN-3: logs ──────────────────────────────────────────────────────────────

def test_too_few_logged_sessions_means_no_adaptation():
    assert adaptation_from_logs([2.5] * 10, [0.4] * 5, MIDBLOCK_ADAPT_MIN_LOGGED_SESSIONS - 1) is None


def test_on_target_logs_mean_no_adaptation_and_no_boost():
    # make rate excellent: the next block may get a boost, the current one doesn't
    assert adaptation_from_logs([0.0] * 8, [0.95] * 6, 4) is None


def test_high_rpe_and_low_make_rate_cut_volume_and_intensity():
    a = adaptation_from_logs([2.0] * 8, [0.5] * 6, 4)
    assert a is not None and a.volume_delta < 0 and a.intensity_delta < 0
    assert a.avg_rpe_deviation == 2.0 and a.avg_make_rate == 0.5
    assert all("excellent" not in lb for lb in a.labels)


def test_no_rpe_logged_leaves_the_cut_to_the_make_rate():
    a = adaptation_from_logs([], [0.5] * 6, 4)
    assert a is not None and a.intensity_delta < 0 and a.volume_delta == 0
    assert a.avg_rpe_deviation is None and a.avg_make_rate == 0.5 and not any("RPE" in lb for lb in a.labels)
    assert adaptation_from_logs([], [0.95] * 6, 4) is None and adaptation_from_logs([], [], 4) is None   # cuts only


def test_adaptation_touches_only_working_competition_lift_sets():
    rows = [_row(1, "Snatch", "snatch", 55, 55.0, sets=2),         # warm-up ramp
            _row(2, "Snatch", "snatch", 80, 80.0, sets=5),
            _row(3, "Back Squat", "back_squat", 80, 120.0, sets=5),
            _row(4, "Clean & Jerk", "clean_and_jerk", 62, 74.5, sets=3)]
    a = Adaptation(intensity_delta=-3.0, volume_delta=-0.2)
    changes = {c.id: c for c in apply_adaptation(rows, {"snatch": 100.0, "clean_and_jerk": 120.0}, a)}
    assert set(changes) == {2, 4}
    assert (changes[2].new_pct, changes[2].new_sets, changes[2].new_kg) == (77.0, 4, 77.0)
    # never cut below the floor, never raised
    assert changes[4].new_pct == MIDBLOCK_ADAPT_MIN_INTENSITY_PCT and changes[4].new_sets == 2


def test_adaptation_scales_kg_without_a_max():
    a = Adaptation(intensity_delta=-5.0, volume_delta=0.0)
    (c,) = apply_adaptation([_row(1, "Power Clean", "clean", 80, 100.0)], {}, a)
    assert c.new_pct == 75.0 and c.new_kg == 94.0


def test_summary_lines_one_per_exercise():
    rows = [_row(i, "Snatch", "snatch", 80, 80.0, week=w) for i, w in ((1, 2), (2, 3))]
    lines = summarize(redose_for_maxes(rows, {"snatch": 105.0}))
    assert lines == ["Snatch: 80 → 84 kg (+1 more)"]


def test_adaptation_judges_a_complex_by_its_components():
    # BUG-27: "Snatch + Overhead Squat" contains "squat"; with its definition
    # attached it is a competition lift and is cut, a pull + squat complex isn't.
    snatch_ohs = {**_row(1, "Snatch + Overhead Squat", "snatch", 80, 80.0, sets=5), "complex_id": 7,
                  "complex": {"intensity_reference": "snatch", "exercises_ordered": [
                      {"exercise_name": "Snatch", "reps": 1}, {"exercise_name": "Overhead Squat", "reps": 2}]}}
    pull_squat = {**_row(2, "Clean Pull + Front Squat", "clean", 80, 100.0, sets=5), "complex_id": 8,
                  "complex": {"intensity_reference": "clean", "exercises_ordered": [
                      {"exercise_name": "Clean Pull", "reps": 1}, {"exercise_name": "Front Squat", "reps": 1}]}}
    a = Adaptation(intensity_delta=-3.0, volume_delta=-0.2)
    changes = apply_adaptation([snatch_ohs, pull_squat], {"snatch": 100.0, "clean": 125.0}, a)
    assert [c.id for c in changes] == [1]
    assert (changes[0].new_pct, changes[0].new_sets) == (77.0, 4)
