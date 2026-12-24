# tests/test_feedback.py
"""
No-DB unit tests for feedback.py — compute_outcome(), save_outcome(),
_compute_phase_verdict() and _compute_trend().

The previous version ran against a live DB pinned to program 4, which has
since been deleted — every test errored, and the file was never in the
no-key suite, so feedback.py sat at 27 % coverage. The queries are now
answered by a fake that routes on the SQL text.
"""

import json
import re
import sys
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent.parent))          # oly-agent  → feedback

import feedback
from feedback import _compute_phase_verdict, _compute_trend, compute_outcome, save_outcome
from models import ProgramOutcome

from shared.constants import ADVANCE_MIN_ADHERENCE_PCT


def _fake_db(**answers):
    """fetch_one / fetch_all replacements keyed by a distinctive SQL fragment."""
    program = {**(answers.get("program_row", {"maxes_snapshot": {}}) or {}),
               **(answers.get("phase_row", {"phase": "accumulation"}) or {})}
    routes = {
        "FROM program_sessions WHERE program_id": ("one", {"cnt": answers.get("prescribed", 16)}),
        "COUNT(DISTINCT tl.session_id)": ("one", {"cnt": answers.get("completed", 12)}),
        "tle.rpe - se.rpe_target": ("all", answers.get("rpe_rows", [])),
        "tle.make_rate, se.intensity_reference": ("all", answers.get("make_rows", [])),
        "AS weekly_reps": ("all", answers.get("weekly_rows", [])),
        "SELECT phase, maxes_snapshot FROM generated_programs": ("one", program or None),
        "FROM athlete_maxes": ("all", answers.get("max_rows", [])),
        "tl.athlete_notes": ("all", answers.get("notes_rows", [])),
    }

    def route(kind):
        def fn(conn, sql, params=None):
            for frag, (k, value) in routes.items():
                if frag in sql:
                    assert k == kind, f"{frag!r} fetched with fetch_{kind}"
                    return value
            raise AssertionError(f"unexpected query: {sql[:80]}")
        return fn
    return patch.multiple(feedback, fetch_one=route("one"), fetch_all=route("all"))


def test_compute_outcome_aggregates_every_signal():
    with _fake_db(
        prescribed=16, completed=12,
        rpe_rows=[{"deviation": 0.5}, {"deviation": 1.5}, {"deviation": 1.0}],
        make_rows=[{"make_rate": 1.0, "intensity_reference": "snatch"},
                   {"make_rate": 0.5, "intensity_reference": "snatch"},
                   {"make_rate": 0.9, "intensity_reference": "clean_and_jerk"}],
        weekly_rows=[{"week_number": 1, "weekly_reps": 60}, {"week_number": 2, "weekly_reps": None},
                     {"week_number": 3, "weekly_reps": 90}],
        program_row={"maxes_snapshot": {"snatch": 100.0, "clean_and_jerk": 125.0}},
        max_rows=[{"name": "Snatch", "weight_kg": 102.5}, {"name": "Clean & Jerk", "weight_kg": 125.0},
                  {"name": "Back Squat", "weight_kg": 180.0}],
        notes_rows=[{"athlete_notes": "knees sore"}, {"athlete_notes": "felt fast"}],
    ):
        out = compute_outcome(7, 1, MagicMock())
    assert out.program_id == 7 and out.athlete_id == 1
    assert (out.sessions_prescribed, out.sessions_completed, out.adherence_pct) == (16, 12, 75.0)
    assert out.avg_rpe_deviation == 1.0
    assert out.avg_make_rate == round((1.0 + 0.5 + 0.9) / 3, 2)
    assert out.make_rate_by_lift == {"clean_and_jerk": 0.9, "snatch": 0.75}
    assert out.avg_weekly_reps == 50.0                     # a NULL week counts as 0
    # only lifts present in the snapshot, only non-zero deltas, keyed by display name
    assert out.maxes_delta == {"Snatch": 2.5}
    assert out.athlete_feedback == "knees sore | felt fast"
    assert out.phase_verdict["prev_phase"] == "accumulation"


def test_compute_outcome_with_no_logs_is_empty_and_stable():
    with _fake_db(prescribed=0, completed=0, program_row=None, phase_row=None):
        out = compute_outcome(7, 1, MagicMock())
    assert out.adherence_pct == 0.0 and out.avg_rpe_deviation is None and out.avg_make_rate is None
    assert out.make_rate_by_lift == {} and out.maxes_delta == {} and out.athlete_feedback is None
    assert out.rpe_trend == out.make_rate_trend == "stable"
    assert out.phase_verdict["prev_phase"] is None and out.phase_verdict["next_phase"] == "accumulation"


