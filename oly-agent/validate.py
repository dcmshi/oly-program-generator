# oly-agent/validate.py
"""
Step 5: VALIDATE — Check the generated session against programming constraints.

Checks, one function each, run in this order by validate_session (AUD-6):
   0. DB-constraint mirror (NOT NULL / CHECK / column widths)      error
   1. Prilepin per-session volume per zone                         error > hard cap, else warning
   2. Weekly cumulative competition-lift rep budget                warning
   3. Intensity envelope (week ceiling / floor)                    error on comp lifts, else warning
   4. Reps per set per Prilepin zone (comp lifts)                  error >= 90 %, warning 80-90 %
   5. Athlete avoid list (exercise_preferences.avoid)              error
   6. Programming principle recommendations                        warning
   7. Warm-up ordering per lift family                             warning
   8. Accessory variety across the week                            warning
   9. Estimated session duration vs available time                 warning
  10. RPE target vs intensity                                      warning
  11. Fault-correction exercise coverage                           warning
  12. Strength-limiter coverage                                    warning
  13. Squat / pull load vs the week's strength curve (PLAN-3c)    warning
"""

from collections import Counter

from complexes import comp_reps_per_set, counts_as_competition_lift, reps_for_prilepin
from models import ValidationResult, WeekTarget

from shared.constants import (
    DEFAULT_SESSION_DURATION_MINUTES,
    EXERCISE_NAME_MAX_CHARS,
    INTENSITY_REFERENCE_MAX_CHARS,
    MAX_ACCESSORY_SESSIONS_PER_WEEK,
    MAX_RPE_TARGET,
    PRILEPIN_HARD_CAP_MULTIPLIER,
    PRILEPIN_PER_SET_SEVERITY,
    RPE_FLOOR_BY_INTENSITY,
    SESSION_DURATION_TOLERANCE,
    SQUAT_MAX_REFS,
    STORABLE_INTENSITY_PCT_MAX,
    STRENGTH_CURVE_TOLERANCE_PCT,
    SUPRAMAX_INTENSITY_WARN_PCT,
    WARMUP_INTENSITY_CUTOFF_PCT,
    WARMUP_VOLUME_EXCLUSION_PCT,
    WEEKLY_REP_BUDGET_TOLERANCE,
)
from shared.exercise_mapping import COMP_LIFT_REFS, is_accessory, is_competition_lift, is_warmup_set, lift_family
from shared.formulas import estimate_session_minutes
from shared.prilepin import get_prilepin_data, get_prilepin_zone

# Keywords used to detect whether a prescribed exercise addresses a strength limiter.
# Checked against the exercise name (lowercase). First keyword is used in warning text.
_LIMITER_KEYWORDS: dict[str, list[str]] = {
    "squat_limited":        ["squat"],
    "pull_limited":         ["pull", "deadlift", "row"],
    "overhead_limited":     ["press", "overhead", "jerk"],
    "jerk_limited":         ["jerk"],
    "clean_limited":        ["clean"],
    "positional_strength":  ["pause", "tempo", "slow"],
}


def _numeric_pct(ex: dict) -> float | None:
    """intensity_pct as float, or None when absent/non-numeric.

    Check 0 files the "not numeric" error; the later checks must not crash on
    the same value before the ValidationResult is returned (audit2-L3).
    """
    try:
        pct = ex.get("intensity_pct")
        return float(pct) if pct is not None else None
    except (TypeError, ValueError):
        return None


