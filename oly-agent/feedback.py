# oly-agent/feedback.py
"""
Feedback loop: compute program outcomes when a program completes.

Analyzes training logs vs prescriptions to produce a ProgramOutcome
that informs the next program's planning decisions.
"""

import logging
from typing import Any

from models import ProgramOutcome, Trend
from phase_progression import compute_load_adjustments, decide_next_phase
from schemas import OutcomeSummary, PhaseVerdict

from shared.constants import (
    ADVANCE_MAX_RPE_DEVIATION,
    ADVANCE_MIN_ADHERENCE_PCT,
    ADVANCE_MIN_MAKE_RATE,
    MAKE_RATE_TREND_THRESHOLD,
    OUTCOME_FEEDBACK_NOTES_MAX,
    RPE_TREND_THRESHOLD,
    TREND_MIN_VALUES,
    TREND_WINDOW,
)
from shared.db import athlete_today, execute, fetch_all, fetch_one, plain_row
from shared.exercise_mapping import COMP_LIFT_REFS, to_intensity_ref

logger = logging.getLogger(__name__)


# ── The queries behind compute_outcome (REFAC-39) ─────────────

def _rows(conn, query: str, params) -> list[dict]:
    """Rows with NUMERIC as float: float − Decimal raises in
    phase_progression.compute_load_deltas (BUG-11)."""
    return [plain_row(r) for r in fetch_all(conn, query, params)]


def _session_counts(conn, program_id: int) -> tuple[int, int]:
    """(sessions prescribed, sessions with a training log)."""
    sessions_prescribed = fetch_one(
        conn,
        "SELECT COUNT(*) AS cnt FROM program_sessions WHERE program_id = %s",
        (program_id,),
    )["cnt"]  # ty: ignore[not-subscriptable] — COUNT(*) always returns a row

    sessions_completed = fetch_one(
        conn,
        """
        SELECT COUNT(DISTINCT tl.session_id) AS cnt
        FROM training_logs tl
        JOIN program_sessions ps ON tl.session_id = ps.id
        WHERE ps.program_id = %s AND tl.session_id IS NOT NULL
        """,
        (program_id,),
    )["cnt"]  # ty: ignore[not-subscriptable] — COUNT(*) always returns a row

    return sessions_prescribed, sessions_completed


def _rpe_deviations(conn, program_id: int) -> list[float]:
    """Actual − target RPE of every logged exercise that has both, in program order."""
    rows = _rows(
        conn,
        """
        SELECT tle.rpe - se.rpe_target AS deviation
        FROM training_log_exercises tle
        JOIN session_exercises se ON tle.session_exercise_id = se.id
        JOIN program_sessions ps ON se.session_id = ps.id
        WHERE ps.program_id = %s
          AND tle.rpe IS NOT NULL AND se.rpe_target IS NOT NULL
        ORDER BY ps.week_number, ps.day_number, se.exercise_order
        """,
        (program_id,),
    )
    return [r["deviation"] for r in rows]


def _make_rates(conn, program_id: int) -> list[tuple[str, float]]:
    """(intensity_reference, make rate) of every competition-lift row with a
    logged make rate, in program order."""
    rows = _rows(
        conn,
        """
        SELECT tle.make_rate, se.intensity_reference
        FROM training_log_exercises tle
        JOIN session_exercises se ON tle.session_exercise_id = se.id
        JOIN program_sessions ps ON se.session_id = ps.id
        WHERE ps.program_id = %s
          AND se.intensity_reference = ANY(%s)
          AND tle.make_rate IS NOT NULL
        ORDER BY ps.week_number, ps.day_number, se.exercise_order
        """,
        (program_id, list(COMP_LIFT_REFS)),
    )
    return [(r["intensity_reference"], r["make_rate"]) for r in rows]