def test_compute_outcome_trends_use_the_last_six_entries():
    rising_rpe = [{"deviation": d} for d in (0, 0, 0, 0, 0, 0, 3, 3, 3)]      # last 6: 0,0,0,3,3,3
    with _fake_db(rpe_rows=rising_rpe):
        out = compute_outcome(7, 1, MagicMock())
    assert out.rpe_trend == "ascending"


def test_compute_outcome_with_decimal_rows_from_psycopg2():
    """BUG-11: psycopg2 returns NUMERIC as Decimal. A low make rate and a high
    RPE deviation reach the subtractions in compute_load_deltas, where
    float − Decimal raised TypeError and the completion 500'd."""
    d = Decimal
    with _fake_db(
        prescribed=16, completed=10,
        rpe_rows=[{"deviation": d("1.5")}, {"deviation": d("2.0")}, {"deviation": d("2.5")},
                  {"deviation": d("1.0")}],
        make_rows=[{"make_rate": d("0.50"), "intensity_reference": "snatch"},
                   {"make_rate": d("0.60"), "intensity_reference": "snatch"},
                   {"make_rate": d("0.70"), "intensity_reference": "clean_and_jerk"}],
        weekly_rows=[{"week_number": 1, "weekly_reps": d("60")}, {"week_number": 2, "weekly_reps": 40}],
    ):
        out = compute_outcome(7, 1, MagicMock())
    assert out.avg_make_rate == 0.6 and out.avg_rpe_deviation == 1.75
    assert out.make_rate_by_lift == {"clean_and_jerk": 0.7, "snatch": 0.55}
    assert out.avg_weekly_reps == 50.0
    for value in (out.avg_make_rate, out.avg_rpe_deviation, out.avg_weekly_reps,
                  *out.make_rate_by_lift.values()):
        assert type(value) is float
    adjustments = out.phase_verdict["adjustments"]
    assert any("low make rate" in a for a in adjustments)
    assert any("high RPE deviation" in a for a in adjustments)
    # and it serialises (save_outcome validates through the pydantic schema)
    with patch.object(feedback, "execute") as execute:
        save_outcome(out, MagicMock())
    assert json.loads(execute.call_args.args[2][0])["avg_make_rate"] == 0.6


def test_save_outcome_writes_a_validated_summary_and_commits():
    outcome = ProgramOutcome(
        program_id=7, athlete_id=1, maxes_delta={"Snatch": 2.5}, sessions_prescribed=16,
        sessions_completed=12, adherence_pct=75.0, avg_rpe_deviation=1.0, avg_make_rate=0.8,
        make_rate_by_lift={"snatch": 0.75}, phase_verdict=_compute_phase_verdict("accumulation", 75.0, 0.8, 1.0),
        avg_weekly_reps=50.0, rpe_trend="stable", make_rate_trend="stable", athlete_feedback="ok",
    )
    conn = MagicMock()
    with patch.object(feedback, "execute") as execute:
        save_outcome(outcome, conn)
    sql, params = execute.call_args.args[1], execute.call_args.args[2]
    assert "SET outcome_summary" in sql and "status = 'completed'" in sql and params[-1] == 7
    summary = json.loads(params[0])
    assert summary["adherence_pct"] == 75.0 and summary["maxes_delta"] == {"Snatch": 2.5}
    assert summary["phase_verdict"]["next_phase"] == "intensification"
    conn.commit.assert_called_once()


def test_save_outcome_without_a_verdict():
    outcome = ProgramOutcome(
        program_id=7, athlete_id=1, maxes_delta={}, sessions_prescribed=0, sessions_completed=0,
        adherence_pct=0.0, avg_rpe_deviation=0.0, avg_make_rate=0.0, make_rate_by_lift={},
        phase_verdict=None, avg_weekly_reps=0.0, rpe_trend="stable", make_rate_trend="stable",
        athlete_feedback=None,
    )
    with patch.object(feedback, "execute") as execute:
        save_outcome(outcome, MagicMock())
    assert json.loads(execute.call_args.args[2][0])["phase_verdict"] is None