def _check_db_constraints(session_exercises: list[dict], errors: list[str]) -> None:
    """Check 0: DB-constraint mirror.

    session_exercises enforces NOT NULL sets/reps (CHECK >= 1), NOT NULL
    exercise_order (UNIQUE per session), and intensity_pct in (0, 120].
    Violations must fail HERE so generate's retry loop can fix them — otherwise
    the IntegrityError fires at save time, after every session was already paid
    for (AGT-M4, audit2-M1).
    """
    seen_orders: set = set()
    for ex in session_exercises:
        name = ex.get("exercise_name") or "exercise"
        # exercise_name VARCHAR(200) NOT NULL, intensity_reference VARCHAR(100),
        # rpe_target NUMERIC(3,1) — the three columns Check 0 originally missed
        # (AGT-L9). Same failure mode as the rest: the row is written only after
        # every session in the program has been generated and paid for.
        raw_name = ex.get("exercise_name") or ""
        if not raw_name.strip():
            errors.append("exercise_name is required (NOT NULL) — got an empty value")
        elif len(raw_name) > EXERCISE_NAME_MAX_CHARS:
            errors.append(
                f"{name[:40]}…: exercise_name is {len(raw_name)} chars, "
                f"max {EXERCISE_NAME_MAX_CHARS}"
            )
        ref = ex.get("intensity_reference")
        if ref is not None and len(str(ref)) > INTENSITY_REFERENCE_MAX_CHARS:
            errors.append(
                f"{name}: intensity_reference is {len(str(ref))} chars, "
                f"max {INTENSITY_REFERENCE_MAX_CHARS}"
            )
        rpe_raw = ex.get("rpe_target")
        if rpe_raw is not None:
            try:
                if abs(float(rpe_raw)) > MAX_RPE_TARGET:
                    errors.append(
                        f"{name}: rpe_target {rpe_raw} does not fit the column "
                        f"(max {MAX_RPE_TARGET}) — the RPE scale tops out at 10"
                    )
            except (TypeError, ValueError):
                errors.append(f"{name}: rpe_target {rpe_raw!r} is not numeric")
        for field in ("sets", "reps"):
            try:
                value = int(ex.get(field) or 0)
            except (TypeError, ValueError):
                value = 0
            if value < 1:
                errors.append(f"{name}: {field} must be an integer >= 1 (got {ex.get(field)!r})")
        pct_raw = ex.get("intensity_pct")
        if pct_raw is not None:
            try:
                pct_val = float(pct_raw)
                if pct_val <= 0 or pct_val > STORABLE_INTENSITY_PCT_MAX:
                    errors.append(
                        f"{name}: intensity_pct {pct_val:g} outside the storable range "
                        f"(0, {STORABLE_INTENSITY_PCT_MAX:g}] — use null for unloaded work"
                    )
            except (TypeError, ValueError):
                errors.append(f"{name}: intensity_pct {pct_raw!r} is not numeric")
        # exercise_order is NOT NULL — the parse-time coercion can produce
        # None ("one" → None) and an absent key slipped through (audit2-M1)
        order = ex.get("exercise_order")
        try:
            order_val = int(order) if order is not None and not isinstance(order, bool) else None
        except (TypeError, ValueError):
            order_val = None
        if order_val is None or order_val < 1:
            errors.append(f"{name}: exercise_order must be an integer >= 1 (got {order!r})")
        elif order_val in seen_orders:
            errors.append(
                f"duplicate exercise_order {order_val} — orders must be unique within the session"
            )
        else:
            seen_orders.add(order_val)


def _session_comp_lift_reps(session_exercises: list[dict]) -> dict[str, int]:
    """Working competition-lift reps per Prilepin zone for this session."""
    comp_lift_reps: dict[str, int] = {}
    for ex in session_exercises:
        # a complex counts by its competition-lift components (PLAN-3a)
        if not counts_as_competition_lift(ex):
            continue
        pct = _numeric_pct(ex)
        if not pct:
            continue
        # Warmup ramping isn't training volume: the prompt MANDATES 2-3 warmup
        # sets at 50-60% before each comp lift, and counting the 55-60 ones
        # against Prilepin/weekly working budgets made well-formed sessions
        # warn routinely (audit2-L2). Only the mandated band is excluded —
        # 61-65% working sets still count toward the 55-65 zone (audit3-M1).
        if pct <= WARMUP_VOLUME_EXCLUSION_PCT:
            continue
        zone = get_prilepin_zone(pct)
        if zone is None:
            continue
        try:
            total = int(ex.get("sets") or 0) * comp_reps_per_set(ex)
        except (TypeError, ValueError):
            continue  # Check 0 already errored on the malformed field
        comp_lift_reps[zone] = comp_lift_reps.get(zone, 0) + total
    return comp_lift_reps