def _avg_weekly_reps(conn, program_id: int) -> float:
    """Logged reps per week, averaged over the weeks with any (a NULL week counts as 0)."""
    rows = _rows(
        conn,
        """
        SELECT ps.week_number,
               SUM(
                 CASE
                   -- shorthand: one array entry standing in for every set
                   WHEN array_length(tle.reps_per_set, 1) = 1
                     THEN tle.sets_completed * tle.reps_per_set[1]
                   -- full log: one entry per set — sum the actual reps
                   ELSE (SELECT COALESCE(SUM(r), 0) FROM unnest(tle.reps_per_set) AS r)
                 END
               ) AS weekly_reps
        FROM training_log_exercises tle
        JOIN training_logs tl ON tle.log_id = tl.id
        JOIN program_sessions ps ON tl.session_id = ps.id
        WHERE ps.program_id = %s AND tle.reps_per_set IS NOT NULL
        GROUP BY ps.week_number
        ORDER BY ps.week_number
        """,
        (program_id,),
    )
    return sum(r["weekly_reps"] or 0 for r in rows) / len(rows) if rows else 0.0


def _maxes_delta(conn, athlete_id: int, maxes_before: dict) -> dict[str, float]:
    """{display name: kg gained} for every lift in the program's maxes_snapshot
    whose current max differs from it."""
    rows = _rows(
        conn,
        """
        SELECT e.name, am.weight_kg
        FROM athlete_maxes am
        JOIN exercises e ON am.exercise_id = e.id
        WHERE am.athlete_id = %s AND am.max_type = 'current'
        """,
        (athlete_id,),
    )
    maxes_delta: dict[str, float] = {}
    for r in rows:
        # maxes_snapshot is keyed by intensity_reference (build_maxes_dict);
        # these rows are keyed by display name — normalize to compare.
        before_kg = maxes_before.get(to_intensity_ref(r["name"]))
        if before_kg is not None:
            delta = r["weight_kg"] - float(before_kg)
            if delta != 0:
                maxes_delta[r["name"]] = delta
    return maxes_delta


def _athlete_notes(conn, program_id: int) -> str | None:
    """The newest OUTCOME_FEEDBACK_NOTES_MAX session notes, joined; None without any."""
    rows = fetch_all(
        conn,
        """
        SELECT tl.athlete_notes
        FROM training_logs tl
        JOIN program_sessions ps ON tl.session_id = ps.id
        WHERE ps.program_id = %s AND tl.athlete_notes IS NOT NULL
        ORDER BY tl.log_date DESC
        LIMIT %s
        """,
        (program_id, OUTCOME_FEEDBACK_NOTES_MAX),
    )
    return " | ".join(r["athlete_notes"] for r in rows) if rows else None


