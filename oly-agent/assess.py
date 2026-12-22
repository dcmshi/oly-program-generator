# oly-agent/assess.py
"""
Step 1: ASSESS — Gather athlete context from the database.

Queries the athlete profile, active goal, current maxes, previous program,
and recent training logs to build an AthleteContext object.
"""

import logging
from datetime import date, timedelta
from typing import TypedDict

# Make shared/ importable when running from oly-agent/ or the repo root
from demographics import age_band, age_from_dob
from models import AthleteContext
from weight_resolver import build_maxes_dict

from shared.constants import (
    COLD_START_MAX_RECENCY_DAYS,
    MAX_PREVIOUS_PROGRAM_EXERCISES,
    MAX_PREVIOUS_PROGRAM_TOP_SETS,
    SQUAT_MAX_REFS,
)
from shared.db import fetch_all, fetch_one
from shared.exercise_mapping import CLEAN_MAX_REFS, COMP_LIFT_REFS, to_intensity_ref
from shared.formulas import round_kg
from shared.timeutil import today_in_tz

logger = logging.getLogger(__name__)

# Typical ratios for estimating missing maxes from competition lifts.
# Stored as max_type='estimated'; replaced by real data as athlete logs.
class EstimationRatio(TypedDict):
    reference: str
    ratio: float


MAX_ESTIMATION_RATIOS: dict[str, EstimationRatio] = {
    "front_squat":     {"reference": "clean_and_jerk", "ratio": 1.10},
    "back_squat":      {"reference": "clean_and_jerk", "ratio": 1.30},
    "clean_pull":      {"reference": "clean_and_jerk", "ratio": 1.10},
    "clean_deadlift":  {"reference": "clean_and_jerk", "ratio": 1.20},
    "push_press":      {"reference": "clean_and_jerk", "ratio": 0.75},
    "snatch_pull":     {"reference": "snatch",          "ratio": 1.15},
    "snatch_deadlift": {"reference": "snatch",          "ratio": 1.25},
    "overhead_squat":  {"reference": "snatch",          "ratio": 0.90},
    # clean/jerk are first-class intensity_references (COMP_LIFT_REFS) the LLM
    # can prescribe against, but without a max source or ratio they resolved to
    # NULL kg — the athlete saw a % with no weight (audit5-L4). The C&J total is
    # gated by the weaker of the two, so each ≈ the C&J max.
    "clean":           {"reference": "clean_and_jerk", "ratio": 1.02},
    "jerk":            {"reference": "clean_and_jerk", "ratio": 1.0},
    # A strict barbell row (Pendlay) for a lifter sits around 55–65 % of the
    # clean & jerk; conservative until the athlete records one.
    "barbell_row":     {"reference": "clean_and_jerk", "ratio": 0.60},
}


