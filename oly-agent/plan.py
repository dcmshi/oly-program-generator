# oly-agent/plan.py
"""
Step 2: PLAN — Determine program parameters.

Selects the training phase, block duration, volume/intensity targets,
and session structure. All deterministic — no LLM involved at this step.
"""

import dataclasses
import logging
from typing import Any

from models import AthleteContext, ProgramPlan, SessionTemplate, WeekTarget
from phase_profiles import (
    PHASE_PROFILES,
    build_weekly_targets,
    classic_reps_range,
    strength_targets,
    variant_reps_range,
)
from phase_progression import compute_load_deltas, decide_next_phase
from prefs import training_preferences  # moved there (REFAC-41); still importable from here
from pydantic import ValidationError
from schemas import OutcomeSummary
from session_templates import get_session_templates

from shared.constants import (
    BLOCK_WEEKS_DEFAULT_BY_LEVEL,
    BLOCK_WEEKS_FALLBACK,
    BLOCK_WEEKS_MAX_BY_LEVEL,
    BLOCK_WEEKS_MIN,
    COLD_START_CEILING_BEGINNER_PCT,
    COLD_START_CEILING_PCT,
    COLD_START_MAX_COMPLEXITY,
    COLD_START_MAX_COMPLEXITY_BEGINNER,
    COLD_START_MAX_WEEKS,
    EXERCISE_COMPLEXITY_MAX,
    GOAL_START_PHASES,
    MAX_PRINCIPLE_CANDIDATES,
    MEET_ACCUMULATION_MIN_WEEKS,
    MEET_INTENSIFICATION_MIN_WEEKS,
    MEET_REALIZATION_WEEKS_MAX,
    OUTCOME_VOLUME_MODIFIER_FLOOR,
    PROMPT_PRINCIPLE_CATEGORIES,
)
from shared.db import fetch_all
from shared.volume_tables import session_rep_target

logger = logging.getLogger(__name__)


