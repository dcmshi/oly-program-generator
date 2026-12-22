# web/options.py
"""Canonical checkbox/select vocabularies shared by setup and profile.

Single source of truth (WEB-M3): the setup wizard and the profile editor must
offer identical values, or profile saves silently wipe setup-chosen entries and
fault slugs stop matching retrieve.py's fault→exercise mapping. Registered as
Jinja globals in web.app so every template sees the same lists.
"""

from collections.abc import Iterable
from typing import TypedDict

# (form/DB value ordering: display label first to mirror the original setup lists)
EQUIPMENT_OPTIONS = [
    ("Barbell",       "barbell"),
    ("Squat rack",    "squat_rack"),
    ("Blocks",        "blocks"),
    ("Straps",        "straps"),
    ("Jerk blocks",   "jerk_blocks"),
    ("Bumper plates", "bumper_plates"),
]

FAULT_OPTIONS = [
    ("Forward balance off floor",  "forward_balance_off_floor"),
    ("Hips rising fast",           "hips_rising_fast"),
    ("Slow turnover",              "slow_turnover"),
    ("Early arm bend",             "early_arm_bend"),
    ("Not finishing pull",         "not_finishing_pull"),
    ("Lost back tightness",        "lost_back_tightness"),
    ("Bar crashing",               "bar_crashing"),
    ("Jumping forward",            "jumping_forward"),
    ("Jumping backward",           "jumping_backward"),
    ("Passive hip extension",      "passive_hip_extension"),
    ("Soft receiving position",    "soft_receiving_position"),
    ("Missed lockout",             "missed_lockout"),
    ("Dip forward (jerk)",         "dip_forward"),
]

STRENGTH_LIMITER_OPTIONS = [
    ("Squat strength (below ratio to comp lifts)", "squat_limited"),
    ("Pulling strength (snatch/clean pull)",       "pull_limited"),
    ("Overhead stability (snatch / jerk)",         "overhead_limited"),
    ("Jerk (C&J is jerk-limited)",                 "jerk_limited"),
    ("Clean (C&J is clean-limited)",               "clean_limited"),
    ("Off-the-floor / first pull strength",        "positional_strength"),
]

# DB enum vocabularies. These are written straight into enum columns, so an
# out-of-vocabulary value is an asyncpg InvalidTextRepresentation → 500, not a
# validation message (WEB-L10). Keep in sync with migration 0001's CREATE TYPE.
GOAL_OPTIONS = [
    ("General strength", "general_strength"),
    ("Competition prep", "competition_prep"),
    ("Technique focus",  "technique_focus"),
    ("PR attempt",       "pr_attempt"),
    ("Work capacity",    "work_capacity"),
    ("Return to sport",  "return_to_sport"),
]

SEX_OPTIONS = [
    ("Male",   "male"),
    ("Female", "female"),
]

VALID_GOALS = {v for _, v in GOAL_OPTIONS}
VALID_SEXES = {v for _, v in SEX_OPTIONS}

# VARCHAR(20) columns the setup / profile selects fill. Not DB enums, so a
# crafted value was stored as-is and the prompt then showed it (BUG-22).
# LIFT_EMPHASES mirrors coach.LIFT_EMPHASES (test_web_queries pins the two).
LIFT_EMPHASES = ("balanced", "snatch_biased", "cj_biased")
COMPETITION_EXPERIENCES = ("none", "local", "national", "international")

# IWF weight classes, keyed by biological_sex. Both sets are rendered by
# partials/weight_class_select.html and filtered client-side, so setup (which
# picks sex on the same form) and profile offer identical options (FE-M7).
WEIGHT_CLASSES = {
    "male":   ["55", "61", "67", "73", "81", "89", "96", "102", "109", "+109"],
    "female": ["45", "49", "55", "59", "64", "71", "76", "81", "87", "+87"],
}

# Numeric input bounds shared by the setup wizard and the profile editor, which
# disagreed on every one of them (bodyweight 250 vs 300, height step 0.1 vs 0.5,
# duration 240 vs 300, training age 40 vs 50). sessions_per_week and
# session_duration_minutes are also enforced server-side in the query modules.
class FieldBounds(TypedDict):
    min: int
    max: int
    step: str