def assess(athlete_id: int, conn) -> AthleteContext:
    """Build an AthleteContext for the given athlete_id.

    Args:
        athlete_id: Primary key in the athletes table.
        conn: Open psycopg2 connection.

    Returns:
        AthleteContext with all fields populated (None where no data exists).

    Raises:
        ValueError if the athlete is not found.
    """
    # ── Profile ────────────────────────────────────────────────
    athlete = fetch_one(conn, "SELECT * FROM athletes WHERE id = %s", (athlete_id,))
    if not athlete:
        raise ValueError(f"Athlete {athlete_id} not found")

    # ── Active goal ────────────────────────────────────────────
    active_goal = fetch_one(
        conn,
        """
        SELECT * FROM athlete_goals
        WHERE athlete_id = %s AND is_active = TRUE
        ORDER BY priority LIMIT 1
        """,
        (athlete_id,),
    )

    # ── Current maxes ──────────────────────────────────────────
    max_rows = fetch_all(
        conn,
        """
        SELECT e.name, e.movement_family, am.weight_kg, am.date_achieved, am.rpe
        FROM athlete_maxes am
        JOIN exercises e ON am.exercise_id = e.id
        WHERE am.athlete_id = %s AND am.max_type = 'current'
        """,
        (athlete_id,),
    )
    maxes = build_maxes_dict(max_rows)
    recorded_maxes = dict(maxes)  # DB-recorded only, before the estimation merge (audit5-L3)

    # ── Fill in missing maxes via estimation ───────────────────
    estimated = estimate_missing_maxes(maxes)
    for exercise, estimated_kg in estimated.items():
        maxes[exercise] = estimated_kg
    if estimated:
        logger.info(f"Estimated {len(estimated)} missing maxes from competition lifts")
        if len(estimated) > 3:
            logger.warning(
                f"Athlete {athlete_id} has {len(estimated)} estimated maxes — "
                "program weights will be approximate. Consider testing more lifts before programming."
            )

    # ── Previous program ───────────────────────────────────────
    previous_program = fetch_one(
        conn,
        """
        SELECT id, phase, duration_weeks, outcome_summary, end_date
        FROM generated_programs
        WHERE athlete_id = %s AND status = 'completed'
        ORDER BY updated_at DESC LIMIT 1
        """,
        (athlete_id,),
    )
    if previous_program and previous_program.get("id") is not None:
        # What the block contained, not only how it went (DOG-1e): the prompt
        # used to show outcome metrics alone, so the next block could not
        # continue from — or deliberately move away from — what was trained.
        previous_program["structure"] = summarize_program_structure(conn, previous_program["id"])

    # One "today" — the athlete's — for the log window, the meet countdown, age
    # and max recency; the server's calendar is a day off across midnight (BUG-22).
    today = today_in_tz(athlete.get("timezone"))

    # ── Recent training logs (last 14 days) ────────────────────
    cutoff = today - timedelta(days=14)
    recent_logs = fetch_all(
        conn,
        """
        SELECT tle.exercise_name, tle.weight_kg, tle.sets_completed,
               tle.rpe, tle.make_rate, tl.log_date
        FROM training_log_exercises tle
        JOIN training_logs tl ON tle.log_id = tl.id
        WHERE tl.athlete_id = %s AND tl.log_date >= %s
        ORDER BY tl.log_date DESC
        """,
        (athlete_id, cutoff),
    )

    # ── Weeks to competition ───────────────────────────────────
    weeks_to_competition = None
    if active_goal and active_goal.get("competition_date"):
        delta = active_goal["competition_date"] - today
        if delta.days < 0:
            # A stale goal must not read as "competition this week" on every
            # generation forever (AGT-M2) — plan as if no competition is set.
            logger.warning(
                f"Goal competition_date {active_goal['competition_date']} is in the past — "
                "ignoring for planning. Update or clear the goal."
            )
        else:
            weeks_to_competition = delta.days // 7

    logger.info(
        f"Assessed athlete {athlete_id} ({athlete['name']}): "
        f"level={athlete['level']}, maxes={list(maxes.keys())}, "
        f"goal={active_goal['goal'] if active_goal else 'none'}, "
        f"weeks_to_comp={weeks_to_competition}"
    )

    return AthleteContext(
        athlete=athlete,
        level=athlete["level"],
        maxes=maxes,
        active_goal=active_goal,
        previous_program=previous_program,
        recent_logs=recent_logs,
        technical_faults=list(athlete.get("technical_faults") or []),
        injuries=list(athlete.get("injuries") or []),
        # `or 4`, not .get(..., 4): the column is nullable, so a SQL NULL makes
        # .get return None (the key exists) → TypeErrors downstream (A-L3).
        sessions_per_week=athlete.get("sessions_per_week") or 4,
        weeks_to_competition=weeks_to_competition,
        recorded_maxes=recorded_maxes,
        recent_tested_maxes=has_recent_tested_maxes(max_rows, today),
        **athlete_demographics(athlete, today),
    )



def has_recent_tested_maxes(max_rows: list[dict], today: date,
                            days: int = COLD_START_MAX_RECENCY_DAYS) -> bool:
    """True when the athlete has a recorded snatch max AND a clean or C&J max
    dated within `days` of today (PLAN-3b) — the maxes a first program's
    weights come from are then tested, not guessed."""
    recent: set[str] = set()
    for r in max_rows or []:
        achieved = r.get("date_achieved")
        if isinstance(achieved, str):
            try:
                achieved = date.fromisoformat(achieved[:10])
            except ValueError:
                continue
        if achieved is None or (today - achieved).days > days:
            continue
        recent.add(to_intensity_ref(r.get("name") or ""))
    return "snatch" in recent and bool(recent & CLEAN_MAX_REFS)