def _check_prilepin_session_volume(comp_lift_reps: dict[str, int], errors: list[str],
                                   warnings: list[str]) -> None:
    """Check 1: Prilepin's per-session volume compliance.

    Prilepin's chart gives rep targets PER SESSION, not per week (70-80% zone:
    12-24 reps per session, optimal 18). The weekly total is managed via
    session_volume_share and volume_modifier in the plan step; here we only
    enforce the per-session ceiling.
    """
    for zone, session_total in comp_lift_reps.items():
        zone_data = get_prilepin_data(zone)
        if not zone_data:
            continue
        # Hard cap at 1.5× range_high to account for snatch variations that
        # all reference the same max (pause snatch, hang snatch, etc. each contribute
        # to the zone total). Prilepin's original chart counts the main competition
        # lift only; variations shift the effective ceiling upward.
        hard_cap = round(zone_data["total_reps_range_high"] * PRILEPIN_HARD_CAP_MULTIPLIER)
        if session_total > hard_cap:
            errors.append(
                f"Prilepin session volume excessive: {session_total} reps "
                f"in {zone}% zone (hard cap {hard_cap})"
            )
        elif session_total > zone_data["total_reps_range_high"]:
            warnings.append(
                f"Prilepin: {session_total} reps in {zone}% zone exceeds "
                f"Prilepin range max {zone_data['total_reps_range_high']} "
                f"(optimal {zone_data['optimal_total_reps']})"
            )


def _check_weekly_rep_budget(comp_lift_reps: dict[str, int], week_target: dict,
                             week_cumulative_reps: dict | None, warnings: list[str]) -> None:
    """Check 2: weekly cumulative rep budget (AGT-L3).

    Warn when the week's running comp-lift total blows past the plan's weekly
    budget by more than the tolerance — the LLM was told the remaining budget,
    so overshoot is a quality signal, not an error.
    """
    weekly_budget = week_target.get("total_competition_lift_reps") or 0
    if not weekly_budget:
        return
    prior_reps = sum((week_cumulative_reps or {}).values())
    week_total = prior_reps + sum(comp_lift_reps.values())
    if week_total > weekly_budget * WEEKLY_REP_BUDGET_TOLERANCE:
        warnings.append(
            f"Weekly comp-lift volume {week_total} reps exceeds the week's "
            f"budget of {weekly_budget} by more than "
            f"{WEEKLY_REP_BUDGET_TOLERANCE - 1:.0%}"
        )


def _check_intensity_envelope(session_exercises: list[dict], week_target: dict,
                              errors: list[str], warnings: list[str]) -> None:
    """Check 3: intensity envelope.

    The week ceiling is a competition-lift ceiling. Pulls/squats are routinely
    programmed above it (supramaximal pulls) whether they reference their own
    max or borrow the clean's, so only comp lifts hard-error here; non-comp
    lifts merely warn if implausibly high (A-L4).
    """
    intensity_ceiling = week_target.get("intensity_ceiling", 100)
    intensity_floor = week_target.get("intensity_floor", 0)
    for ex in session_exercises:
        pct = _numeric_pct(ex)
        if pct is None:
            continue
        comp_lift = counts_as_competition_lift(ex)
        if pct > intensity_ceiling:
            if comp_lift:
                errors.append(
                    f"{ex.get('exercise_name')} at {pct}% exceeds week ceiling {intensity_ceiling}%"
                )
            elif pct > SUPRAMAX_INTENSITY_WARN_PCT:
                warnings.append(
                    f"{ex.get('exercise_name')} at {pct}% is unusually high for a "
                    f"non-competition lift (supramaximal work expected up to "
                    f"~{SUPRAMAX_INTENSITY_WARN_PCT:.0f}%)"
                )
        # Below floor is only a warning for competition lifts.
        # Skip warm-up sets (≤ cutoff) — they are intentionally sub-floor.
        if pct < intensity_floor and pct > WARMUP_INTENSITY_CUTOFF_PCT and comp_lift:
            warnings.append(
                f"{ex.get('exercise_name')} at {pct}% is below week floor {intensity_floor}% "
                f"for competition lifts"
            )