def plan(athlete_context: AthleteContext, conn, duration_weeks: int | None = None,
         block: dict | None = None, phase: str | None = None,
         intensity_cap: float | None = None) -> ProgramPlan:
    """Determine the program shape from athlete context.

    Decision tree:
    - Has competition date?
      - >= MEET_ACCUMULATION_MIN_WEEKS (8)    -> accumulation (4 wks)
      - >= MEET_INTENSIFICATION_MIN_WEEKS (4) -> intensification (4 wks)
      - nearer                                -> realization (1-3 wks, to the meet)
    - No competition date:
      - First program (cold start) -> map goal_type to phase, cap intensity
      - Has previous program -> advance phase along progression, adjust by outcome

    `duration_weeks` (PLAN-1) overrides the phase default when the athlete asked
    for a length; it is clamped to the level's bounds and ignored when a
    competition date fixes the block (realization runs to the meet).

    `block` (PLAN-3e) is a macrocycle block, {"phase", "weeks"}: the macrocycle
    already chose the phase and length, so neither the decision tree nor the
    block-length rules run (the cold-start caps still do).

    `phase` (COACH-1) is a coach's forced phase: the decision tree is skipped
    and the length is `duration_weeks` clamped to the level, else the level's
    default for that phase (4 weeks if it has none) — a meet date doesn't fix
    it, the coach chose the phase knowing the date. Cold-start caps still apply.

    `intensity_cap` (COACH-1) is a coach's hard limit, % of max on the
    competition lifts: every week's ceiling and floor are clamped to it after
    the cold-start / outcome adjustments, so the prompt, the Prilepin rep
    targets and the validator's ceiling check all see it. Applies under a
    macrocycle block too.

    Returns a ProgramPlan with weekly targets and session templates.
    """
    if block is not None:
        phase, duration_weeks = block["phase"], int(block["weeks"])
    elif phase is not None:
        duration_weeks = resolve_block_length(
            phase, BLOCK_WEEKS_FALLBACK, dataclasses.replace(athlete_context, weeks_to_competition=None), duration_weeks)
    else:
        phase, default_weeks = _select_phase_and_duration(athlete_context)
        duration_weeks = resolve_block_length(phase, default_weeks, athlete_context, duration_weeks)
    logger.info(f"Selected phase={phase}, duration={duration_weeks} weeks")
    prefs = training_preferences(athlete_context.athlete)

    # ── Build weekly targets ───────────────────────────────────
    raw_targets: list[dict[str, Any]] = build_weekly_targets(phase, duration_weeks, athlete_context.level,
                                       deload_every_weeks=prefs.get("deload_every_weeks"),
                                       deload_style=prefs["deload_style"])

    # ── Cold-start overrides ──────────────────────────────────
    intensity_ceiling_override = None
    max_complexity = EXERCISE_COMPLEXITY_MAX
    if athlete_context.previous_program is None:
        # Recently tested maxes make the loads trustworthy: skip the ceiling
        # cap, keep the duration / complexity caps (PLAN-3b, assumption 3.3).
        tested = athlete_context.recent_tested_maxes
        beginner = athlete_context.level == "beginner"
        ceiling_cap = None if tested else (COLD_START_CEILING_BEGINNER_PCT if beginner else COLD_START_CEILING_PCT)
        intensity_ceiling_override = ceiling_cap
        # Cap the duration, then REBUILD from the profile so its own shortening
        # convention applies (drop early ramp-up weeks, KEEP peak + deload).
        # Slicing raw_targets[:duration_weeks] kept the early ramp and discarded
        # the deload tail, so a beginner's first program ended on its heaviest
        # week with no deload (A-M9).
        duration_weeks = min(duration_weeks, COLD_START_MAX_WEEKS)
        raw_targets = build_weekly_targets(phase, duration_weeks, athlete_context.level,
                                           deload_every_weeks=prefs.get("deload_every_weeks"),
                                           deload_style=prefs["deload_style"])
        # Clamp the floor to the capped ceiling too — realization starts at
        # floor 85, so capping only the ceiling emitted a contradictory
        # "85%–80%" range in the prompt (AGT-M1; mirrors plan.py's
        # outcome-adjustment clamp).
        if ceiling_cap is not None:
            raw_targets = [
                {**t,
                 "intensity_ceiling": min(t["intensity_ceiling"], ceiling_cap),
                 "intensity_floor": min(t["intensity_floor"], ceiling_cap)}
                for t in raw_targets
            ]
        max_complexity = COLD_START_MAX_COMPLEXITY_BEGINNER if beginner else COLD_START_MAX_COMPLEXITY
        logger.info(
            f"Cold start: intensity cap={'none (recently tested maxes)' if tested else f'{ceiling_cap}%'}, "
            f"duration={duration_weeks} wks, max_complexity={max_complexity}"
        )
    else:
        # ── Outcome-based volume/intensity adjustments ─────────
        raw_targets = _apply_outcome_adjustments(raw_targets, athlete_context.previous_program)

    # ── Coach intensity cap ───────────────────────────────────
    if intensity_cap is not None:
        cap = float(intensity_cap)
        raw_targets = [
            {**t,
             "intensity_ceiling": min(t["intensity_ceiling"], cap),
             "intensity_floor": min(t["intensity_floor"], cap)}
            for t in raw_targets
        ]
        intensity_ceiling_override = min(intensity_ceiling_override or cap, cap)
        logger.info(f"Coach intensity cap: {cap}% on every week")

    # ── Session templates ──────────────────────────────────────
    session_tmpl_dicts = get_session_templates(
        athlete_context.sessions_per_week, athlete_context.athlete.get("lift_emphasis")
    )
    session_templates = [
        SessionTemplate(
            day_number=t["day_number"],
            label=t["label"],
            primary_movement=t["primary_movement"],
            secondary_movements=t["secondary_movements"],
            session_volume_share=t["session_volume_share"],
            notes=t.get("notes", ""),
            accessory_families=list(t.get("accessory_families") or []),
        )
        for t in session_tmpl_dicts
    ]

    # ── Compute Prilepin rep targets per week ─────────────────
    deload_week = None
    if raw_targets and raw_targets[-1]["is_deload"]:
        deload_week = raw_targets[-1]["week_number"]

    weekly_targets = []
    for t in raw_targets:
        total_reps = sum(
            session_rep_target(
                prefs["volume_table"],
                intensity_floor=t["intensity_floor"],
                intensity_ceiling=t["intensity_ceiling"],
                session_volume_share=s.session_volume_share,
                volume_modifier=t["volume_modifier"],
                sessions_per_week=len(session_templates),
                level=athlete_context.level,
                phase=phase,
            )
            for s in session_templates
        )
        weekly_targets.append(WeekTarget(
            week_number=t["week_number"],
            volume_modifier=t["volume_modifier"],
            intensity_floor=t["intensity_floor"],
            intensity_ceiling=t["intensity_ceiling"],
            total_competition_lift_reps=total_reps,
            reps_per_set_range=t["reps_per_set_range"],
            is_deload=t["is_deload"],
            strength_targets=strength_targets(phase, t["is_deload"]),
            volume_table=prefs["volume_table"],
            classic_reps_per_set_range=classic_reps_range(
                phase, t["reps_per_set_range"], athlete_context.level,
                bool(athlete_context.athlete.get("olympic_lifting_experience"))),
            variant_reps_per_set_range=variant_reps_range(
                phase, t["reps_per_set_range"], athlete_context.level,
                bool(athlete_context.athlete.get("olympic_lifting_experience"))),
        ))

    # ── Load relevant programming principles ──────────────────
    principles = _load_principles(conn, phase, athlete_context.level)

    return ProgramPlan(
        phase=phase,
        duration_weeks=duration_weeks,
        # The distribution may have fallen back to a different frequency
        # (3/4/5) — store the ACTUAL day count so program metadata matches the
        # sessions that exist (AGT-L6; at 1–2/wk the mismatch fed AGT-H1).
        sessions_per_week=len(session_templates) or athlete_context.sessions_per_week,
        deload_week=deload_week,
        weekly_targets=weekly_targets,
        session_templates=session_templates,
        active_principles=principles,
        intensity_ceiling_override=intensity_ceiling_override,
        max_complexity=max_complexity,
    )


