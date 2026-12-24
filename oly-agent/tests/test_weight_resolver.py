# oly-agent/tests/test_weight_resolver.py
"""
Tests for weight_resolver.py — build_maxes_dict, resolve_weights,
resolve_exercise_ids, attach_source_chunk_ids.

No DB or API keys needed.

Run: PYTHONUTF8=1 uv run pytest tests/test_weight_resolver.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from weight_resolver import (
    apply_projected_maxes,
    attach_source_chunk_ids,
    build_maxes_dict,
    resolve_exercise_ids,
    resolve_weights,
)

# ── Fixtures ───────────────────────────────────────────────────

SAMPLE_DB_MAXES = [
    {"name": "Snatch", "weight_kg": 100.0},
    {"name": "Clean & Jerk", "weight_kg": 125.0},
    {"name": "Back Squat", "weight_kg": 160.0},
    {"name": "Front Squat", "weight_kg": 135.0},
    {"name": "Snatch Pull", "weight_kg": 120.0},
]

SAMPLE_EXERCISE_LOOKUP = {
    "snatch": 1,
    "clean & jerk": 2,
    "back squat": 3,
    "front squat": 4,
    "snatch pull": 5,
    "hang snatch": 6,
}


# ── build_maxes_dict ──────────────────────────────────────────

def test_build_maxes_known_names():
    """Known exercise names map to correct intensity_reference keys."""
    maxes = build_maxes_dict(SAMPLE_DB_MAXES)
    assert maxes.get("snatch") == 100.0, maxes
    assert maxes.get("clean_and_jerk") == 125.0, maxes
    assert maxes.get("back_squat") == 160.0, maxes


def test_build_maxes_unknown_name_snake_case():
    """Unknown exercise names fall back to snake_case."""
    rows = [{"name": "Romanian Deadlift", "weight_kg": 140.0}]
    maxes = build_maxes_dict(rows)
    assert "romanian_deadlift" in maxes, maxes
    assert maxes["romanian_deadlift"] == 140.0


def test_build_maxes_float_conversion():
    """weight_kg is stored as float."""
    rows = [{"name": "Snatch", "weight_kg": "100"}]
    maxes = build_maxes_dict(rows)
    assert isinstance(maxes["snatch"], float)


def test_build_maxes_empty():
    """Empty input returns empty dict."""
    assert build_maxes_dict([]) == {}


# ── resolve_weights ───────────────────────────────────────────

def test_resolve_weights_basic():
    """100kg snatch × 75% = 75.0kg."""
    maxes = {"snatch": 100.0}
    exercises = [{"exercise_name": "Snatch", "intensity_pct": 75, "intensity_reference": "snatch"}]
    result = resolve_weights(exercises, maxes)
    assert result[0]["absolute_weight_kg"] == 75.0, result[0]


def test_resolve_weights_rounds_to_half_kg():
    """Results round to nearest 0.5kg."""
    maxes = {"snatch": 100.0}
    # 100 × 73.3% = 73.3 → rounds to 73.5
    exercises = [{"exercise_name": "Snatch", "intensity_pct": 73.3, "intensity_reference": "snatch"}]
    result = resolve_weights(exercises, maxes)
    kg = result[0]["absolute_weight_kg"]
    assert kg % 0.5 == 0.0, f"Not a half-kg multiple: {kg}"


def test_resolve_weights_125kg_cj_80pct():
    """125kg C&J × 80% = 100.0kg."""
    maxes = {"clean_and_jerk": 125.0}
    exercises = [{"exercise_name": "Clean & Jerk", "intensity_pct": 80, "intensity_reference": "clean_and_jerk"}]
    result = resolve_weights(exercises, maxes)
    assert result[0]["absolute_weight_kg"] == 100.0


def test_resolve_weights_missing_ref_returns_none():
    """If intensity_reference is not in maxes, absolute_weight_kg is None."""
    maxes = {"snatch": 100.0}
    exercises = [{"exercise_name": "Box Jump", "intensity_pct": None, "intensity_reference": None}]
    result = resolve_weights(exercises, maxes)
    assert result[0]["absolute_weight_kg"] is None


def test_resolve_weights_unknown_ref_returns_none():
    """Unknown intensity_reference (no max on file) returns None."""
    maxes = {"snatch": 100.0}
    exercises = [{"exercise_name": "Log Press", "intensity_pct": 70, "intensity_reference": "log_press"}]
    result = resolve_weights(exercises, maxes)
    assert result[0]["absolute_weight_kg"] is None


def test_resolve_weights_multiple_exercises():
    """Multiple exercises are all resolved independently."""
    maxes = {"snatch": 100.0, "back_squat": 160.0}
    exercises = [
        {"exercise_name": "Snatch", "intensity_pct": 75, "intensity_reference": "snatch"},
        {"exercise_name": "Back Squat", "intensity_pct": 80, "intensity_reference": "back_squat"},
    ]
    result = resolve_weights(exercises, maxes)
    assert result[0]["absolute_weight_kg"] == 75.0
    assert result[1]["absolute_weight_kg"] == 128.0


# ── resolve_exercise_ids ──────────────────────────────────────

def test_resolve_exercise_ids_found():
    """Known exercise names resolve to their DB id."""
    exercises = [{"exercise_name": "Snatch", "intensity_pct": 75, "intensity_reference": "snatch"}]
    result = resolve_exercise_ids(exercises, SAMPLE_EXERCISE_LOOKUP)
    assert result[0]["exercise_id"] == 1


def test_resolve_exercise_ids_case_insensitive():
    """Lookup is case-insensitive (exercise_name.lower() is used)."""
    exercises = [{"exercise_name": "BACK SQUAT", "intensity_pct": 75, "intensity_reference": "back_squat"}]
    result = resolve_exercise_ids(exercises, SAMPLE_EXERCISE_LOOKUP)
    assert result[0]["exercise_id"] == 3


def test_resolve_exercise_ids_not_found_returns_none():
    """Unknown exercise name sets exercise_id to None."""
    exercises = [{"exercise_name": "Log Press", "intensity_pct": 70, "intensity_reference": "log_press"}]
    result = resolve_exercise_ids(exercises, SAMPLE_EXERCISE_LOOKUP)
    assert result[0]["exercise_id"] is None


def test_resolve_exercise_ids_empty_list():
    """Empty list returns empty list."""
    result = resolve_exercise_ids([], SAMPLE_EXERCISE_LOOKUP)
    assert result == []


# ── apply_projected_maxes — audit2-L6 ─────────────────────────

def test_projection_skipped_for_past_competition():
    """audit2-L6: AGT-M2 stopped a past competition_date from driving phase
    selection, but realization weights were still projected off the stale
    goal's targets — for a meet that already happened."""
    from datetime import date, timedelta

    from weight_resolver import apply_projected_maxes

    maxes = {"snatch": 100.0, "clean_and_jerk": 120.0}
    stale_goal = {
        "target_snatch_kg": 110.0, "target_cj_kg": 130.0,
        "competition_date": date.today() - timedelta(days=30),
    }
    result = apply_projected_maxes(maxes, stale_goal, "realization")
    assert result == maxes, f"stale goal must not project targets: {result}"


