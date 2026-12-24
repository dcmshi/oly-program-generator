# shared/exercise_mapping.py
"""
Exercise name → intensity_reference mapping and competition lift sets.

Single source of truth used by weight_resolver, validate, and feedback modules.
"""

import re

from shared.constants import SQUAT_MAX_REFS, WARMUP_VOLUME_EXCLUSION_PCT

# Maps canonical DB exercise names to the intensity_reference key used by the agent.
# The LLM outputs intensity_reference; the agent uses it to look up athlete maxes.
EXERCISE_NAME_TO_INTENSITY_REF: dict[str, str] = {
    "Snatch":            "snatch",
    "Clean & Jerk":      "clean_and_jerk",
    "Clean":             "clean",
    "Back Squat":        "back_squat",
    "Front Squat":       "front_squat",
    "Snatch Pull":       "snatch_pull",
    "Clean Pull":        "clean_pull",
    "Snatch Deadlift":   "snatch_deadlift",
    "Clean Deadlift":    "clean_deadlift",
    "Push Press":        "push_press",
    "Overhead Squat":    "overhead_squat",
    "Jerk":              "jerk",
    # Accessories with a max worth tracking. Both rows share one reference so a
    # "Barbell Row" max loads a Pendlay Row prescription too (the model can
    # now give rows a percentage instead of intensity_reference "none").
    "Barbell Row":       "barbell_row",
    "Pendlay Row":       "barbell_row",
}

# Competition lift intensity_reference values — used for Prilepin volume counting,
# intensity floor warnings, and competition-lifts-first principle checking.
# `jerk` is one of them (BUG-31): without it a jerk loaded off the jerk max
# escaped the ceiling, reps-per-set, Prilepin, volume and warm-up rules.
COMP_LIFT_REFS: frozenset[str] = frozenset({"snatch", "clean_and_jerk", "clean", "jerk"})
# References whose max is a clean max (a jerk max is not): with a snatch, they
# make an athlete's maxes "recently tested" (assess.has_recent_tested_maxes).
CLEAN_MAX_REFS: frozenset[str] = frozenset({"clean_and_jerk", "clean"})

# With athletes.olympic_lifting_experience set, a principle that recommends
# avoiding a competition lift *and* is gated on novice level or training age
# (the "learn the basics first" rules: 5073, 5074, 5079, 1829 …) is skipped.
# Bans gated on phase, injury or movement (transition months, knee rehab)
# still apply.
COMP_LIFT_AVOID_NAMES: frozenset[str] = frozenset({
    "snatch", "clean_and_jerk", "clean and jerk", "clean & jerk", "clean", "jerk",
    "full snatch", "full clean", "olympic lifts", "competition lifts", "classic lifts",
})  # moved from shared/constants.py (CLEAN-1: a vocabulary, not a number)

# The full classic lifts by catalogue name (lowercase) — not their power / hang /
# muscle variants. Their reps per set follow CLASSIC_LIFT_REPS_PER_SET.
CLASSIC_LIFT_NAMES: frozenset[str] = frozenset({"snatch", "clean", "jerk", "clean & jerk", "split jerk"})


def is_classic_lift(exercise_name) -> bool:
    return (exercise_name or "").strip().lower() in CLASSIC_LIFT_NAMES


def to_intensity_ref(name: str) -> str:
    """Normalize a display exercise name to its intensity_reference key.

    "Clean & Jerk" -> "clean_and_jerk"; unmapped names fall back to
    snake_case. Every module that compares display-name-keyed data against
    intensity-reference-keyed data (maxes snapshots, deltas) must use this
    one function — build_maxes_dict and compute_outcome diverging on the
    fallback is exactly how maxes_delta silently broke.
    """
    ref = EXERCISE_NAME_TO_INTENSITY_REF.get(name)
    if ref is None:
        ref = name.lower().replace(" ", "_").replace("&", "and")
    return ref

# Words that mark a derivative of a competition lift — pulls, deadlifts, squats,
# presses, balances, the supramaximal jerk dips and recoveries — which coaches
# routinely prescribe as a percentage of the snatch / clean / C&J / jerk max
# (Clean Pull @ 90% of clean) without the row being a competition lift. They
# match from a word start, so "Narrow Grip Snatch" holds no "row", and "Squat
# Snatch / Clean / Jerk" is the full lift, not a squat (BUG-70). "Pause Jerk
# (in dip)" is still a jerk.
NON_COMP_LIFT_NAME_RE = re.compile(
    r"\b(?:pull|deadlift|extension|press|balance|rdl|rows?\b|good morning|shrug|carry"
    r"|squat(?!\s+(?:snatch|clean|jerk)\b(?!\s+grip))"
    r"|jerk\s+(?:dip|drive|recover|support))",
    re.I,
)


_MAIN_WORK_MARKERS = ("snatch", "clean", "jerk", "squat", "pull", "deadlift")