def _check_reps_per_set(session_exercises: list[dict], errors: list[str], warnings: list[str]) -> None:
    """Check 4: reps-per-set compliance.

    Prilepin's table is for the classic lifts; a 3×3 @ 90% clean pull or a
    heavy squat triple is normal programming and must not trip it.
    """
    for ex in session_exercises:
        if not counts_as_competition_lift(ex):
            continue
        pct = _numeric_pct(ex) or 0
        # a complex: the largest competition-lift component (the Snatch ×1 in
        # Snatch + OHS 1+2), not the complex's 3 total reps (PLAN-3a)
        reps = reps_for_prilepin(ex)
        zone = get_prilepin_zone(pct)
        if zone is None:   # below the lowest zone: no per-set cap
            continue
        severity = PRILEPIN_PER_SET_SEVERITY.get(zone)
        data = get_prilepin_data(zone) if severity else None
        if not data or reps <= data["reps_per_set_high"]:
            continue
        cap = data["reps_per_set_high"]
        if severity == "error":
            errors.append(f"{ex.get('exercise_name')}: {reps} reps at {pct}% — "
                          f"Prilepin allows max {cap} reps/set above {zone.split('-')[0]}%")
        else:
            warnings.append(f"{ex.get('exercise_name')}: {reps} reps at {pct}% — "
                            f"Prilepin suggests max {cap} reps/set in {zone}% zone")


def _check_avoid_list(session_exercises: list[dict], athlete: dict, errors: list[str]) -> None:
    """Check 5: the athlete's avoid list (exercise_preferences.avoid)."""
    avoid_list = [
        name.lower().replace(" ", "_")
        for name in (athlete.get("exercise_preferences") or {}).get("avoid", [])
    ]
    for ex in session_exercises:
        name_norm = (ex.get("exercise_name") or "").lower().replace(" ", "_")
        if name_norm in avoid_list:
            errors.append(f"{ex.get('exercise_name')} is in athlete's avoid list")


def _check_principles(session_exercises: list[dict], active_principles: list[dict],
                      warnings: list[str]) -> None:
    """Check 6: programming principle recommendations."""
    for principle in active_principles:
        rec = principle.get("recommendation") or {}
        if isinstance(rec, str):
            continue  # skip text-only recommendations

        # (A `max_exercises_per_session` branch lived here; the extraction
        # schema never produces that key, so it was dead code — AUD-1.)
        if rec.get("competition_lifts_first") and session_exercises:
            first = session_exercises[0]
            if not counts_as_competition_lift(first):
                warnings.append(
                    f"First exercise is '{first.get('exercise_name')}', "
                    f"but principle requires competition lifts first"
                )


def _check_warmup_order(session_exercises: list[dict], warnings: list[str]) -> None:
    """Check 7: warm-up ordering per lift family.

    A warm-up may be a lighter variant (muscle snatch before snatch) — what
    matters is that every warm-up set of a family precedes that family's first
    working set. Warning only: the session is still usable.
    """
    first_working: dict[str, int] = {}
    ordered = sorted(session_exercises, key=lambda e: e.get("exercise_order") or 0)
    for ex in ordered:
        fam = lift_family(ex.get("intensity_reference"))
        if fam is None or not is_competition_lift(ex.get("exercise_name"), ex.get("intensity_reference")):
            continue
        if not is_warmup_set(ex.get("intensity_reference"), _numeric_pct(ex)):
            first_working.setdefault(fam, ex.get("exercise_order") or 0)
    for ex in ordered:
        fam = lift_family(ex.get("intensity_reference"))
        if (fam in first_working and is_warmup_set(ex.get("intensity_reference"), _numeric_pct(ex))
                and (ex.get("exercise_order") or 0) > first_working[fam]):
            warnings.append(
                f"{ex.get('exercise_name')}: warm-up set ordered after the {fam} family's first working set "
                f"(order {ex.get('exercise_order')} > {first_working[fam]})"
            )


def _check_accessory_variety(session_exercises: list[dict], week_already_prescribed: list[dict] | None,
                             warnings: list[str]) -> None:
    """Check 8: accessory variety across the week (DOG-1).

    A warning only — an accessory repeated a third time is a quality note, not
    worth a paid retry.
    """
    prior_acc = Counter(
        ex.get("exercise_name") for ex in (week_already_prescribed or []) if is_accessory(ex.get("exercise_name"))
    )
    for ex in session_exercises:
        name = ex.get("exercise_name")
        if is_accessory(name) and prior_acc.get(name, 0) >= MAX_ACCESSORY_SESSIONS_PER_WEEK:
            warnings.append(
                f"{name}: already prescribed in {prior_acc[name]} sessions this week "
                f"(max {MAX_ACCESSORY_SESSIONS_PER_WEEK} for an accessory)"
            )