def test_no_make_rate_logged_is_neutral_not_zero():
    """DOG-2h: make rate is optional in the log form. A block with RPE and
    adherence but no make rate must advance like one with a passing make rate —
    not repeat the phase and cut the next ceiling as if every lift was missed."""
    with _fake_db(prescribed=16, completed=16, rpe_rows=[{"deviation": 0.2}] * 4, make_rows=[]):
        out = compute_outcome(7, 1, MagicMock())
    assert out.avg_make_rate is None
    v = out.phase_verdict
    assert v["advanced"] and v["next_phase"] == "intensification"
    make = next(c for c in v["checks"] if c["metric"] == "Make rate")
    assert make["skipped"] and make["passed"] and make["value"] is None and make["display"] == "not logged"
    assert not any("make rate" in a for a in v["adjustments"])   # no cut, no "excellent" boost

    # stored as null, and the stored summary reads back the same way plan reads it
    with patch.object(feedback, "execute") as execute:
        save_outcome(out, MagicMock())
    summary = json.loads(execute.call_args.args[2][0])
    assert summary["avg_make_rate"] is None
    assert summary["phase_verdict"]["checks"][1]["skipped"] is True

    # a low adherence still repeats — and the reason names only adherence
    low = _compute_phase_verdict("accumulation", ADVANCE_MIN_ADHERENCE_PCT - 10, None, 0.2)
    assert not low["advanced"] and "Make rate" not in low["reason"] and "Adherence" in low["reason"]


def test_no_rpe_logged_is_unknown_not_on_target():
    """"✓ As prescribed" stores no RPE, so a block can end without one: the
    average is null (0.0 reads as exactly on target) and the check is skipped."""
    makes = [{"make_rate": 0.8, "intensity_reference": "snatch"}]
    with _fake_db(prescribed=16, completed=16, rpe_rows=[], make_rows=makes):
        out = compute_outcome(7, 1, MagicMock())
    assert out.avg_rpe_deviation is None and out.avg_make_rate == 0.8
    v = out.phase_verdict
    assert v["advanced"] and v["next_phase"] == "intensification" and v["adjustments"] == []
    rpe = next(c for c in v["checks"] if c["metric"] == "RPE deviation")
    assert rpe["skipped"] and rpe["passed"] and rpe["value"] is None and rpe["display"] == "not logged"

    with patch.object(feedback, "execute") as execute:
        save_outcome(out, MagicMock())
    stored = json.loads(execute.call_args.args[2][0])
    assert stored["avg_rpe_deviation"] is None and stored["phase_verdict"]["checks"][2]["skipped"] is True
    _assert_verdict_matches_plan("accumulation", stored, v)

    # one logged RPE is a reading again, zero included
    with _fake_db(prescribed=16, completed=16, rpe_rows=[{"deviation": 0.0}], make_rows=makes):
        on_target = compute_outcome(7, 1, MagicMock())
    check = on_target.phase_verdict["checks"][2]
    assert on_target.avg_rpe_deviation == 0.0 and not check["skipped"] and check["display"] == "+0.00"

    low = _compute_phase_verdict("accumulation", ADVANCE_MIN_ADHERENCE_PCT - 10, 0.5, None)
    assert "RPE" not in low["reason"] and not any("RPE" in a for a in low["adjustments"])


def test_phase_verdict_statuses_and_reasons():
    adv = _compute_phase_verdict("accumulation", 90.0, 0.9, 0.2)
    assert adv["advanced"] and adv["next_phase"] == "intensification" and "advanced" in adv["reason"]
    assert all(c["passed"] for c in adv["checks"]) and adv["prev_label"] == "Accumulation"

    low = _compute_phase_verdict("accumulation", ADVANCE_MIN_ADHERENCE_PCT - 10, 0.9, 0.2)
    assert not low["advanced"] and low["next_phase"] == "accumulation"
    assert low["reason"].startswith("Phase repeated") and "Adherence" in low["reason"]

    rpe = _compute_phase_verdict("accumulation", 90.0, 0.9, 3.0)
    assert not rpe["advanced"] and "RPE deviation too high" in rpe["reason"]

    cold = _compute_phase_verdict(None, 0.0, 0.0, 0.0)
    assert cold["next_phase"] == "accumulation" and cold["prev_label"] == "—"

    rebuild = _compute_phase_verdict("realization", 90.0, 0.9, 0.2)
    assert rebuild["next_phase"] == "accumulation" and "rebuilding" in rebuild["reason"]
    assert rebuild["adjustments"] == ["Intensity ceiling +2% (excellent performance)"]   # ≥ 90 % adherence, ≥ 0.85 make rate
    assert _compute_phase_verdict("accumulation", 80.0, 0.8, 0.2)["adjustments"] == []  # passed, not excellent
    assert low["adjustments"] and all(isinstance(x, str) for x in low["adjustments"])   # a miss → labelled nudge(s)