def compute_outcome(program_id: int, athlete_id: int, conn) -> ProgramOutcome:
    """Compute outcome metrics when a program completes.

    Compares the training logs with the prescriptions: session adherence, RPE
    deviation (actual − target) and make rate on the competition lifts, each
    with its trend, weekly reps, max progression (the program's maxes_snapshot
    vs the current maxes), the athlete's notes, and the phase verdict.
    Read-only: `save_outcome` stores the result, and new maxes are promoted
    when a set is logged, not here.
    """
    program = fetch_one(
        conn, "SELECT phase, maxes_snapshot FROM generated_programs WHERE id = %s", (program_id,)) or {}

    sessions_prescribed, sessions_completed = _session_counts(conn, program_id)
    adherence_pct = (sessions_completed / sessions_prescribed * 100) if sessions_prescribed else 0.0

    # No RPE logged → None, not 0.0: "✓ As prescribed" stores no RPE, and 0.0
    # would read as "exactly on target". Readers skip the RPE test on None.
    rpe_deviations = _rpe_deviations(conn, program_id)
    avg_rpe_deviation = sum(rpe_deviations) / len(rpe_deviations) if rpe_deviations else None

    # No make rate logged → None, not 0.0: the field is optional in the log
    # form, and a 0 % reading would repeat the phase, cut the next ceiling and
    # hold the macrocycle. Readers skip the make-rate test on None (DOG-2h).
    logged_rates = _make_rates(conn, program_id)
    make_rates = [rate for _, rate in logged_rates]
    avg_make_rate = sum(make_rates) / len(make_rates) if make_rates else None
    by_lift: dict[str, list[float]] = {}
    for ref, rate in logged_rates:
        by_lift.setdefault(ref, []).append(rate)
    make_rate_by_lift = {ref: round(sum(vals) / len(vals), 2) for ref, vals in sorted(by_lift.items())}

    avg_weekly_reps = _avg_weekly_reps(conn, program_id)
    maxes_delta = _maxes_delta(conn, athlete_id, program.get("maxes_snapshot") or {})

    # Round first (BUG-74): plan reads the stored, rounded summary, so a verdict
    # on the raw values could disagree with it at a threshold (69.96 % adherence).
    adherence_pct = round(adherence_pct, 1)
    avg_rpe_deviation = round(avg_rpe_deviation, 2) if avg_rpe_deviation is not None else None
    avg_make_rate = round(avg_make_rate, 2) if avg_make_rate is not None else None
    phase_verdict = _compute_phase_verdict(
        program.get("phase"), adherence_pct, avg_make_rate, avg_rpe_deviation
    )

    outcome = ProgramOutcome(
        program_id=program_id,
        athlete_id=athlete_id,
        maxes_delta=maxes_delta,
        sessions_prescribed=sessions_prescribed,
        sessions_completed=sessions_completed,
        adherence_pct=adherence_pct,
        avg_rpe_deviation=avg_rpe_deviation,
        avg_make_rate=avg_make_rate,
        make_rate_by_lift=make_rate_by_lift,
        phase_verdict=phase_verdict,
        avg_weekly_reps=round(avg_weekly_reps, 1),
        rpe_trend=_compute_trend(rpe_deviations[-TREND_WINDOW:]),
        make_rate_trend=_compute_trend(make_rates[-TREND_WINDOW:], threshold=MAKE_RATE_TREND_THRESHOLD),
        athlete_feedback=_athlete_notes(conn, program_id),
    )

    logger.info(
        f"Program {program_id} outcome: "
        f"adherence={adherence_pct:.0f}%, "
        f"avg_rpe_dev={_deviation(avg_rpe_deviation)}, "
        f"avg_make_rate={_pct(avg_make_rate)}, "
        f"maxes_delta={maxes_delta}"
    )
    return outcome


def save_outcome(outcome: ProgramOutcome, conn):
    """Persist outcome summary to generated_programs.outcome_summary.

    Builds and validates an OutcomeSummary model before serialising — any
    schema mismatch raises immediately rather than silently storing bad data
    that would corrupt future planning decisions. The program ends on the
    athlete's local today.
    """
    summary = OutcomeSummary(
        adherence_pct=outcome.adherence_pct,
        avg_rpe_deviation=outcome.avg_rpe_deviation,
        avg_make_rate=outcome.avg_make_rate,
        make_rate_by_lift=outcome.make_rate_by_lift,
        avg_weekly_reps=outcome.avg_weekly_reps,
        rpe_trend=outcome.rpe_trend,
        make_rate_trend=outcome.make_rate_trend,
        maxes_delta=outcome.maxes_delta,
        athlete_feedback=outcome.athlete_feedback,
        phase_verdict=(
            PhaseVerdict.model_validate(outcome.phase_verdict)
            if outcome.phase_verdict else None
        ),
    )
    execute(
        conn,
        """
        UPDATE generated_programs
        SET outcome_summary = %s, status = 'completed',
            end_date = %s, updated_at = NOW()
        WHERE id = %s
        """,
        (summary.model_dump_json(), athlete_today(conn, outcome.athlete_id), outcome.program_id),
    )
    conn.commit()
    logger.info(f"Saved outcome for program {outcome.program_id}")


_PHASE_LABELS = {
    "general_prep":    "General Prep",
    "accumulation":    "Accumulation",
    "intensification": "Intensification",
    "realization":     "Realization",
}


def _pct(rate: float | None) -> str:
    """A 0–1 rate as a percentage; "not logged" for None."""
    return "not logged" if rate is None else f"{rate:.0%}"


def _deviation(rpe: float | None) -> str:
    """A signed RPE deviation; "not logged" for None."""
    return "not logged" if rpe is None else f"{rpe:+.2f}"


