# oly-agent/coach_rubric.py
"""The coach's pairwise rubric (FEAT-6, AGENT-0c).

Each criterion is judged A / tie / B between two programs, plus an overall
preference — pairwise, not 1–5, because a coach agrees with themselves far
more on "which is better" than on an absolute score (judge survey, 2411.15594).
The keys are stored in `coach_labels.criteria`; never rename one without
migrating the rows.
"""

COACH_RUBRIC: tuple[tuple[str, str, str], ...] = (
    ("progression", "Progression across the block",
     "Volume and intensity move week to week the way the phase calls for; the deload is a real drop."),
    ("selection", "Exercise selection",
     "The lifts fit the athlete's faults, limiters and level; nothing is there without a reason."),
    ("dosing", "Volume and intensity",
     "Sets, reps and percentages suit the level and phase; no session is far too heavy or too light."),
    ("variety", "Variety without drift",
     "Main lifts stay consistent enough to progress; accessories rotate; no week-to-week wandering."),
    ("feasibility", "Session feasibility",
     "Each session can be done in the time with sensible order, rest and fatigue."),
    ("warmups_deload", "Warm-ups and recovery",
     "Warm-up ramps before the heavy lifts; recovery and deload weeks where they belong."),
)

COACH_RUBRIC_KEYS: tuple[str, ...] = tuple(k for k, _, _ in COACH_RUBRIC)
CHOICES: tuple[str, ...] = ("a", "tie", "b")


def canonical_pair(left_id: int, right_id: int, choices: dict[str, str]) -> tuple[int, int, dict[str, str], bool]:
    """(program_a_id, program_b_id, choices in a/b terms, shown_a_left) for a
    form that showed `left_id` on the left: choices arrive as left / tie /
    right and are stored against the lower id as A."""
    if left_id == right_id:
        raise ValueError("compare two different programs")
    a_left = left_id < right_id
    flip = {"left": "a" if a_left else "b", "right": "b" if a_left else "a", "tie": "tie"}
    out = {}
    for key, v in choices.items():
        if v not in flip:
            raise ValueError(f"{key}: {v!r} is not left / tie / right")
        out[key] = flip[v]
    a, b = sorted((left_id, right_id))
    return a, b, out, a_left
