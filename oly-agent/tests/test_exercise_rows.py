# oly-agent/tests/test_exercise_rows.py
"""No-key tests for the shared row helpers (exercise_rows.py, REFAC-42) and the
one competition-lift volume count (volume.py, REFAC-32)."""

import pytest
from exercise_rows import fmt_dose, intensity_pct, kg_for
from redose import redose_for_maxes
from validate import validate_session
from volume import counts_for_volume, session_comp_reps, total_comp_reps
from weight_resolver import resolve_weights


def _ex(name, sets, reps, pct, ref="snatch", **kw):
    return {"exercise_name": name, "sets": sets, "reps": reps, "intensity_pct": pct,
            "intensity_reference": ref, **kw}


@pytest.mark.parametrize(("raw", "pct"), [(75, 75.0), ("72.5", 72.5), (None, None), ("heavy", None), ([], None)])
def test_intensity_pct_reads_a_number_or_nothing(raw, pct):
    assert intensity_pct({"intensity_pct": raw}) == pct
    assert intensity_pct({}) is None


def test_fmt_dose():
    assert fmt_dose(_ex("Snatch", 4, 3, 72.5)) == "4×3 @ 72.5%"
    assert fmt_dose(_ex("Plank", 3, 30, None)) == "3×30"


def test_kg_for_needs_a_percentage_a_reference_and_its_max():
    maxes = {"snatch": 100.0}
    assert kg_for(maxes, "snatch", 72.3) == 72.5
    assert kg_for(maxes, "clean", 80) is None
    assert kg_for(maxes, None, 80) is None and kg_for(maxes, "snatch", None) is None


def test_a_redose_with_unchanged_maxes_moves_nothing_even_on_a_rounding_tie():
    """The generator used max × (pct / 100), the re-dose max × pct / 100: 30 kg
    at 102.5 % was stored as 30.5 and offered as a change to 31."""
    for max_kg in range(30, 200):
        maxes = {"snatch": float(max_kg)}
        rows = resolve_weights([_ex("Snatch Pull", 3, 3, p / 2) for p in range(100, 241)], maxes)
        for i, r in enumerate(rows):
            r.update(id=i, week_number=1, day_number=1)
        assert redose_for_maxes(rows, maxes) == [], max_kg


def test_volume_counts_working_competition_lifts_by_zone():
    cx = {"exercises_ordered": [{"exercise_name": "Snatch", "reps": 1}, {"exercise_name": "Overhead Squat", "reps": 2}]}
    rows = [_ex("Snatch", 2, 3, 55), _ex("Snatch", 5, 2, 75), _ex("Power Snatch", 3, 2, 82),
            _ex("Snatch + Overhead Squat", 4, 3, 76, complex=cx),        # its snatches only
            _ex("Back Squat", 5, 5, 80, ref="back_squat"), _ex("Snatch", 3, 2, None)]
    assert session_comp_reps(rows) == {"70-80": 14, "80-90": 6}
    assert total_comp_reps(rows) == 20 and total_comp_reps(None) == 0
    assert [counts_for_volume(r) for r in rows] == [False, True, True, True, False, False]


def test_volume_skips_rows_without_numbers():
    rows = [_ex("Snatch", "a few", 2, 75), _ex("Snatch", None, 2, 75), _ex("Snatch", 2, 2, "75")]
    assert session_comp_reps(rows) == {"70-80": 4}


def test_the_validator_reports_the_same_count():
    rows = [_ex("Snatch", 5, 2, 75, exercise_order=1), _ex("Snatch", 3, 1, 85, exercise_order=2)]
    week = {"intensity_floor": 70, "intensity_ceiling": 90}
    assert validate_session(rows, week, [], {}).session_comp_reps == session_comp_reps(rows)