def test_compute_trend():
    assert _compute_trend([1.0, 2.0]) == "stable"                          # too short
    assert _compute_trend([0.0, 0.0, 2.0, 2.0]) == "ascending"
    assert _compute_trend([2.0, 2.0, 0.0, 0.0]) == "descending"
    assert _compute_trend([0.0, 0.0, 2.0, 2.0], invert=True) == "descending"
    assert _compute_trend([0.8, 0.8, 0.7, 0.7], threshold=0.07) == "descending"   # make-rate scale
    assert _compute_trend([0.8, 0.8, 0.79, 0.79], threshold=0.07) == "stable"


# ── TEST-18 / BUG-74: the verdict and the next plan agree ────────────────────

def _assert_verdict_matches_plan(prev_phase, summary, verdict):
    """`plan` on the stored summary goes to the verdict's phase, and moves the
    targets exactly when (and in the direction) the verdict says it will."""
    from plan import _advance_phase, _apply_outcome_adjustments
    from schemas import OutcomeSummary

    where = (prev_phase, summary)
    next_phase, _ = _advance_phase(prev_phase, OutcomeSummary.model_validate(summary), None)
    assert verdict["next_phase"] == next_phase, where

    target = {"week_number": 1, "volume_modifier": 1.0, "intensity_floor": 60.0, "intensity_ceiling": 80.0,
              "is_deload": False}
    got = _apply_outcome_adjustments([target], {"outcome_summary": summary})[0]
    volume = sum(float(re.search(r"([+-]\d+)%", a).group(1)) for a in verdict["adjustments"] if a.startswith("Volume"))
    ceiling = sum(float(re.search(r"([+-][\d.]+)%", a).group(1)) for a in verdict["adjustments"]
                  if a.startswith("Intensity ceiling"))
    # volume labels are whole percents, one rounding per label
    assert abs((got["volume_modifier"] - 1.0) * 100 - volume) <= 1.5, where
    assert abs((got["intensity_ceiling"] - 80.0) - ceiling) < 0.051, where


def test_phase_verdict_mirrors_plan_over_a_grid():
    for prev in (None, "general_prep", "accumulation", "intensification", "realization"):
        for adherence in (0.0, 40.0, 69.9, 70.0, 70.1, 89.9, 90.0, 100.0):
            for make in (None, 0.0, 0.5, 0.74, 0.75, 0.76, 0.84, 0.85, 1.0):
                for rpe in (None, -1.0, 0.0, 1.0, 1.01, 1.5, 1.51, 3.0):
                    summary = {"adherence_pct": adherence, "avg_make_rate": make, "avg_rpe_deviation": rpe}
                    _assert_verdict_matches_plan(prev, summary, _compute_phase_verdict(prev, adherence, make, rpe))


def test_stored_outcome_gives_plan_the_same_answer_at_the_threshold_edges():
    """BUG-74: the verdict read the raw values, plan the rounded stored ones."""
    for prescribed, completed, makes, deviations, advanced in (
        (2500, 1749, [0.9], [0.2], True),                    # 69.96 % adherence → 70.0
        (2500, 1748, [0.9], [0.2], False),                   # 69.92 % → 69.9
        (10, 10, [0.746, 0.746], [0.2], True),               # make rate → 0.75
        (10, 10, [0.744, 0.744], [0.2], False),
        (10, 10, [0.9], [1.504, 1.504], True),               # RPE deviation → 1.50, not above it
        (10, 10, [0.9], [1.506, 1.506], False),
    ):
        with _fake_db(prescribed=prescribed, completed=completed,
                      make_rows=[{"make_rate": m, "intensity_reference": "snatch"} for m in makes],
                      rpe_rows=[{"deviation": d} for d in deviations]):
            out = compute_outcome(7, 1, MagicMock())
        with patch.object(feedback, "execute") as execute:
            save_outcome(out, MagicMock())
        stored = json.loads(execute.call_args.args[2][0])
        assert out.phase_verdict["advanced"] is advanced, stored
        _assert_verdict_matches_plan("accumulation", stored, out.phase_verdict)