def _check_duration(session_exercises: list[dict], athlete: dict, warnings: list[str]) -> None:
    """Check 9: estimated session duration vs the athlete's available time."""
    available_minutes = athlete.get("session_duration_minutes") or DEFAULT_SESSION_DURATION_MINUTES
    estimated_minutes = estimate_session_minutes(session_exercises)
    if estimated_minutes > available_minutes * SESSION_DURATION_TOLERANCE:
        warnings.append(
            f"Estimated duration {estimated_minutes:.0f} min exceeds "
            f"available {available_minutes} min"
        )


def _check_rpe_vs_intensity(session_exercises: list[dict], warnings: list[str]) -> None:
    """Check 10: RPE target vs intensity.

    High-intensity sets should carry a high RPE target — if the LLM assigns a
    low RPE to a heavy set it likely miscalibrated the prescription.
    """
    for ex in session_exercises:
        pct = _numeric_pct(ex) or 0
        rpe = ex.get("rpe_target")
        if rpe is None or pct == 0:
            continue
        try:
            rpe = float(rpe)
        except (TypeError, ValueError):
            continue
        upper = None
        for floor_pct, min_rpe in RPE_FLOOR_BY_INTENSITY:      # heaviest band first
            if pct >= floor_pct:
                if rpe < min_rpe:
                    band = f"≥{floor_pct:g}%" if upper is None else f"{floor_pct:g}–{upper:g}%"
                    warnings.append(
                        f"{ex.get('exercise_name')} at {pct}% has RPE target {rpe:.1f} — "
                        f"intensity {band} typically warrants RPE {min_rpe:.1f}+"
                    )
                break
            upper = floor_pct


def _check_fault_coverage(session_exercises: list[dict], athlete: dict,
                          fault_exercise_names: list[str] | None, warnings: list[str]) -> None:
    """Check 11: fault-correction exercise coverage.

    When the athlete has technical faults and fault-correction exercises were
    retrieved, warn if none of them appear in this session. Skipped when
    fault_exercise_names is None (not provided by the caller).
    """
    technical_faults = athlete.get("technical_faults") or []
    if not technical_faults or fault_exercise_names is None:
        return
    prescribed_lower = {(ex.get("exercise_name") or "").lower() for ex in session_exercises}
    fault_lower = {name.lower() for name in fault_exercise_names}
    if not prescribed_lower & fault_lower:
        warnings.append(
            f"Athlete has technical faults ({', '.join(technical_faults)}) "
            f"but no fault-correction exercises were selected this session"
        )


def _check_strength_limiters(session_exercises: list[dict], athlete: dict, warnings: list[str]) -> None:
    """Check 12: strength limiter coverage.

    Keyword matching against exercise names — not exhaustive, but catches the
    common case of a squat/pull/overhead limiter with no relevant work.
    """
    strength_limiters = athlete.get("strength_limiters") or []
    if not strength_limiters:
        return
    prescribed_names_lower = [(ex.get("exercise_name") or "").lower() for ex in session_exercises]
    for limiter in strength_limiters:
        keywords = _LIMITER_KEYWORDS.get(limiter, [])
        if not keywords:
            continue
        if not any(kw in name for kw in keywords for name in prescribed_names_lower):
            warnings.append(
                f"Strength limiter '{limiter}' not addressed — "
                f"consider adding {keywords[0]}-focused work"
            )



def strength_category(ex: dict) -> str | None:
    """"squat" (loaded off a squat max), "pull" (off a competition lift), else None.
    Complexes and overhead squats are excluded — they are not strength work."""
    if ex.get("complex"):
        return None
    name = (ex.get("exercise_name") or "").lower()
    ref = ex.get("intensity_reference")
    if "squat" in name and "overhead" not in name and ref in SQUAT_MAX_REFS:
        return "squat"
    is_pull = ("pull" in name or "deadlift" in name) and "pull-up" not in name and "pullup" not in name
    if is_pull and ref in COMP_LIFT_REFS:
        return "pull"
    return None


