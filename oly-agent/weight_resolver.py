# oly-agent/weight_resolver.py
"""
Post-generation resolution: maps LLM output fields to DB-ready values.

The LLM outputs: exercise_name, intensity_pct, intensity_reference, source_principle_ids
The DB needs:    exercise_id, absolute_weight_kg, source_chunk_ids

These functions bridge that gap.
"""

import logging
import re
from datetime import date

from exercise_rows import kg_for

from shared.constants import MAX_SOURCE_CHUNKS_PER_EXERCISE
from shared.exercise_mapping import EXERCISE_NAME_TO_INTENSITY_REF, to_intensity_ref
from shared.timeutil import today_in_tz

logger = logging.getLogger(__name__)


def build_maxes_dict(db_maxes: list[dict]) -> dict[str, float]:
    """Convert DB max rows into a dict keyed by intensity_reference.

    Input: rows from ASSESS step query:
        [{"name": "Snatch", "weight_kg": 100.0}, ...]

    Output: {"snatch": 100.0, "back_squat": 160.0, ...}

    Exercises not in the explicit mapping use normalized snake_case names.
    """
    maxes = {}
    for row in db_maxes:
        name = row["name"]
        ref = to_intensity_ref(name)
        if name not in EXERCISE_NAME_TO_INTENSITY_REF:
            logger.debug(f"No explicit mapping for '{name}', using '{ref}'")
        maxes[ref] = float(row["weight_kg"])
    return maxes


def resolve_exercise_ids(
    session_exercises: list[dict],
    exercise_lookup: dict[str, int],
) -> list[dict]:
    """Resolve exercise_name -> exercise_id using a pre-loaded lookup.

    Args:
        session_exercises: LLM-generated exercise list
        exercise_lookup: {exercise_name_lower: exercise_id} from DB

    The lookup is built once at agent startup:
        SELECT id, name FROM exercises;
        exercise_lookup = {name.lower(): id for id, name in rows}
    """
    for ex in session_exercises:
        if ex.get("complex_id"):
            continue                    # a complex is an exercise_complexes row (PLAN-3a)
        name = ex.get("exercise_name", "")
        ex_id = exercise_lookup.get(name.lower())
        if ex_id:
            ex["exercise_id"] = ex_id
        else:
            logger.warning(f"Could not resolve exercise_id for '{name}'")
            ex["exercise_id"] = None
    return session_exercises


def resolve_weights(
    session_exercises: list[dict],
    maxes: dict[str, float],
) -> list[dict]:
    """Convert intensity_pct + intensity_reference to absolute_weight_kg.

    Rounds to nearest 0.5kg (standard plate increment).

    Maxes dict is keyed by intensity_reference:
        {"snatch": 100.0, "clean_and_jerk": 125.0, "back_squat": 160.0, ...}
    """
    for ex in session_exercises:
        ref = ex.get("intensity_reference")
        ex["absolute_weight_kg"] = kg_for(maxes, ref, ex.get("intensity_pct"))
        if ref and ref not in maxes:
            logger.warning(
                f"No max found for intensity_reference='{ref}' "
                f"(exercise: {ex.get('exercise_name')})"
            )
    return session_exercises


def apply_projected_maxes(
    maxes: dict[str, float],
    active_goal: dict | None,
    phase: str,
    today: date | None = None,
) -> dict[str, float]:
    """Override competition lift maxes with goal targets in realization phase.

    In peaking, percentages are computed off the *target* performance rather
    than the current max, so training loads reflect competition-day intensity.

    Only overrides snatch / clean_and_jerk, and only when the target exceeds
    the current recorded max (never downgrades weights).

    `today` is the athlete's local date, which the competition date is compared
    with; callers pass it. Without one it is today in UTC.

    Returns the original dict unchanged if phase != 'realization', no goal is
    active, the goal's competition already happened, no targets are set, or
    targets are not higher than current maxes.
    """
    if phase != "realization" or not active_goal:
        return maxes

    # A stale goal must not drive realization loads off aspirational targets
    # for a meet that already happened (audit2-L6; companion to AGT-M2)
    comp_date = active_goal.get("competition_date")
    if comp_date is not None:
        if comp_date < (today or today_in_tz(None)):
            logger.warning(
                f"Goal competition_date {comp_date} is in the past — "
                "using current maxes, not target projections. Update or clear the goal."
            )
            return maxes

    targets = {
        "snatch":         active_goal.get("target_snatch_kg"),
        "clean_and_jerk": active_goal.get("target_cj_kg"),
    }
    effective = dict(maxes)
    for ref, target_kg in targets.items():
        if target_kg is None:
            continue
        target_kg = float(target_kg)
        current = effective.get(ref, 0.0)
        if target_kg > current:
            logger.info(
                f"Realization phase: using projected {ref} max "
                f"{target_kg}kg (vs current {current}kg) for weight calculation"
            )
            effective[ref] = target_kg
    return effective


_BRACKET_RE = re.compile(r"\[([^\]]+)\]")
_LABEL_RE = re.compile(r"\bC(\d+)\b", re.IGNORECASE)


def cited_context_labels(text: str | None) -> list[int]:
    """Chunk labels cited in a rationale: `[C2]`, `[C1, C3]`, `[C1][C4]` → [2], [1, 3], [1, 4]."""
    labels: list[int] = []
    for group in _BRACKET_RE.findall(text or ""):
        labels.extend(int(n) for n in _LABEL_RE.findall(group))
    return labels


def attach_source_chunk_ids(
    session_exercises: list[dict],
    retrieval_context: dict,
) -> list[dict]:
    """Attach source_chunk_ids to each exercise (RAG-M5).

    The prompt labels its knowledge chunks `[C1]…[Cn]` and asks the model to
    end each `selection_rationale` with the ones that support the exercise, or
    `[none]`. The cited labels map onto `retrieval_context["context_chunks"]`
    (the labelled list, in prompt order) — a real per-exercise trace, deduped
    in cited order and capped. An exercise that cites nothing, or only labels
    the prompt didn't show, gets `[]`: it declared no support, and the old
    session-level guess attached every chunk of the session to it (BUG-30).
    """
    context = retrieval_context.get("context_chunks") or []
    for ex in session_exercises:
        # JSON-null passes validation — coerced, so it can't raise (AGT-M3)
        cited = [context[n - 1].get("id") for n in cited_context_labels(str(ex.get("selection_rationale") or ""))
                 if 1 <= n <= len(context)]
        ids = list(dict.fromkeys(i for i in cited if i is not None))
        ex["source_chunk_ids"] = ids[:MAX_SOURCE_CHUNKS_PER_EXERCISE]
    return session_exercises