def test_projection_applies_for_future_competition():
    from datetime import date, timedelta

    from weight_resolver import apply_projected_maxes

    maxes = {"snatch": 100.0, "clean_and_jerk": 120.0}
    goal = {
        "target_snatch_kg": 110.0, "target_cj_kg": 130.0,
        "competition_date": date.today() + timedelta(days=30),
    }
    result = apply_projected_maxes(maxes, goal, "realization")
    assert result["snatch"] == 110.0, result


# ── attach_source_chunk_ids ───────────────────────────────────

def test_attach_chunk_ids_null_rationale_no_crash():
    """AGT-M3: '"selection_rationale": null' passes every parse/validate gate,
    so it must not crash the resolution stage after validation succeeded."""
    exercises = [{"exercise_name": "Snatch", "selection_rationale": None}]
    result = attach_source_chunk_ids(exercises, {"context_chunks": [{"id": 1}]})
    assert result[0]["source_chunk_ids"] == [], result[0]["source_chunk_ids"]


def test_attach_chunk_ids_empty_context():
    """Empty retrieval context → empty source_chunk_ids."""
    exercises = [{"exercise_name": "Snatch", "selection_rationale": ""}]
    result = attach_source_chunk_ids(exercises, {"context_chunks": []})
    assert result[0]["source_chunk_ids"] == []


# ── apply_projected_maxes ──────────────────────────────────────

def test_projected_maxes_realization_overrides():
    """Realization phase + targets above current → projected maxes applied."""
    maxes = {"snatch": 100.0, "clean_and_jerk": 125.0, "back_squat": 160.0}
    goal = {"target_snatch_kg": 105.0, "target_cj_kg": 130.0}
    result = apply_projected_maxes(maxes, goal, "realization")
    assert result["snatch"] == 105.0, f"Expected 105.0, got {result['snatch']}"
    assert result["clean_and_jerk"] == 130.0, f"Expected 130.0, got {result['clean_and_jerk']}"
    assert result["back_squat"] == 160.0, "Accessory lifts must not be changed"


def test_projected_maxes_no_downgrade():
    """Target below current max → current max kept."""
    maxes = {"snatch": 100.0, "clean_and_jerk": 125.0}
    goal = {"target_snatch_kg": 95.0, "target_cj_kg": 120.0}
    result = apply_projected_maxes(maxes, goal, "realization")
    assert result["snatch"] == 100.0, "Should not downgrade snatch"
    assert result["clean_and_jerk"] == 125.0, "Should not downgrade C&J"


