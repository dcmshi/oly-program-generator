# oly-agent/max_test.py
"""
The max-test session that closes a peaking block, split out of orchestrator.py
(REFAC-1). Deterministic — no LLM call: progressive singles to a max attempt
on the snatch and the clean & jerk, built off the athlete's current maxes.
"""

from models import AthleteContext

from shared.formulas import round_kg

MAX_TEST_LABEL = "Max Testing — Snatch & Clean & Jerk"


def compute_peak_week(weekly_targets):
    """The last non-deload week's number, or None when every week is a deload.

    A 1-week realization is entirely taper/deload — bolting a work-up-to-100%
    max-test session onto it, days before the meet, is exactly wrong
    (audit5-L5). None signals the caller to skip the max test.
    """
    working = [wt.week_number for wt in weekly_targets if not wt.is_deload]
    return max(working) if working else None


def compute_max_test_day(session_templates, sessions_per_week: int) -> int:
    """Day number for the max-test session: one past the LAST templated day.

    sessions_per_week + 1 is wrong when the template distribution falls back to
    a different frequency (e.g. spw=2 → 3-day fallback stores days 1–3), where
    it collides with UNIQUE(program_id, week_number, day_number) and aborts a
    fully-generated program at save time (AGT-H1).
    """
    days = [t.day_number for t in session_templates]
    return (max(days) if days else sessions_per_week) + 1



def build_max_test_session(
    athlete_context: AthleteContext,
    exercise_lookup: dict,
) -> list[dict]:
    """Build a deterministic warmup-to-max session for snatch and clean & jerk.

    No LLM call needed — the structure is fixed by convention:
    progressive singles ending in a max attempt (is_max_attempt=True) for each lift.
    """
    # (intensity_pct, reps, rest_seconds, rpe_target, is_max_attempt)
    PROGRESSION = [
        (50,  3, 90,  5.0, False),
        (60,  2, 90,  6.0, False),
        (70,  2, 120, 7.0, False),
        (77,  1, 180, 7.5, False),
        (83,  1, 180, 8.0, False),
        (88,  1, 240, 8.5, False),
        (93,  1, 240, 9.0, False),
        (97,  1, 300, 9.5, False),
        (100, 1, 300, 10.0, True),
    ]

    # Intentionally uses CURRENT maxes, not effective/projected targets (A-L6):
    # a max test works up to 100% of the athlete's actual 1RM to attempt a new PR.
    # Building the ramp off a projected goal they haven't hit yet would prescribe
    # warm-ups above their real max.
    snatch_max = athlete_context.maxes.get("snatch", 0)
    cj_max     = athlete_context.maxes.get("clean_and_jerk", 0)
    snatch_id  = exercise_lookup.get("snatch")
    cj_id      = exercise_lookup.get("clean & jerk")

    exercises = []
    order = 1

    for pct, reps, rest, rpe, is_max in PROGRESSION:
        exercises.append({
            "exercise_order": order,
            "exercise_name": "Snatch",
            "exercise_id": snatch_id,
            "sets": 1,
            "reps": reps,
            "intensity_pct": float(pct),
            "intensity_reference": "snatch",
            "absolute_weight_kg": round_kg(snatch_max * pct / 100) if snatch_max else None,
            "rpe_target": rpe,
            "rest_seconds": rest,
            "is_max_attempt": is_max,
            "selection_rationale": (
                "Snatch max attempt — log the weight you hit as your new max."
                if is_max else
                f"Snatch build-up at {pct}% toward max attempt."
            ),
            "source_principle_ids": [],
            "source_chunk_ids": [],
        })
        order += 1

    for pct, reps, rest, rpe, is_max in PROGRESSION:
        exercises.append({
            "exercise_order": order,
            "exercise_name": "Clean & Jerk",
            "exercise_id": cj_id,
            "sets": 1,
            "reps": reps,
            "intensity_pct": float(pct),
            "intensity_reference": "clean_and_jerk",
            "absolute_weight_kg": round_kg(cj_max * pct / 100) if cj_max else None,
            "rpe_target": rpe,
            "rest_seconds": rest,
            "is_max_attempt": is_max,
            "selection_rationale": (
                "Clean & Jerk max attempt — log the weight you hit as your new max."
                if is_max else
                f"Clean & Jerk build-up at {pct}% toward max attempt."
            ),
            "source_principle_ids": [],
            "source_chunk_ids": [],
        })
        order += 1

    return exercises