def athlete_demographics(athlete: dict, today: date | None = None) -> dict:
    """AthleteContext demographic fields from an athletes row (AUD-5).

    Age comes from ``date_of_birth`` in the athlete's timezone — the ``age``
    column is retired and never read. Blank fields map to None.
    """
    if today is None:
        today = today_in_tz(athlete.get("timezone"))
    age = age_from_dob(athlete.get("date_of_birth"), today)
    bodyweight = athlete.get("bodyweight_kg")
    return {
        "biological_sex": athlete.get("biological_sex") or None,
        "age_years": age,
        "age_band": age_band(age),
        "bodyweight_kg": float(bodyweight) if bodyweight is not None else None,
        "weight_class": athlete.get("weight_class") or None,
    }


def summarize_program_structure(conn, program_id: int) -> dict:
    """Movement mix of a completed program for the Previous Program prompt block.

    Returns ``{"cycles": [{"label", "weeks"}], "most_used": [{"exercise_name",
    "sessions"}], "last_week_top_sets": [{"exercise_name", "intensity_pct",
    "absolute_weight_kg", "intensity_reference"}]}`` — the session labels in
    week order (an imported coach sheet carries its cycle names, a generated
    program its template names), the most-prescribed exercises by session
    count, and the heaviest competition-lift / squat sets of the final week.
    """
    cycles = fetch_all(
        conn,
        """
        SELECT split_part(session_label, ' · ', 1) AS label,
               min(week_number) AS first_week, max(week_number) AS last_week
        FROM program_sessions
        WHERE program_id = %s AND session_label IS NOT NULL
        GROUP BY split_part(session_label, ' · ', 1)
        ORDER BY min(week_number), min(day_number)
        """,
        (program_id,),
    )
    most_used = fetch_all(
        conn,
        """
        SELECT se.exercise_name, count(DISTINCT ps.id) AS sessions
        FROM session_exercises se
        JOIN program_sessions ps ON ps.id = se.session_id
        WHERE ps.program_id = %s
        GROUP BY se.exercise_name
        ORDER BY sessions DESC, count(*) DESC, se.exercise_name
        LIMIT %s
        """,
        (program_id, MAX_PREVIOUS_PROGRAM_EXERCISES),
    )
    top_sets = fetch_all(
        conn,
        """
        SELECT se.exercise_name, se.intensity_reference,
               max(se.intensity_pct) AS intensity_pct,
               max(se.absolute_weight_kg) AS absolute_weight_kg
        FROM session_exercises se
        JOIN program_sessions ps ON ps.id = se.session_id
        WHERE ps.program_id = %s
          AND ps.week_number = (SELECT max(week_number) FROM program_sessions WHERE program_id = %s)
          AND se.intensity_pct IS NOT NULL
          AND se.intensity_reference = ANY(%s)
        GROUP BY se.exercise_name, se.intensity_reference
        ORDER BY max(se.intensity_pct) DESC, se.exercise_name
        LIMIT %s
        """,
        (program_id, program_id, sorted(COMP_LIFT_REFS) + list(SQUAT_MAX_REFS), MAX_PREVIOUS_PROGRAM_TOP_SETS),
    )
    return {
        "cycles": [
            {"label": r["label"], "weeks": (r["first_week"], r["last_week"])} for r in cycles
        ],
        "most_used": [dict(r) for r in most_used],
        "last_week_top_sets": [dict(r) for r in top_sets],
    }


def estimate_missing_maxes(known_maxes: dict[str, float]) -> dict[str, float]:
    """Estimate missing maxes from known competition lift maxes.

    Returns: {exercise_ref: estimated_kg}
    """
    estimated = {}
    for exercise, config in MAX_ESTIMATION_RATIOS.items():
        if exercise not in known_maxes:
            ref_max = known_maxes.get(config["reference"])
            if ref_max:
                estimated[exercise] = round_kg(ref_max * config["ratio"])
    return estimated