def _check_strength_curve(session_exercises: list[dict], week_target: dict, warnings: list[str]) -> None:
    """Check 13: squats / pulls vs the week's strength-curve band (PLAN-3c).

    Warm-up sets are skipped; a load more than STRENGTH_CURVE_TOLERANCE_PCT
    outside the band warns."""
    bands = (week_target or {}).get("strength_targets") or {}
    for ex in session_exercises:
        cat = strength_category(ex)
        band = bands.get(cat) if cat else None
        pct = _numeric_pct(ex)
        if not band or pct is None or pct <= WARMUP_INTENSITY_CUTOFF_PCT:
            continue
        lo, hi = band["floor"] - STRENGTH_CURVE_TOLERANCE_PCT, band["ceiling"] + STRENGTH_CURVE_TOLERANCE_PCT
        if not lo <= pct <= hi:
            warnings.append(
                f"{ex.get('exercise_name')} at {pct}% is outside this week's {cat} band "
                f"{band['floor']}–{band['ceiling']}%"
            )

def storable_errors(session_exercises: list[dict], athlete: dict) -> list[str]:
    """The errors that keep a session out of the database however its other
    checks went: a DB-constraint violation (the INSERT would fail) or an
    exercise on the athlete's avoid list. A failed candidate without them can be
    saved flagged when retries run out (generate_session_with_retries)."""
    errors: list[str] = []
    if not session_exercises:
        return ["Session has no exercises"]
    _check_db_constraints(session_exercises, errors)
    _check_avoid_list(session_exercises, athlete, errors)
    return errors


def validate_session(
    session_exercises: list[dict],
    week_target: dict | WeekTarget,
    active_principles: list[dict],
    athlete: dict,
    week_cumulative_reps: dict | None = None,
    fault_exercise_names: list[str] | None = None,
    week_already_prescribed: list[dict] | None = None,
) -> ValidationResult:
    """Validate a generated session against all programming constraints.

    Runs checks 0–12 (module docstring) in order; each appends to the shared
    errors / warnings lists, so their order is the check order.

    Args:
        session_exercises: LLM-generated exercise list for this session
        week_target: WeekTarget dict (intensity_floor, intensity_ceiling, etc.)
        active_principles: programming_principles rows
        athlete: athletes row (for session_duration_minutes, exercise_preferences)
        week_cumulative_reps: {zone_key: total_reps} already prescribed earlier
                               in the same week; None on the first session.
        fault_exercise_names: flat list of exercise names known to address the athlete's
                               technical faults (from retrieval_context.fault_exercises).
                               If None, fault-coverage check is skipped.
        week_already_prescribed: exercises prescribed earlier in the week
                               (accessory-variety check).

    Returns:
        ValidationResult with is_valid, errors, warnings, session_comp_reps.
    """
    # Guard: empty session is always invalid
    if not session_exercises:
        return ValidationResult(
            is_valid=False,
            errors=["Session has no exercises — LLM returned an empty list"],
            warnings=[],
            session_comp_reps={},
        )

    # Normalize week_target to plain dict if it's a WeekTarget dataclass
    if not isinstance(week_target, dict):
        from dataclasses import asdict
        week_target = asdict(week_target)

    errors: list[str] = []
    warnings: list[str] = []
    _check_db_constraints(session_exercises, errors)
    comp_lift_reps = _session_comp_lift_reps(session_exercises)
    # Prilepin's per-session zone caps belong to the Prilepin table; under the
    # Medvedev table the weekly budget (check 2) governs volume (PLAN-3d).
    if (week_target or {}).get("volume_table", "prilepin") == "prilepin":
        _check_prilepin_session_volume(comp_lift_reps, errors, warnings)
    _check_weekly_rep_budget(comp_lift_reps, week_target, week_cumulative_reps, warnings)
    _check_intensity_envelope(session_exercises, week_target, errors, warnings)
    _check_reps_per_set(session_exercises, errors, warnings)
    _check_avoid_list(session_exercises, athlete, errors)
    _check_principles(session_exercises, active_principles, warnings)
    _check_warmup_order(session_exercises, warnings)
    _check_accessory_variety(session_exercises, week_already_prescribed, warnings)
    _check_duration(session_exercises, athlete, warnings)
    _check_rpe_vs_intensity(session_exercises, warnings)
    _check_fault_coverage(session_exercises, athlete, fault_exercise_names, warnings)
    _check_strength_limiters(session_exercises, athlete, warnings)
    _check_strength_curve(session_exercises, week_target, warnings)

    return ValidationResult(
        is_valid=len(errors) == 0,
        errors=errors,
        warnings=warnings,
        session_comp_reps=comp_lift_reps,
    )
