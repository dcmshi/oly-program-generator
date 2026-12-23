"""Postgres enum values that prompts and JSON-schema constraints reference (STRUCT-1).

These mirror the `CREATE TYPE … AS ENUM` statements in the Alembic migrations
(`oly-agent/migrations/versions/`); `test_schema_enums.py` reads the
migrations and asserts each tuple matches, so the two can't drift.
Ingestion uses them to constrain LLM output (`output_config.format`), which
is what stops the model padding a condition with `"novice"` or `"peaking"`
(values the matcher can't evaluate) or inventing a `principle_category`
(`"intensification"`, which the DB rejected on the 2026-09-16 re-ingest).
"""

TRAINING_PHASES: tuple[str, ...] = (
    "general_prep", "accumulation", "transmutation", "intensification",
    "realization", "competition", "deload", "transition",
)
ATHLETE_LEVELS: tuple[str, ...] = ("beginner", "intermediate", "advanced", "elite")
MOVEMENT_FAMILIES: tuple[str, ...] = (
    "snatch", "clean", "jerk", "squat", "pull", "press",
    "hinge", "row", "carry", "core", "plyometric",
)
PRINCIPLE_CATEGORIES: tuple[str, ...] = (
    "volume", "intensity", "frequency", "exercise_selection", "periodization",
    "peaking", "recovery", "technique", "load_progression", "deload",
)
# Principle conditions that mean "a novice": the enum's `beginner` plus the
# free-text levels the extractor also writes (`novice`, `youth`), which are not
# athlete_level enum values. Moved from shared/constants.py (CLEAN-1).
NOVICE_LEVELS: frozenset[str] = frozenset({"beginner", "novice", "youth"})
RULE_TYPES: tuple[str, ...] = ("hard_constraint", "guideline", "heuristic")
# `sources.population` (migration 0025, a CHECK, not an enum type): the athlete
# population a source is written for (RAGX-7). Mirrors the AGE_BAND_POPULATIONS /
# SEX_POPULATIONS values in shared/constants.py.
SOURCE_POPULATIONS: tuple[str, ...] = ("female", "youth", "masters")
# `athlete_max_history.source` (migration 0033, a CHECK): where a max came from (FEAT-13)
MAX_SOURCES: tuple[str, ...] = ("manual", "max_test", "meet", "estimated")
# `generation_log.stage` (migration 0028, a CHECK): what asked for the attempt (FEAT-36)
GENERATION_STAGES: tuple[str, ...] = ("generate", "repair", "regenerate")
# `training_log_sets.miss_type` (migration 0029, FEAT-9): how a lift was missed.
# Each value points at a different correction. Which ones a lift offers, and what
# the log page calls them, is `web/set_log.py`.
MISS_TYPES: tuple[str, ...] = (
    "pressed_out", "forward", "behind", "no_pull_under", "not_recovered",
    "missed_clean", "missed_jerk",
)
CHUNK_TYPES: tuple[str, ...] = (
    "concept", "methodology", "periodization", "programming_rationale",
    "biomechanics", "case_study", "fault_correction",
    "recovery_adaptation", "competition_strategy", "nutrition_bodyweight",
)