def _compute_phase_verdict(
    prev_phase: str | None,
    adherence_pct: float,
    avg_make_rate: float | None,
    avg_rpe_deviation: float | None,
) -> dict:
    """Report what phase comes next and why.

    The phase decision + load adjustments come from phase_progression (shared
    with plan._advance_phase / _apply_outcome_adjustments) so the verdict shown
    to the athlete can't disagree with the program actually generated (A-H3).
    ``avg_make_rate is None`` (nothing logged) makes the make-rate check a
    skipped, neutral check — the same rule decide_next_phase applies (DOG-2h).
    So does ``avg_rpe_deviation is None`` for the RPE check.
    """
    make_logged = avg_make_rate is not None
    rpe_logged = avg_rpe_deviation is not None
    checks: list[dict[str, Any]] = [
        {
            "metric":    "Adherence",
            "value":     round(adherence_pct, 1),
            "display":   f"{adherence_pct:.0f}%",
            "threshold": f"≥ {ADVANCE_MIN_ADHERENCE_PCT:.0f}%",
            "passed":    adherence_pct >= ADVANCE_MIN_ADHERENCE_PCT,
        },
        {
            "metric":    "Make rate",
            "value":     round(avg_make_rate, 2) if make_logged else None,
            "display":   _pct(avg_make_rate),
            "threshold": f"≥ {ADVANCE_MIN_MAKE_RATE:.0%}",
            "passed":    not make_logged or avg_make_rate >= ADVANCE_MIN_MAKE_RATE,
            "skipped":   not make_logged,
        },
        {
            "metric":    "RPE deviation",
            "value":     round(avg_rpe_deviation, 2) if rpe_logged else None,
            "display":   _deviation(avg_rpe_deviation),
            "threshold": f"≤ +{ADVANCE_MAX_RPE_DEVIATION:.1f}",
            "passed":    not rpe_logged or avg_rpe_deviation <= ADVANCE_MAX_RPE_DEVIATION,
            "skipped":   not rpe_logged,
        },
    ]

    next_phase, advanced, status = decide_next_phase(
        prev_phase, adherence_pct, avg_make_rate, avg_rpe_deviation
    )
    if status == "repeated":
        failing = [c["metric"] for c in checks if not c["passed"]]
        reason = f"Phase repeated — {', '.join(failing)} below threshold"
    else:
        reason = {
            "cold_start":          "No previous phase — starting at Accumulation",
            "realization_rebuild": "Realization complete — rebuilding with Accumulation",
            "advanced":            "All thresholds met — phase advanced",
            "at_top":              "Already at highest phase",
            "rpe_held":            f"RPE deviation too high ({_deviation(avg_rpe_deviation)}) — "
                                   f"phase held despite good adherence and make rate",
        }[status]

    adjustments = compute_load_adjustments(adherence_pct, avg_make_rate, avg_rpe_deviation)

    return {
        "prev_phase":       prev_phase,
        "next_phase":       next_phase,
        "prev_label":       _PHASE_LABELS.get(prev_phase, prev_phase or "—"),
        "next_label":       _PHASE_LABELS.get(next_phase, next_phase),
        "advanced":         advanced,
        "reason":           reason,
        "checks":           checks,
        "adjustments":      adjustments,
    }


def _compute_trend(
    values: list[float],
    invert: bool = False,
    threshold: float = RPE_TREND_THRESHOLD,
) -> Trend:
    """Classify a sequence as ascending, stable, or descending.

    invert=True means higher values are bad (e.g., RPE deviation).
    threshold is the half-average difference required to register a trend — it
    must match the metric's scale (whole points for RPE, ~0.07 for 0-1 make
    rates, else a real make-rate decline is misreported as "stable").
    """
    if len(values) < TREND_MIN_VALUES:
        return "stable"
    first_half = values[: len(values) // 2]
    second_half = values[len(values) // 2 :]
    diff = sum(second_half) / len(second_half) - sum(first_half) / len(first_half)
    if invert:
        diff = -diff
    if diff > threshold:
        return "ascending"
    elif diff < -threshold:
        return "descending"
    return "stable"