# Movement family from an exercise name: (pattern, family), first match wins.
# The accessory families come first and are word-bounded (DOG-2g). That way a
# "Snatch Grip Romanian Deadlift" is a hinge, a "Pull-Up" a row, and "Jumping
# Squat" a jump, matching how migration 0023 catalogued them. The lift
# families keep their old substring match, so "Snatch Pull" stays snatch
# family and "Clean Deadlift" clean.
MOVEMENT_FAMILY_PATTERNS: tuple[tuple[re.Pattern, str], ...] = tuple(
    (re.compile(p, re.I), fam) for p, fam in (
        (r"\b(good mornings?|back extensions?|hyperextensions?|reverse hyper\w*|glute[- ]ham|romanian"
         r"|rdls?|stiff[- ]leg\w*)\b", "hinge"),
        (r"\b(rows?|pull[- ]?ups?|chin[- ]?ups?|pull ?downs?|rear delt\w*|face pulls?)\b", "row"),
        (r"\b(planks?|sit[- ]?ups?|leg raises?|hollow (holds?|rocks?)|ab wheel|rollouts?|crunch\w*|pallof)\b", "core"),
        (r"\b(carr(y|ies)|farmer\w*|yoke)\b", "carry"),
        (r"\b(box jumps?|broad jumps?|depth jumps?|vertical jumps?|jumping|bound(s|ing)?|hops?|hopping)\b",
         "plyometric"),
        (r"snatch", "snatch"),
        (r"clean", "clean"),
        (r"jerk", "jerk"),
        (r"squat|\blunges?\b|\bstep[- ]?ups?\b", "squat"),
        (r"press|\bdips?\b|\btriceps\b|\bpush[- ]?ups?\b", "press"),
        (r"pull|deadlift|\bshrugs?\b", "pull"),
    )
)
ACCESSORY_FAMILIES: frozenset[str] = frozenset({"hinge", "row", "core", "carry", "plyometric"})


def infer_movement_family(exercise_name) -> str | None:
    """The `movement_family` enum value an exercise name implies, or None when
    it names no movement ("Chapter 15", "Course Corrections")."""
    name = exercise_name or ""
    for pattern, family in MOVEMENT_FAMILY_PATTERNS:
        if pattern.search(name):
            return family
    return None


OLYMPIC_LIFT_FAMILIES: frozenset[str] = frozenset({"snatch", "clean", "jerk"})
# Soviet-translation shorthand ("P. Sn.", "Cl. pu.", "C&J") that the substring
# patterns above don't match.
_OLYMPIC_LIFT_ABBREV = re.compile(r"\b(sn|cl|je)\.|\bc\s*&\s*j\b", re.I)


def is_olympic_lift_work(exercise_name) -> bool:
    """True when an exercise name is snatch, clean or jerk work: the lift, a
    variant, a pull or a complex, by name or by its translated abbreviation."""
    name = exercise_name or ""
    return infer_movement_family(name) in OLYMPIC_LIFT_FAMILIES or bool(_OLYMPIC_LIFT_ABBREV.search(name))


def needs_blocks(exercise_name) -> bool:
    """True for a lift from blocks ("Block Snatch (knee)", "Power Snatch from
    Blocks (knee)"). `retrieve` drops these for an athlete whose equipment has
    no blocks (DOG-2n)."""
    return "block" in (exercise_name or "").lower()


def is_accessory(exercise_name) -> bool:
    """True for supporting work that is neither a competition lift nor a squat
    or pull (back extension, press, row, RDL, core …) — the pool the weekly
    accessory-variety rule applies to (MAX_ACCESSORY_SESSIONS_PER_WEEK)."""
    name = (exercise_name or "").lower()
    return bool(name) and not any(m in name for m in _MAIN_WORK_MARKERS)


def is_competition_lift(exercise_name, intensity_reference) -> bool:
    """True for a snatch / clean / jerk / C&J and their power, hang, block,
    pause, muscle … variants: the rows Prilepin's chart, the week's intensity
    ceiling and the weekly comp-lift rep budget are about.

    Keyed on the exercise, not only on the max it borrows: a Clean Pull whose
    percentage refers to the clean max (`intensity_reference="clean"`) is
    still a pull. Deciding by reference alone made the validator reject
    3×3 @ 90% pulls and 88% pulls "above the ceiling", and the generator's
    retries then dropped the pulls altogether (DOG-1 finding).
    """
    if intensity_reference not in COMP_LIFT_REFS:
        return False
    return not NON_COMP_LIFT_NAME_RE.search(exercise_name or "")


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


def lift_family(intensity_reference) -> str | None:
    """'snatch', 'clean' or 'jerk' for a competition-lift reference, else None.
    Warm-up ordering is per family: a muscle snatch or power snatch at 45–60 %
    is a valid warm-up for the snatch, a power clean for the clean & jerk. Work
    off the jerk max is its own family: a jerk's warm-ups rightly come after
    the session's working cleans (BUG-31)."""
    if intensity_reference in ("snatch", "jerk"):
        return intensity_reference
    if intensity_reference in ("clean", "clean_and_jerk"):
        return "clean"
    return None


def is_warmup_set(intensity_reference, intensity_pct) -> bool:
    """True if this prescription is one of the mandated warmup ramp sets.

    The generate prompt requires 2-3 sets at 50-60% before each competition
    lift, and validate.py already excludes that band from Prilepin and weekly
    volume for exactly this reason. Keying off the structure — competition lift
    at or below WARMUP_VOLUME_EXCLUSION_PCT — is what makes the UI's "Warmup"
    badge trustworthy; it used to substring-match `selection_rationale`, so it
    fired on prose like "not a warmup priority" and vanished whenever the
    generator reworded (FE-L5).

    Note validate.py's *intensity floor* check uses the wider
    WARMUP_INTENSITY_CUTOFF_PCT (65%) instead. That is a separate question —
    "is this set too light to warn about" — not "is this a warmup".
    """
    if intensity_reference not in COMP_LIFT_REFS or intensity_pct is None:
        return False
    try:
        return float(intensity_pct) <= WARMUP_VOLUME_EXCLUSION_PCT
    except (TypeError, ValueError):
        return False