FIELD_BOUNDS: dict[str, FieldBounds] = {
    "bodyweight_kg":            {"min": 30,  "max": 300, "step": "0.1"},
    "height_cm":                {"min": 100, "max": 250, "step": "0.5"},
    "training_age_years":       {"min": 0,   "max": 50,  "step": "0.5"},
    "sessions_per_week":        {"min": 1,   "max": 14,  "step": "1"},
    "session_duration_minutes": {"min": 30,  "max": 300, "step": "5"},
}

# The heaviest plausible max (kg). The maxes form rejects anything above it,
# and a logged max attempt above it is never promoted (BUG-12).
MAX_KG = 500

# Training-log bounds — the log form's min/max, mirrored on the server so a
# crafted value can't overflow a NUMERIC column (rpe NUMERIC(3,1), make_rate
# NUMERIC(3,2)) into a 500 or a make rate of 1.5–9.99 inflate avg_make_rate.
LOG_RPE_RANGE = (1.0, 10.0)
LOG_MAKE_RATE_PCT_RANGE = (0.0, 100.0)
MAX_LOG_SETS = 999     # like the per-set reps bound; a negative count made negative tonnage (BUG-50)

# The profile form's email maxlength, held at setup too (the column is VARCHAR(300))
MAX_EMAIL_CHARS = 200

VALID_WEIGHT_CLASSES = {wc for classes in WEIGHT_CLASSES.values() for wc in classes}


def keep_known(values: Iterable[object], options: list[tuple[str, str]]) -> list[str]:
    """The submitted checkbox values that are in `options`, in order, deduped.
    These land in text[] columns with no CHECK, and an unknown fault slug
    silently stops matching retrieve.py's fault → exercise mapping (BUG-22)."""
    known = {value for _, value in options}
    out: list[str] = []
    for v in values:
        if isinstance(v, str) and v in known and v not in out:
            out.append(v)
    return out


def athlete_field_errors(fields: dict) -> list[str]:
    """Server-side checks setup and profile share for the select / number
    fields the database doesn't constrain (BUG-22): the form's options and
    min/max are client-side only. Blank values are fine (the callers default
    them); anything else must be in the vocabulary or range."""
    from web.formparse import parse_float

    errors: list[str] = []
    if (fields.get("lift_emphasis") or "") not in ("", *LIFT_EMPHASES):
        errors.append("Please select a valid lift emphasis.")
    if (fields.get("competition_experience") or "") not in ("", *COMPETITION_EXPERIENCES):
        errors.append("Please select a valid competition experience.")
    weight_class = (fields.get("weight_class") or "").strip()
    if weight_class and weight_class not in VALID_WEIGHT_CLASSES:
        errors.append("Please select a valid weight class.")
    raw_age = (fields.get("training_age_years") or "").strip()
    if raw_age:
        b = FIELD_BOUNDS["training_age_years"]
        age = parse_float(raw_age)
        if age is None or not b["min"] <= age <= b["max"]:
            errors.append(f"Training age must be between {b['min']} and {b['max']} years.")
    return errors


MAX_EXERCISES = [
    "Snatch",
    "Clean & Jerk",
    "Back Squat",
    "Front Squat",
    "Snatch Pull",
    "Clean Pull",
    "Push Press",
    "Barbell Row",
]


def parse_list_text(text: str | None, max_items: int = 20) -> list[str]:
    """A free-text list ("left knee, lower back" or one per line) as the
    trimmed, de-duplicated list a `text[]` column takes. asyncpg rejects a str
    for an array parameter, so the raw textarea value 500'd every profile and
    setup save that named an injury (COACH-1)."""
    out: list[str] = []
    for part in (text or "").replace("\r", "").replace("\n", ",").replace(";", ",").split(","):
        item = " ".join(part.split())
        if item and item.lower() not in {o.lower() for o in out}:
            out.append(item)
    return out[:max_items]


def timezone_error(tz: str) -> str | None:
    """None when ``tz`` is a known IANA zone, else the message the setup and
    profile forms show. A typo'd zone would be saved and silently ignored by
    the UTC fallback forever (WEB-L1), so both forms reject it instead."""
    from zoneinfo import ZoneInfo
    try:
        ZoneInfo(tz)
    except Exception:
        return f"Unknown timezone '{tz}'. Use an IANA name like America/New_York or Europe/Berlin."
    return None
