"""FEAT-4 / GEN-3: mid-block re-dosing in code (redose.py)."""

from redose import Adaptation, adaptation_from_logs, apply_adaptation, redose_for_maxes, summarize

from shared.constants import MIDBLOCK_ADAPT_MIN_INTENSITY_PCT, MIDBLOCK_ADAPT_MIN_LOGGED_SESSIONS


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