def resolve_block_length(phase: str, default_weeks: int, ctx: AthleteContext, requested: int | None) -> int:
    """PLAN-1: the block length actually used.

    - competition date set → the phase/length the date implies, never overridden
    - requested → clamped to [BLOCK_WEEKS_MIN, BLOCK_WEEKS_MAX_BY_LEVEL[level]]
    - otherwise → the level's default for this phase, else the profile default
    """
    if ctx.weeks_to_competition is not None:
        if requested is not None and requested != default_weeks:
            logger.info(f"Requested {requested} weeks ignored — competition in {ctx.weeks_to_competition} weeks fixes the block at {default_weeks}")
        return default_weeks
    level = ctx.level if ctx.level in BLOCK_WEEKS_MAX_BY_LEVEL else "intermediate"
    upper = BLOCK_WEEKS_MAX_BY_LEVEL[level]
    if requested is not None:
        clamped = max(BLOCK_WEEKS_MIN, min(upper, int(requested)))
        if clamped != requested:
            logger.info(f"Requested {requested} weeks clamped to {clamped} for a {level} athlete")
        return clamped
    return BLOCK_WEEKS_DEFAULT_BY_LEVEL.get(level, {}).get(phase, default_weeks)


def _select_phase_and_duration(ctx: AthleteContext) -> tuple[str, int]:
    """Map athlete context to (phase, duration_weeks).

    Priority:
    1. Competition date drives phase selection (time-based periodization).
    2. Previous program phase drives progression (if no competition date).
    3. Goal type determines initial phase (cold start / no prior history).
    """
    weeks_out = ctx.weeks_to_competition
    goal = ctx.active_goal.get("goal") if ctx.active_goal else None

    if weeks_out is not None:
        if weeks_out >= MEET_ACCUMULATION_MIN_WEEKS:
            return "accumulation", BLOCK_WEEKS_FALLBACK
        elif weeks_out >= MEET_INTENSIFICATION_MIN_WEEKS:
            return "intensification", BLOCK_WEEKS_FALLBACK
        else:
            return "realization", min(MEET_REALIZATION_WEEKS_MAX, max(1, weeks_out))

    # Advance phase from previous program when no competition date
    if ctx.previous_program is not None:
        prev_phase = ctx.previous_program.get("phase")
        raw_outcome = ctx.previous_program.get("outcome_summary") or {}
        try:
            outcome = OutcomeSummary.model_validate(raw_outcome)
        except ValidationError as exc:
            logger.warning("outcome_summary validation failed — using defaults: %s", exc)
            outcome = OutcomeSummary()
        next_phase, next_duration = _advance_phase(prev_phase, outcome, goal)
        logger.info(f"Phase progression: {prev_phase} -> {next_phase} ({next_duration} wks)")
        return next_phase, next_duration

    return GOAL_START_PHASES.get(goal or "", ("accumulation", BLOCK_WEEKS_FALLBACK))


def _advance_phase(prev_phase: str | None, outcome: OutcomeSummary, goal: str | None) -> tuple[str, int]:
    """Select the next phase + duration given the previous phase and outcome.

    The phase *decision* lives in phase_progression.decide_next_phase so it can't
    drift from feedback._compute_phase_verdict (see A-H3). Here we just attach the
    phase's default duration.
    """
    next_phase, advanced, status = decide_next_phase(
        prev_phase, outcome.adherence_pct, outcome.avg_make_rate, outcome.avg_rpe_deviation
    )
    if not advanced:
        logger.info(f"Phase not advanced ({status}): {prev_phase} → {next_phase}")

    duration = PHASE_PROFILES.get(next_phase, {}).get("default_weeks", BLOCK_WEEKS_FALLBACK)
    return next_phase, duration