def test_projected_maxes_non_realization_phase():
    """Non-realization phase → maxes unchanged regardless of targets."""
    maxes = {"snatch": 100.0, "clean_and_jerk": 125.0}
    goal = {"target_snatch_kg": 110.0, "target_cj_kg": 135.0}
    for phase in ("accumulation", "intensification", "general_prep"):
        result = apply_projected_maxes(maxes, goal, phase)
        assert result == maxes, f"Phase {phase} should not override maxes"


def test_projected_maxes_no_goal():
    """No active goal → maxes unchanged."""
    maxes = {"snatch": 100.0}
    result = apply_projected_maxes(maxes, None, "realization")
    assert result == maxes


def test_projected_maxes_partial_targets():
    """Only snatch target set → only snatch overridden."""
    maxes = {"snatch": 100.0, "clean_and_jerk": 125.0}
    goal = {"target_snatch_kg": 107.5, "target_cj_kg": None}
    result = apply_projected_maxes(maxes, goal, "realization")
    assert result["snatch"] == 107.5
    assert result["clean_and_jerk"] == 125.0


def test_projected_maxes_equal_target_not_applied():
    """Target exactly equal to current → no override (not strictly greater)."""
    maxes = {"snatch": 100.0}
    goal = {"target_snatch_kg": 100.0, "target_cj_kg": None}
    result = apply_projected_maxes(maxes, goal, "realization")
    assert result["snatch"] == 100.0


def test_projected_maxes_original_dict_not_mutated():
    """apply_projected_maxes must not mutate the input dict."""
    maxes = {"snatch": 100.0, "clean_and_jerk": 125.0}
    goal = {"target_snatch_kg": 110.0, "target_cj_kg": 135.0}
    apply_projected_maxes(maxes, goal, "realization")
    assert maxes["snatch"] == 100.0, "Original maxes dict must not be mutated"


# ── RAG-M5: [Cn] citations → source_chunk_ids; heuristic fallback ────────────

def test_cited_context_labels_parses_bracket_forms():
    from weight_resolver import cited_context_labels

    assert cited_context_labels("Pause squats build the bottom position [C2].") == [2]
    assert cited_context_labels("per [C1, C3] and [c4]") == [1, 3, 4]
    assert cited_context_labels("[C1][C2]") == [1, 2]
    assert cited_context_labels("[12] reps, see [Chapter 3] and [CX]") == []
    assert cited_context_labels(None) == []


def test_citations_map_to_labelled_chunks_in_prompt_order():
    from weight_resolver import attach_source_chunk_ids

    ctx = [{"id": 501}, {"id": 502}, {"id": 503}, {"id": 504}]
    exercises = [
        {"exercise_name": "Snatch", "selection_rationale": "Volume per [C3]; positions per [C1]."},
        {"exercise_name": "Pause Squat", "selection_rationale": "Cited twice [C2] and again [C2], plus out of range [C9]."},
    ]
    attach_source_chunk_ids(exercises, {"context_chunks": ctx})
    assert exercises[0]["source_chunk_ids"] == [503, 501]
    assert exercises[1]["source_chunk_ids"] == [502]


def test_an_exercise_that_cites_nothing_gets_no_chunk_ids():
    """BUG-30: `[none]` (and a rationale with no valid label) used to pull in
    every chunk of the session through a keyword heuristic."""
    from weight_resolver import attach_source_chunk_ids

    ctx = [{"id": 11, "chunk_type": "fault_correction"}, {"id": 12, "chunk_type": "periodization"}]
    exercises = [
        {"exercise_name": "Clean Pull", "selection_rationale": "Builds the pull [none]"},
        {"exercise_name": "Snatch Balance", "selection_rationale": "Addresses the forward miss."},
        {"exercise_name": "Back Squat", "selection_rationale": "Leg strength [C9]."},
    ]
    attach_source_chunk_ids(exercises, {"context_chunks": ctx, "programming_rationale": ctx,
                                        "fault_correction_chunks": [ctx[0]]})
    assert [ex["source_chunk_ids"] for ex in exercises] == [[], [], []]


def test_citations_capped_at_max_source_chunks():
    from weight_resolver import attach_source_chunk_ids

    from shared.constants import MAX_SOURCE_CHUNKS_PER_EXERCISE

    ctx = [{"id": i} for i in range(1, 8)]
    ex = [{"exercise_name": "x", "selection_rationale": "[C1, C2, C3, C4, C5, C6]"}]
    attach_source_chunk_ids(ex, {"context_chunks": ctx})
    assert len(ex[0]["source_chunk_ids"]) == MAX_SOURCE_CHUNKS_PER_EXERCISE