def _apply_outcome_adjustments(raw_targets: list[dict], previous_program: dict) -> list[dict]:
    """Nudge volume modifiers and intensity ceilings based on previous program outcome.

    The deltas come from `phase_progression.compute_load_deltas` (the same call
    behind the feedback verdict's labels), each proportional to the miss up to
    its OUTCOME_* step in shared/constants.py: low adherence and a high RPE
    deviation cut volume, a low make rate cuts the ceiling, and an excellent
    block raises the ceiling by a flat step. Deload weeks are left alone; the
    volume modifier stays at or above OUTCOME_VOLUME_MODIFIER_FLOOR and the
    ceiling between the week's floor and 100 %.
    """
    raw_outcome = previous_program.get("outcome_summary") or {}
    if not raw_outcome:
        return raw_targets
    try:
        outcome = OutcomeSummary.model_validate(raw_outcome)
    except ValidationError as exc:
        logger.warning("outcome_summary validation failed — applying no adjustments: %s", exc)
        return raw_targets

    adherence = outcome.adherence_pct
    make_rate = outcome.avg_make_rate
    rpe_dev = outcome.avg_rpe_deviation

    # Proportional to the miss, one source with feedback's verdict labels (PLAN-2 §1.8).
    vol_delta, int_delta, labels = compute_load_deltas(adherence, make_rate, rpe_dev)
    for label in labels:
        logger.info(f"Outcome adjustment: {label}")

    if vol_delta == 0.0 and int_delta == 0.0:
        return raw_targets

    adjusted = []
    for t in raw_targets:
        if t["is_deload"]:
            adjusted.append(t)
            continue
        new_vol = round(max(OUTCOME_VOLUME_MODIFIER_FLOOR, t["volume_modifier"] + vol_delta), 2)
        # Clamp to [intensity_floor, 100] — repeated negative nudges must not
        # push the ceiling below the week's floor
        new_ceil = round(max(t.get("intensity_floor", 0.0), min(100.0, t["intensity_ceiling"] + int_delta)), 1)
        adjusted.append({**t, "volume_modifier": new_vol, "intensity_ceiling": new_ceil})
    return adjusted


def _load_principles(conn, phase: str, athlete_level: str) -> list[dict]:
    """Load the CANDIDATE principles for this phase and level.

    This is a SQL superset: `jsonb @> to_jsonb(text)` matches both a string
    condition (`"phase": "accumulation"`) and an array one
    (`"phase": ["accumulation", "intensification"]`) — the previous
    `condition->>'phase' = %s` silently excluded every array-valued phase
    (RAG-H3). The other condition keys (movement_family, weeks-out, week-of-
    block, make rate, RPE, training age) are evaluated per session by
    `principle_matcher.select_principles` in the orchestrator, which also ranks
    them by session relevance — so the cap is wide.

    AUD-1: only `PROMPT_PRINCIPLE_CATEGORIES` (technique and recovery rules —
    "Never Throw the Bar Down", doping bans — carried priority 10 and filled
    every prompt slot) and only rows with an actionable recommendation (not
    NULL, `{}`, or an object whose every value is null/empty). `ORDER BY
    priority DESC, id` makes the capped pool deterministic; the source title
    is joined for the prompt line.
    """
    return fetch_all(
        conn,
        """
        SELECT p.id, p.principle_name, p.category::text AS category,
               p.recommendation, p.rationale, p.priority, p.condition,
               s.title AS source_title
        FROM programming_principles p
        LEFT JOIN sources s ON s.id = p.source_id
        WHERE p.duplicate_of IS NULL
          AND p.category::text = ANY(%s)
          AND p.recommendation IS NOT NULL
          AND CASE WHEN jsonb_typeof(p.recommendation) = 'object'
                   THEN EXISTS (
                       SELECT 1 FROM jsonb_each(p.recommendation) r
                       WHERE r.value NOT IN ('null'::jsonb, '[]'::jsonb, '{}'::jsonb, '""'::jsonb))
                   ELSE p.recommendation NOT IN ('null'::jsonb, '""'::jsonb)
              END
          AND (p.condition IS NULL
               OR p.condition->'phase' IS NULL
               OR p.condition->'phase' @> to_jsonb(%s::text))
          AND (p.condition IS NULL
               OR p.condition->'athlete_level' IS NULL
               OR p.condition->'athlete_level' @> to_jsonb(%s::text))
        ORDER BY p.priority DESC, p.id
        LIMIT %s
        """,
        (list(PROMPT_PRINCIPLE_CATEGORIES), phase, athlete_level, MAX_PRINCIPLE_CANDIDATES),
    )
