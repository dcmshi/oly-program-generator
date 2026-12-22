# oly-agent/orchestrator.py
"""
Main agent pipeline: runs all 6 steps in order to generate a program.

Usage:
    python orchestrator.py --athlete-id 1
    python orchestrator.py --athlete-id 1 --dry-run   # ASSESS + PLAN only, no generation
"""

import argparse
import dataclasses
import json
import logging
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path

import program_store
from assess import assess
from audit_repair import accept, error_keys, repair_targets
from coach import CoachConstraints, apply_constraints
from explain import explain
from generate import generate_session_with_retries
from macrocycle import (
    create_macrocycle,
    load_macrocycle,
    next_block_index,
    plan_blocks,
    store_block_weeks,
    unfinished_blocks_before,
)
from macrocycle import macrocycle_weeks as macrocycle_weeks_for
from max_test import MAX_TEST_LABEL, compute_max_test_day, compute_peak_week
from max_test import build_max_test_session as _build_max_test_session
from models import AthleteContext, BlockAnchor, ProgramPlan, RetrievalContext, SessionTemplate
from phase_profiles import PHASE_PROFILES
from phase_profiles import wave_anchor_weeks as _wave_anchor_weeks
from plan import plan
from principle_matcher import build_session_state, select_principles
from program_audit import (
    audit_program,
    last_attempt_id,
    load_citation_context,
    load_program_sessions,
    session_plans_from_plan,
    supersede_attempts,
)
from program_resume import ANCHOR_SCHEME_WAVES, ResumeError
from program_resume import apply_plan_snapshot as _apply_plan_snapshot
from program_resume import load_resume as _load_resume
from program_resume import load_saved_sessions as _load_saved_sessions
from program_resume import plan_snapshot as _plan_snapshot
from program_resume import reopen_draft as _reopen_draft
from program_resume import snapshot_anchor_scheme as _snapshot_anchor_scheme
from retrieve import build_session_query, retrieve, retrieve_session_context
from session_prompt import build_session_prompt
from validate import validate_session
from weight_resolver import apply_projected_maxes, attach_source_chunk_ids, resolve_exercise_ids, resolve_weights

from shared.config import Settings
from shared.constants import (
    AUDIT_REPAIR_ENABLED,
    AUDIT_REPAIR_MIN_SECONDS_LEFT,
    BLOCK_TEMPLATE_MAX_CHARS,
    GENERATION_WEEK_CONCURRENCY,
    MAX_CONTEXT_CHUNKS,
    MAX_PRINCIPLES_IN_PROMPT,
)
from shared.db import execute, fetch_all, get_connection
from shared.llm import LLMRunStop, create_llm_client

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


def run(
    athlete_id: int,
    settings: Settings,
    dry_run: bool = False,
    deadline: float | None = None,
    max_sessions: int | None = None,
    duration_weeks: int | None = None,
    week_concurrency: int | None = None,
    new_macrocycle: bool = False,
    macrocycle_weeks: int | None = None,
    macrocycle_id: int | None = None,
    coach: dict | None = None,
    resume_program_id: int | None = None,
) -> int | None:
    """Generate a complete training program for the given athlete.

    Args:
        athlete_id: Primary key in the athletes table.
        settings: Unified settings (DB URL, API keys, model config).
        dry_run: If True, runs only ASSESS + PLAN and prints the plan without generating.
        deadline: Optional time.monotonic() timestamp. Checked between sessions —
            when exceeded, generation stops cleanly (draft marked with a
            rationale) instead of letting the job's cancellation leave a zombie
            thread burning LLM spend past the timeout (WEB-M8).
        max_sessions: Optional cap on generated sessions. Used by
            ``eval.model_baseline`` to run the real pipeline on a slice of a
            program: generation stops once this many sessions exist, the
            max-test session is skipped, EXPLAIN still runs (it is part of the
            per-program cost) and the draft's rationale says it is partial.
        week_concurrency: Weeks 2..N generated at once (AUD-4), never more than
            the wave has left; None = GENERATION_WEEK_CONCURRENCY, 1 = sequential. Week 1 always runs
            first and alone, as does the first week after a mid-block deload
            (it starts a new wave — DOG-2e).
        new_macrocycle: Plan a macrocycle (PLAN-3e) — the block sequence to the
            goal's competition date, else `macrocycle_weeks` total — store it
            and generate its first block. `duration_weeks` is ignored.
        macrocycle_id: Generate the next unrealised block of this macrocycle.
        coach: COACH-1 constraints (`coach.CoachConstraints.to_json()` shape) —
            override the profile for this program only, applied right after
            ASSESS; a forced `phase` is ignored when a macrocycle block sets it.
            Stored as generation_params.coach.
        resume_program_id: Continue an aborted / failed draft of this athlete
            (RESUME-1) instead of creating a program: the plan, coach brief,
            session cap and effective maxes come from the draft's
            generation_params.resume, sessions already saved are kept (and
            replayed into each week's running state), failed (empty) ones are
            regenerated, spend so far counts against the cost limit, and EXPLAIN
            runs over the whole program. The other generation arguments are
            ignored.

    Returns:
        program_id of the created program, or None on failure / dry-run.
    """
    conn = get_connection(settings.database_url)

    vector_loader = _make_vector_loader(settings)

    # ── Build exercise lookup (name -> id) ────────────────────
    exercise_lookup = program_store.exercise_lookup(conn)

    try:
        resume = None
        if resume_program_id is not None:
            resume = _load_resume(conn, resume_program_id, athlete_id)
            coach, max_sessions = resume["coach"], resume["max_sessions"]
            new_macrocycle, macrocycle_id = False, None

        # ── Step 1: ASSESS ────────────────────────────────────
        logger.info(f"=== Step 1: ASSESS (athlete {athlete_id}) ===")
        _t0 = time.perf_counter()
        athlete_context = assess(athlete_id, conn)
        coach_constraints = CoachConstraints.from_json(coach) if coach else None
        athlete_context = apply_constraints(athlete_context, coach_constraints)
        if _coach_record(athlete_context):
            logger.info(f"Coach constraints applied: {_coach_record(athlete_context)}")
        logger.info("Step 1 complete", extra={"step": "assess", "duration_seconds": round(time.perf_counter() - _t0, 2)})

        # ── Step 2: PLAN ──────────────────────────────────────
        planned = _plan_or_resume(conn, settings, athlete_id, athlete_context, coach_constraints, resume,
                                  new_macrocycle=new_macrocycle, macrocycle_id=macrocycle_id,
                                  macrocycle_weeks=macrocycle_weeks, duration_weeks=duration_weeks,
                                  dry_run=dry_run)
        if planned is None:
            return None
        program_plan, macrocycle = planned

        if dry_run:
            _print_plan(athlete_context, program_plan)
            return None

        # ── Projected maxes for realization phase ─────────────
        # In realization, use target maxes (from athlete_goals) for weight
        # calculations instead of current maxes, so percentages reflect
        # competition-day intensity. Other phases always use current maxes.
        effective_maxes = (resume["effective_maxes"] if resume is not None else apply_projected_maxes(
            athlete_context.maxes,
            athlete_context.active_goal,
            program_plan.phase,
        ))

        # ── Create program record (or reopen the draft) ───────
        llm_client = create_llm_client(settings)
        saved_sessions: dict[tuple[int, int], dict] = {}
        saved_max_test = None
        prior_spend = 0.0
        if resume is not None:
            assert resume_program_id is not None   # resume is only loaded for an id
            program_id = resume_program_id
            saved_sessions, saved_max_test, prior_spend = _reopen_draft(conn, program_id)
        else:
            program_id = _create_program_record(
                conn, athlete_id, athlete_context, program_plan, settings, max_sessions,
                macrocycle=macrocycle,
                resume_record={"coach": coach, "max_sessions": max_sessions,
                               "plan": _plan_snapshot(program_plan), "effective_maxes": effective_maxes})

        # ── Step 3: RETRIEVE ──────────────────────────────────
        logger.info("=== Step 3: RETRIEVE ===")
        _t0 = time.perf_counter()
        retrieval_context = retrieve(athlete_context, program_plan, conn, vector_loader, settings=settings)
        logger.info("Step 3 complete", extra={"step": "retrieve", "program_id": program_id, "duration_seconds": round(time.perf_counter() - _t0, 2)})

        # ── Step 4+5: GENERATE + VALIDATE (session by session) ─
        logger.info("=== Step 4+5: GENERATE + VALIDATE ===")
        _t_gen_start = time.perf_counter()
        # Athlete-specific limit takes precedence over the global setting.
        # `is not None`, not `or`, so an explicit 0 ("no spend") is honored (A-L8).
        cost_limit = athlete_context.athlete.get("cost_limit_usd")
        if cost_limit is None:
            cost_limit = settings.cost_limit_per_program
        g = _GenerationRun(
            settings=settings, program_id=program_id, athlete_context=athlete_context,
            program_plan=program_plan, retrieval_context=retrieval_context,
            effective_maxes=effective_maxes, exercise_lookup=exercise_lookup,
            llm_client=llm_client, vector_loader=vector_loader, deadline=deadline,
            cost_limit=cost_limit, spend=_SpendGuard(cost_limit), saved_sessions=saved_sessions,
            anchor_scheme=(_snapshot_anchor_scheme(resume["plan"]) if resume is not None
                           else ANCHOR_SCHEME_WAVES),
        )
        if resume is not None:
            g.spend.preload(prior_spend, len(saved_sessions))

        days_per_week = len(program_plan.session_templates)
        total_planned = len(program_plan.weekly_targets) * days_per_week
        concurrency = max(1, GENERATION_WEEK_CONCURRENCY if week_concurrency is None else week_concurrency)
        outcomes = _run_weeks(g, conn, _schedule_weeks(program_plan, max_sessions), concurrency)

        return _finish_program(g, conn, outcomes, total_planned=total_planned, max_sessions=max_sessions,
                               saved_max_test=saved_max_test, t_gen_start=_t_gen_start)

    except LLMRunStop as e:
        logger.error(f"Generation stopped: {e}")
        conn.rollback()
        return None
    except ResumeError as e:
        logger.error(f"Cannot resume: {e}")
        conn.rollback()
        return None
    except Exception as e:
        import traceback
        logger.error(f"Generation failed: {e}\n{traceback.format_exc()}")
        conn.rollback()
        return None
    finally:
        conn.close()
        if vector_loader:
            try:
                vector_loader.close()
            except Exception as e:
                logger.debug(f"vector_loader.close() failed (non-fatal): {e}")


def _create_program_record(conn, athlete_id: int, athlete_context: AthleteContext, program_plan: ProgramPlan,
                           settings: Settings, max_sessions: int | None,
                           macrocycle: tuple[int, int] | None = None,
                           resume_record: dict | None = None) -> int:
    """INSERT the draft generated_programs row and commit; returns its id.
    `resume_record` (RESUME-1) is stored as generation_params.resume — what
    `run(resume_program_id=…)` needs to continue the draft exactly."""
    # recorded-only, not the estimation-merged dict: else a later real max
    # replacing an estimate reads as "strength progress" (audit5-L3)
    maxes_snapshot = athlete_context.recorded_maxes or athlete_context.maxes
    program_id = program_store.insert_program(
        conn,
        athlete_id=athlete_id,
        name=(f"{program_plan.phase.replace('_', ' ').title()} Block"
              + (f" {macrocycle[1] + 1} of macrocycle" if macrocycle else "") + f" — {date.today()}"),
        status="draft",
        phase=program_plan.phase,
        duration_weeks=program_plan.duration_weeks,
        sessions_per_week=program_plan.sessions_per_week,
        start_date=date.today(),
        athlete=athlete_context.athlete,
        maxes_snapshot=maxes_snapshot,
        generation_params={
            "model": settings.generation_model,
            "temperature": settings.generation_temperature,
            "top_k": settings.vector_search_top_k,
            "thinking": settings.generation_thinking or None,
            "effort": settings.generation_effort or None,
            **({"coach": _coach_record(athlete_context)} if _coach_record(athlete_context) else {}),
            **({"max_sessions": max_sessions} if max_sessions is not None else {}),
            **({"resume": resume_record} if resume_record is not None else {}),
        },
        macrocycle_id=macrocycle[0] if macrocycle else None,
        macrocycle_block_index=macrocycle[1] if macrocycle else None,
    )
    conn.commit()
    logger.info(f"Created program record: id={program_id}", extra={"program_id": program_id})
    return program_id


def _plan_or_resume(conn, settings, athlete_id: int, athlete_context, coach_constraints, resume: dict | None, *,
                    new_macrocycle: bool, macrocycle_id: int | None, macrocycle_weeks: int | None,
                    duration_weeks: int | None, dry_run: bool) -> tuple | None:
    """Step 2: PLAN — rebuilt from the draft's snapshot on a resume, else
    planned (for a macrocycle block when asked; a coach's forced phase yields
    to the block). Returns (plan, (macrocycle id, block index) or None), or
    None when the macrocycle has no block left to plan (CLEAN-4)."""
    logger.info("=== Step 2: PLAN ===")
    _t0 = time.perf_counter()
    mc_id, mc_index, mc_block = None, None, None
    if new_macrocycle or macrocycle_id is not None:
        mc_id, mc_index, mc_block = _macrocycle_block(conn, athlete_id, athlete_context, macrocycle_id,
                                                      macrocycle_weeks, dry_run)
        if mc_block is None:
            return None
    forced_phase = coach_constraints.phase if coach_constraints else None
    if forced_phase and mc_block is not None:
        logger.warning(f"Coach phase {forced_phase} ignored — the macrocycle block sets the phase")
        forced_phase = None
    if resume is not None:
        # the draft's own plan, exactly: principles / chunks are reloaded,
        # the weekly targets and session layout come from the snapshot
        snap = resume["plan"]
        program_plan = _apply_plan_snapshot(
            plan(athlete_context, conn, settings, block={"phase": snap["phase"], "weeks": snap["duration_weeks"]}),
            snap)
    else:
        program_plan = plan(athlete_context, conn, settings, duration_weeks=duration_weeks, block=mc_block,
                            phase=forced_phase,
                            intensity_cap=coach_constraints.intensity_cap if coach_constraints else None)
        if (mc_block is not None and mc_id is not None and mc_index is not None and not dry_run
                and program_plan.duration_weeks != int(mc_block["weeks"])):
            # BUG-9: plan's cold-start cap shortens a first program even under a
            # block; store the length the program really has, or the timeline
            # (start weeks, total) disagrees with it. Commits with the program.
            logger.info(f"Macrocycle {mc_id} block {mc_index + 1}: {mc_block['weeks']} → "
                        f"{program_plan.duration_weeks} weeks (first-program cap)")
            store_block_weeks(conn, mc_id, mc_index, program_plan.duration_weeks, "first program, capped")
    logger.info("Step 2 complete", extra={"step": "plan", "duration_seconds": round(time.perf_counter() - _t0, 2)})
    return program_plan, ((mc_id, mc_index) if mc_id is not None else None)


def _finish_program(g: "_GenerationRun", conn, outcomes: list, *, total_planned: int, max_sessions: int | None,
                    saved_max_test: dict | None, t_gen_start: float) -> int:
    """After the weeks: a deadline / cost abort keeps the draft with its reason;
    otherwise the max-test session, the audit (AGENT-0a) and EXPLAIN, and the
    rationale with its warnings. Returns the program id (CLEAN-4)."""
    program_id, program_plan = g.program_id, g.program_plan
    days_per_week = len(program_plan.session_templates)
    capped = max_sessions is not None and max_sessions < total_planned
    all_sessions_data: list[dict] = [s for o in outcomes for s in o.sessions]
    failed_sessions: list[str] = [f for o in outcomes for f in o.failed]
    flagged_sessions: list[str] = [f for o in outcomes for f in o.flagged]
    cumulative_cost = g.spend.spent

    reason = _abort_reason(outcomes, len(all_sessions_data), total_planned, g.cost_limit, cumulative_cost)
    if reason is not None:
        _mark_program_draft(conn, program_id, reason=reason)
        return program_id

    if capped:
        next_week = program_plan.weekly_targets[max_sessions // days_per_week].week_number
        next_day = program_plan.session_templates[max_sessions % days_per_week].day_number
        logger.info(f"  Session cap reached ({max_sessions}); stopping before W{next_week}D{next_day}")
    elif saved_max_test is not None:
        all_sessions_data.append(saved_max_test)        # resumed: built before the abort
    else:
        _add_max_test_session(conn, program_id, g.athlete_context, program_plan, g.exercise_lookup, all_sessions_data)

    logger.info("Step 4+5 complete", extra={
        "step": "generate_validate",
        "program_id": program_id,
        "duration_seconds": round(time.perf_counter() - t_gen_start, 2),
        "total_cost_usd": round(cumulative_cost, 4),
    })

    # Sessions that exhausted their retries were stored empty. The program
    # stays in 'draft' (its creation status); surface the gap loudly here
    # and in the rationale below so it isn't activated with holes in it.
    if failed_sessions:
        logger.error(
            f"Program {program_id} incomplete: {len(failed_sessions)} session(s) "
            f"failed generation ({', '.join(failed_sessions)}). "
            f"Re-run generation or fill the sessions in manually."
        )

    # ── Whole-program audit (AGENT-0a) — deterministic, never fails the program
    audit = _audit_program(g, conn, program_id, max_sessions if capped else None)
    if not capped:
        # GEN-2: one repair round over the audit's slot / volume errors
        repaired_audit, repaired = _repair_from_audit(g, conn, audit)
        if repaired:
            audit = _audit_program(g, conn, program_id, None) or repaired_audit
            fixed = {f"W{w}D{d}" for w, d in repaired}
            failed_sessions = [s for s in failed_sessions if s not in fixed]
            flagged_sessions = [s for s in flagged_sessions if s not in fixed]
            all_sessions_data = [s for s in all_sessions_data if (s["week"], s["day"]) not in repaired]
            all_sessions_data += [{"week": s["week"], "day": s["day"], "label": s["label"],
                                   "exercises": s["exercises"]}
                                  for s in load_program_sessions(conn, program_id, fetch=fetch_all)
                                  if (s["week"], s["day"]) in repaired]
            all_sessions_data.sort(key=lambda s: (s["week"], s["day"]))
        cumulative_cost = g.spend.spent

    # ── Step 6: EXPLAIN ───────────────────────────────────
    logger.info("=== Step 6: EXPLAIN ===")
    _t0 = time.perf_counter()
    explained, cumulative_cost = _explain_program(g, all_sessions_data, cumulative_cost, audit)
    skipped = explained.startswith(RATIONALE_SKIPPED_MARKER)
    rationale = _prefix_rationale_warnings(
        "" if skipped else explained, max_sessions if capped else None, len(all_sessions_data), total_planned,
        failed_sessions, flagged_sessions,
    )
    if skipped:
        # the skip note heads the rationale: is_resumable matches a stopped-run
        # marker at the start, and a flagged / partial banner above it hid it
        rationale = f"{explained}\n\n{rationale}".rstrip()
    execute(
        conn,
        "UPDATE generated_programs SET rationale = %s, updated_at = NOW() WHERE id = %s",
        (rationale, program_id),
    )
    conn.commit()

    logger.info("Step 6 complete", extra={"step": "explain", "program_id": program_id, "duration_seconds": round(time.perf_counter() - _t0, 2)})
    logger.info(
        f"Program {program_id} complete. "
        f"Total cost: ${cumulative_cost:.4f}",
        extra={"program_id": program_id, "total_cost_usd": round(cumulative_cost, 4)},
    )
    return program_id


def _abort_reason(outcomes: list, n_sessions: int, total_planned: int,
                  cost_limit: float, spent: float) -> str | None:
    """The draft rationale for a deadline / cost abort, or None when no week aborted.

    Weeks record their own abort. The reason comes from the week that hit a
    limit; the stop point is the earliest slot any week left ungenerated — a
    concurrent week that stopped on the shared flag ("stopped") may be earlier
    than the one that raised it (BUG-38).
    """
    aborts = sorted((o.abort for o in outcomes if o.abort is not None), key=lambda a: (a[1], a[2]))
    kind = next((a[0] for a in aborts if a[0] != "stopped"), None)
    if kind is None:
        return None
    _, week_number, day_number = aborts[0]
    if kind == "deadline":
        return (
            f"# Generation Aborted — Time Limit\n"
            f"Stopped before W{week_number}D{day_number}: the job's time "
            f"limit was reached. {n_sessions} of {total_planned} "
            f"sessions were generated. Re-run generation to continue."
        )
    # Store a self-explanatory rationale so a cost-truncated draft
    # is never mistaken for a finished program (A-L1).
    return (
        f"# Generation Aborted — Cost Limit\n"
        f"Stopped before W{week_number}D{day_number}: cost limit "
        f"${cost_limit:.2f} reached (spent ${spent:.4f}). "
        f"{n_sessions} of {total_planned} sessions were "
        f"generated. Re-run generation or raise the cost limit before "
        f"activating this program."
    )


def _add_max_test_session(conn, program_id: int, athlete_context: AthleteContext, program_plan: ProgramPlan,
                          exercise_lookup: dict, all_sessions_data: list[dict]) -> None:
    """Max test session (realization / intensification, or per the athlete's
    max_test preference — PLAN-2 §3.8): saved and appended to all_sessions_data."""
    peak_week = compute_peak_week(program_plan.weekly_targets)
    from plan import training_preferences
    max_test_pref = training_preferences(athlete_context.athlete)["max_test"]
    wants_max_test = {"always": True, "never": False}.get(
        max_test_pref, bool(PHASE_PROFILES.get(program_plan.phase, {}).get("includes_max_test")))
    if not wants_max_test or peak_week is None:
        return
    cap = (_coach_record(athlete_context) or {}).get("intensity_cap")
    if cap is not None and cap < 100:
        # a max single is 100% — the coach capped the block below that
        logger.info(f"  Max test skipped — coach intensity cap {cap}%")
        return
    max_test_day = compute_max_test_day(program_plan.session_templates, program_plan.sessions_per_week)
    logger.info(f"  Building max test session W{peak_week}D{max_test_day}")
    max_test_exercises = _build_max_test_session(athlete_context, exercise_lookup)
    max_test_template = SessionTemplate(
        day_number=max_test_day,
        label=MAX_TEST_LABEL,
        primary_movement="snatch",
        secondary_movements=["clean"],
        session_volume_share=0.0,
        notes="Work up to a max single on snatch and clean & jerk. Log new maxes.",
    )
    max_test_session_id = _save_session(
        conn, program_id, peak_week, max_test_day,
        max_test_template, max_test_exercises,
    )
    all_sessions_data.append({
        "week": peak_week,
        "day": max_test_day,
        "label": max_test_template.label,
        "session_id": max_test_session_id,
        "exercises": max_test_exercises,
    })


def _audit_report(g: "_GenerationRun", conn, program_id: int, max_sessions: int | None) -> dict:
    """`program_audit` over the program as stored on `conn` (uncommitted rows
    included) — computed, not stored."""
    plans = session_plans_from_plan(g.program_plan, g.athlete_context.level)
    if max_sessions is not None:
        plans = plans[:max_sessions]
    sessions = load_program_sessions(conn, program_id, fetch=fetch_all)
    retrieval_sets, chunk_texts = load_citation_context(conn, program_id, fetch=fetch_all)
    athlete = g.athlete_context.athlete if isinstance(g.athlete_context.athlete, dict) else {}
    return audit_program(
        sessions, plans,
        coach=_coach_record(g.athlete_context),
        avoid=(athlete.get("exercise_preferences") or {}).get("avoid") or [],
        faults=list(g.athlete_context.technical_faults or []),
        retrieval_sets=retrieval_sets, chunk_texts=chunk_texts,
    )


def _audit_program(g: "_GenerationRun", conn, program_id: int, max_sessions: int | None) -> dict | None:
    """Run `program_audit` over the stored program (sessions as saved, the max
    test and resumed sessions included) and store the report in
    generation_params.audit. Any failure is logged and returns None — the
    audit never fails a program or triggers a paid call (AGENT-0a)."""
    try:
        report = _audit_report(g, conn, program_id, max_sessions)
        # RAGX-6: the uncited-session count sits beside the report, so a
        # program generated without knowledge context is visible at a glance
        execute(conn, "UPDATE generated_programs SET generation_params = "
                      "COALESCE(generation_params, '{}'::jsonb) || jsonb_build_object('audit', %s::jsonb, "
                      "'sessions_without_context', %s::int) "
                      "WHERE id = %s", (json.dumps(report, default=str), report.get("sessions_without_context"),
                                        program_id))
        conn.commit()
        logger.info(f"Program audit: {report['counts']}", extra={"program_id": program_id})
        if report.get("sessions_without_context"):
            logger.warning(f"Program {program_id}: {report['sessions_without_context']} session(s) generated "
                           f"with no knowledge context", extra={"program_id": program_id})
        return report
    except Exception as e:                      # noqa: BLE001 — the audit is advisory
        logger.warning(f"Program audit failed (non-fatal): {e}")
        try:
            conn.rollback()
        except Exception:                       # noqa: BLE001
            pass
        return None


def _repair_from_audit(g: "_GenerationRun", conn, report: dict | None) -> tuple[dict | None, set]:
    """GEN-2: one repair round over the audit's empty-slot and weekly-volume
    errors (`audit_repair.repair_targets`). Targets go one at a time in (week,
    day) order: each is regenerated with the finding in its dynamic tail,
    swapped in and kept only when the re-audit has fewer errors and no new one
    (`audit_repair.accept`) before the next is generated — so a candidate is
    always dosed against the sessions that are stored, never against a
    rejected one (BUG-34). A rejected candidate is rolled back and its attempts
    marked superseded, and so is one an error interrupts (BUG-32).
    Returns (the audit of what is now stored, the (week, day) slots repaired).
    Never fails the program: an error (a flex outage too) ends the round and
    keeps what was already accepted.
    """
    if not AUDIT_REPAIR_ENABLED or not report or not error_keys(report):
        return report, set()
    if g.deadline is not None and g.deadline - time.monotonic() < AUDIT_REPAIR_MIN_SECONDS_LEFT:
        logger.info("Audit repair skipped: too close to the job deadline")
        return report, set()
    program_id = g.program_id
    current, repaired, rejected = report, set(), []
    before_id = 0
    pending: tuple[int, int] | None = None      # the slot being generated / swapped
    try:
        plans = session_plans_from_plan(g.program_plan, g.athlete_context.level)
        sessions = load_program_sessions(conn, program_id, fetch=fetch_all)
        logged = {(r["week_number"], r["day_number"]) for r in fetch_all(conn, """
            SELECT ps.week_number, ps.day_number FROM program_sessions ps
            JOIN training_logs tl ON tl.session_id = ps.id WHERE ps.program_id = %s""", (program_id,))}
        targets = sorted(t for t in repair_targets(report, sessions, plans) if (t[0], t[1]) not in logged)
        if not targets:
            return report, set()
        logger.info(f"Audit repair: regenerating {', '.join(f'W{w}D{d}' for w, d, _ in targets)}")
        before_id = last_attempt_id(fetch_all, conn, program_id)
        spent_before = g.spend.spent
        templates = {t.day_number: t for t in g.program_plan.session_templates}
        for w, d, note in targets:
            if not error_keys(current):
                break                       # an earlier repair cleared the rest: accept() could keep nothing more
            pending = (w, d)
            # re-read per target: the earlier repairs that were kept are in it
            saved, _max_test, _empty = _load_saved_sessions(conn, program_id)
            rg = dataclasses.replace(
                g, saved_sessions={k: v for k, v in saved.items() if k != (w, d)},
                generate_only={(w, d)}, session_notes={(w, d): note}, defer_save=True)
            schedule = [(wt, lim) for wt, lim in _schedule_weeks(g.program_plan, None) if wt.week_number <= w]
            outcomes = _run_weeks(rg, conn, schedule, 1)
            conn.commit()                   # the attempts' generation_log rows: paid whatever is kept
            cand = next((s for o in outcomes for s in o.sessions
                         if s.get("session_id") is None and (s["week"], s["day"]) == (w, d)), None)
            if not cand or not cand["exercises"] or d not in templates:
                rejected.append(f"W{w}D{d}")
                supersede_attempts(execute, conn, program_id, w, d, after_id=before_id)
                conn.commit()
                pending = None
                continue
            execute(conn, "DELETE FROM program_sessions WHERE program_id = %s AND week_number = %s "
                          "AND day_number = %s", (program_id, w, d))
            program_store.insert_session(conn, program_id, w, d, label=templates[d].label,
                                         focus_area=templates[d].primary_movement, exercises=cand["exercises"])
            supersede_attempts(execute, conn, program_id, w, d, up_to_id=before_id)
            after = _audit_report(g, conn, program_id, None)
            if accept(current, after):
                conn.commit()
                repaired.add((w, d))
                current = after
            else:
                conn.rollback()
                supersede_attempts(execute, conn, program_id, w, d, after_id=before_id)
                conn.commit()
                rejected.append(f"W{w}D{d}")
            pending = None
        execute(conn, "UPDATE generated_programs SET generation_params = COALESCE(generation_params, '{}'::jsonb) "
                      "|| jsonb_build_object('repair', %s::jsonb) WHERE id = %s",
                (json.dumps({"targets": [f"W{w}D{d}" for w, d, _ in targets],
                             "repaired": sorted(f"W{w}D{d}" for w, d in repaired), "rejected": rejected,
                             "cost_usd": round(g.spend.spent - spent_before, 4)}), program_id))
        conn.commit()
        logger.info(f"Audit repair: {len(repaired)} of {len(targets)} kept, "
                    f"${g.spend.spent - spent_before:.4f}", extra={"program_id": program_id})
        return current, repaired
    except (Exception, LLMRunStop) as e:   # noqa: BLE001 — a repair never fails the program
        logger.warning(f"Audit repair stopped ({len(repaired)} repaired, the rest kept as it was): {e}")
        try:
            conn.rollback()
            if pending is not None:
                # its logged attempts are not what the slot holds (BUG-32)
                supersede_attempts(execute, conn, program_id, *pending, after_id=before_id)
                conn.commit()
        except Exception as cleanup_error:      # noqa: BLE001
            logger.warning(f"Audit repair cleanup failed: {cleanup_error}")
        return current, repaired


RATIONALE_SKIPPED_MARKER = "# Rationale Skipped"     # web.queries.program._STOPPED_RATIONALE_MARKERS
RATIONALE_SKIPPED_TIME_LIMIT = (
    f"{RATIONALE_SKIPPED_MARKER} — Time Limit\n"
    "The sessions were generated, but the job's time limit was reached before "
    "the rationale step. Use \"Resume generation\" to write the rationale."
)


def _explain_program(g: "_GenerationRun", all_sessions_data: list[dict], cumulative_cost: float,
                     audit: dict | None = None) -> tuple[str, float]:
    """Step 6: (rationale, cumulative cost including the explain call)."""
    if g.cost_limit <= 0 or cumulative_cost > g.cost_limit:
        # Generation landed at/over the limit — don't spend more on the
        # rationale call, and don't hide that from the reader (AGT-L7).
        logger.warning("Skipping EXPLAIN — cost limit already reached")
        return (
            "# Rationale Skipped — Cost Limit\n"
            "The program generated, but the cost limit was reached before "
            "the rationale step. Re-run generation with a higher limit to "
            "get a full program rationale."
        ), cumulative_cost
    if g.deadline is not None and time.monotonic() > g.deadline:
        # BUG-7: the deadline was only checked before a session started, so a
        # late session plus EXPLAIN ran past the job timeout — arq reported the
        # job failed while this thread went on to write a complete program.
        # The note is a stopped-run marker: "Resume generation" re-runs EXPLAIN.
        logger.warning("Skipping EXPLAIN — job deadline reached")
        return RATIONALE_SKIPPED_TIME_LIMIT, cumulative_cost
    rationale, _in_tokens, _out_tokens, explain_cost = explain(
        athlete_context=g.athlete_context,
        plan=g.program_plan,
        program_sessions=all_sessions_data,
        llm_client=g.llm_client,
        settings=g.settings,
        audit=audit,
        deadline=g.deadline,
    )
    # The explain call is paid too — count it (AGT-L7); billed when OpenRouter says
    return rationale, cumulative_cost + explain_cost


def _coach_record(athlete_context) -> dict | None:
    """The applied coach constraints (generation_params.coach), tolerant of mocks."""
    value = getattr(athlete_context, "coach_constraints", None)
    return value if isinstance(value, dict) and value else None


def _prefix_rationale_warnings(rationale: str, session_cap: int | None, n_sessions: int,
                               total_planned: int, failed_sessions: list[str],
                               flagged_sessions: list[str] | None = None) -> str:
    """Prepend the partial-program (session cap), flagged-session and
    failed-session warnings."""
    if session_cap is not None:
        rationale = (
            f"# Partial Program — Session Cap\n"
            f"Generation was capped at {session_cap} session(s) for a model baseline run; "
            f"{n_sessions} of {total_planned} planned sessions exist. "
            f"Do not activate this program.\n\n" + rationale
        )
    if flagged_sessions:
        rationale = (
            f"# Review Before Activating\n"
            f"{len(flagged_sessions)} session(s) ran out of retries and were saved with unresolved "
            f"validation errors (see the generation log): {', '.join(flagged_sessions)}. Check them "
            f"before activating this program.\n\n" + rationale
        )
    if failed_sessions:
        rationale = (
            f"# Generation Warning\n"
            f"{len(failed_sessions)} session(s) could not be generated and were stored "
            f"empty: {', '.join(failed_sessions)}. Re-run generation before activating "
            f"this program.\n\n" + rationale
        )
    return rationale


def _make_vector_loader(settings: Settings):
    """The corpus retriever, imported from oly-ingestion at runtime. Returns None
    (and generation runs with NO knowledge context — every session prompt loses
    its [Cn] chunks) when the import or construction fails: missing `openai` in
    this venv, no OPENAI_API_KEY, or no DB. The agent's pyproject therefore
    lists `openai` + `tiktoken` as core dependencies; unit tests patch this to
    None so they never touch OpenAI or Postgres (DOG-1 finding)."""
    try:
        ingestion_path = Path(__file__).parent.parent / "oly-ingestion"
        if str(ingestion_path) not in sys.path:
            sys.path.insert(0, str(ingestion_path))
        from loaders.vector_loader import VectorLoader
        loader = VectorLoader(settings)
        logger.info("VectorLoader initialized")
        return loader
    except Exception as e:
        logger.warning(f"VectorLoader not available (vector search disabled): {e}")
        return None


# ── Concurrent weeks (AUD-4) ───────────────────────────────────

class _SpendGuard:
    """Program-level LLM spend shared by the week workers, plus the stop flag.

    try_start() admits a session while ``spent + in_flight × avg`` stays within
    the limit, where avg is the mean cost of the sessions finished so far (week
    1 always finishes first, so it is known before any concurrency). With
    nothing in flight that is exactly the sequential rule — abort once spent >
    limit — so concurrency adds no overshoot beyond the one session the
    sequential guard already allows. A limit of 0 means no spend: nothing
    starts (BUG-33 — ``0 > 0`` let one paid session through).
    """

    def __init__(self, limit: float):
        self.limit = limit
        self.spent = 0.0
        self._completed = 0
        self._in_flight = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()

    def try_start(self) -> bool:
        with self._lock:
            avg = self.spent / self._completed if self._completed else 0.0
            if self.limit <= 0 or self.spent + self._in_flight * avg > self.limit:
                return False
            self._in_flight += 1
            return True

    def finish(self, cost: float) -> None:
        with self._lock:
            self._in_flight -= 1
            self._completed += 1
            self.spent += cost

    def abandon(self) -> None:
        with self._lock:
            self._in_flight -= 1

    def preload(self, spent: float, sessions: int) -> None:
        """A resumed draft's earlier spend counts against the limit (RESUME-1)."""
        with self._lock:
            self.spent += spent
            self._completed += sessions

    def stop(self) -> None:
        self._stop.set()

    def stopped(self) -> bool:
        return self._stop.is_set()


@dataclass
class _WeekOutcome:
    week_number: int
    sessions: list[dict] = field(default_factory=list)   # all_sessions_data rows, day order
    templates: list = field(default_factory=list)        # SessionTemplate per row (deferred save)
    failed: list[str] = field(default_factory=list)
    flagged: list[str] = field(default_factory=list)     # saved with unresolved validation errors
    # ("deadline" | "cost" | "stopped", week, day); stopped = another week raised the flag
    abort: tuple[str, int, int] | None = None


def summarize_block_template(exercises: list[dict], max_chars: int = BLOCK_TEMPLATE_MAX_CHARS) -> str | None:
    """Compact form of one session for later weeks' prompts (AUD-4):
    ``Snatch 2x3 @ 55%, 5x2 @ 75%; Back Squat 5x5 @ 72%``, consecutive rows
    of one exercise merged, cut at a whole exercise to ≤ max_chars. None for an
    empty (failed) session."""
    groups: list[tuple[str, list[str]]] = []
    for ex in sorted(exercises, key=lambda e: e.get("exercise_order") or 0):
        name = ex.get("exercise_name")
        if not name:
            continue
        dose = f"{ex.get('sets')}x{ex.get('reps')}"
        pct = ex.get("intensity_pct")
        if pct is not None:
            try:
                dose += f" @ {float(pct):g}%"
            except (TypeError, ValueError):
                pass
        if groups and groups[-1][0] == name:
            groups[-1][1].append(dose)
        else:
            groups.append((name, [dose]))
    if not groups:
        return None
    text = "; ".join(f"{name} {', '.join(doses)}" for name, doses in groups)
    if len(text) <= max_chars:
        return text
    cut = text[: max_chars - 2]
    if "; " in cut:
        cut = cut[: cut.rfind("; ")]
    return cut + " …"


def _block_templates_from(week: _WeekOutcome) -> dict[int, str]:
    """{day_number: summary} of a generated (or replayed) week — a wave's
    anchor week, for the rest of its wave and the next wave's first week."""
    out: dict[int, str] = {}
    for s in week.sessions:
        summary = summarize_block_template(s["exercises"])
        if summary:
            out[s["day"]] = summary
    return out


def _waves(scheduled: list[tuple], anchors: dict[int, int]) -> list[list[tuple]]:
    """`scheduled` split into consecutive waves; each wave's first entry is
    its anchor week (scheduled is a (week, day)-ordered prefix of the plan)."""
    waves: list[list[tuple]] = []
    current = None
    for wt, limit in scheduled:
        anchor = anchors.get(wt.week_number, current)
        if not waves or anchor != current:
            waves.append([])
            current = anchor
        waves[-1].append((wt, limit))
    return waves


# ── Generation state + per-session steps (AUD-6 split of run) ──

@dataclass
class _GenerationRun:
    """Everything a session needs that is fixed for the whole program.

    Shared read-only by the week workers, except `spend` (locked) and
    `session_context_cache`, which only the main thread touches (retrieval
    never runs on a worker — AUD-4)."""
    settings: Settings
    program_id: int
    athlete_context: AthleteContext
    program_plan: ProgramPlan
    retrieval_context: RetrievalContext
    effective_maxes: dict[str, float]
    exercise_lookup: dict
    llm_client: object
    vector_loader: object
    deadline: float | None
    cost_limit: float
    spend: "_SpendGuard"
    session_context_cache: dict[str, list[dict]] = field(default_factory=dict)  # query → chunks (RAG-H4)
    # RESUME-1: {(week, day): {"session_id", "label", "exercises"}} already saved
    # in the draft being resumed — replayed, never regenerated
    saved_sessions: dict[tuple[int, int], dict] = field(default_factory=dict)
    anchor_scheme: str = ANCHOR_SCHEME_WAVES     # a resumed pre-DOG-2e draft: ANCHOR_SCHEME_FIRST_WEEK
    # FEAT-1: regenerate only these (week, day) slots — every other slot is
    # replayed when saved and skipped when not (None = generate every slot)
    generate_only: set[tuple[int, int]] | None = None
    # FEAT-1: per-slot request text for the prompt's dynamic tail
    session_notes: dict[tuple[int, int], str] = field(default_factory=dict)
    # FEAT-1: keep generated sessions in the outcome instead of inserting them;
    # the caller swaps the old row for the new one in one transaction
    defer_save: bool = False
    available_exercise_names: list[str] = field(init=False)
    fault_exercise_names: list[str] | None = field(init=False)

    def __post_init__(self):
        self.available_exercise_names = [e["name"] for e in self.retrieval_context.available_exercises]
        # Flat list of fault-correction exercise names for validate_session's fault-coverage check
        self.fault_exercise_names = (
            [ex["name"] for exs in self.retrieval_context.fault_exercises.values() for ex in exs]
            if self.retrieval_context.fault_exercises else None
        )


@dataclass
class _WeekState:
    """Within-week running state; reset every week, so weeks are independent."""
    cumulative_reps: dict[str, int] = field(default_factory=dict)   # Prilepin zone → comp-lift reps
    already_prescribed: list[dict] = field(default_factory=list)


def _schedule_weeks(program_plan: ProgramPlan, max_sessions: int | None) -> list[tuple]:
    """[(week_target, day_limit)] for every week with at least one session to
    generate; max_sessions keeps the first N sessions in (week, day) order."""
    days_per_week = len(program_plan.session_templates)

    def _day_limit(week_index: int) -> int:
        if max_sessions is None:
            return days_per_week
        return max(0, min(days_per_week, max_sessions - week_index * days_per_week))

    return [(wt, _day_limit(i)) for i, wt in enumerate(program_plan.weekly_targets) if _day_limit(i) > 0]


def _run_weeks(g: _GenerationRun, conn, scheduled: list[tuple], concurrency: int) -> list["_WeekOutcome"]:
    """Scheduling (AUD-4).

    Week 1 runs first, alone; weeks 2..N then run up to
    GENERATION_WEEK_CONCURRENCY at a time (days in order within a week).
    Trade-off: a week can't see the week before it, so continuity comes
    from week 1 instead — each later session's prompt carries week 1's
    same-day session as the block's template. Anchoring on week 1 (not
    N−1) is what lets weeks 2..N run in parallel; it also stops the
    week-to-week drift a chained N−1 anchor would allow (Jerk → Push
    Jerk → Jerk from Behind Neck, program 29). Week 1 going first also
    warms the prompt cache before the concurrent calls. The anchor is
    passed at every concurrency, so prompts (and the rows they produce)
    do not depend on the setting; 1 reproduces the sequential run.

    Waves (DOG-2e): a mid-block deload ends a wave, and the week after it
    is the next wave's anchor (`_wave_anchor_weeks`) — generated alone
    once every earlier week is done, shown the previous anchor's same-day
    session with a rotate-the-variants instruction; the rest of its wave
    then runs concurrently anchored on it. Without a mid-block deload there
    is one wave and this is exactly the week-1 scheme above. A resumed
    draft's saved anchor-week sessions are replayed into its outcome, so
    they anchor the wave with no LLM call (RESUME-1). A resumed draft made
    before DOG-2e (`g.anchor_scheme` first_week) stays one wave on its first
    week, so its remaining weeks match the ones already saved.
    """
    outcomes: list[_WeekOutcome] = []
    head_anchor = BlockAnchor()        # wave 1's first week has no template
    targets = g.program_plan.weekly_targets
    anchors = (_wave_anchor_weeks(targets) if g.anchor_scheme == ANCHOR_SCHEME_WAVES
               else {wt.week_number: targets[0].week_number for wt in targets})
    for wave in _waves(scheduled, anchors):
        if outcomes and g.spend.stopped():
            break
        (head, head_limit), rest = wave[0], wave[1:]
        outcomes.append(_generate_week(g, head, conn, head_limit, head_anchor))
        anchor = BlockAnchor(head.week_number, _block_templates_from(outcomes[-1]))
        if rest and not g.spend.stopped():
            if concurrency == 1 or len(rest) == 1:
                for wt, limit in rest:
                    outcomes.append(_generate_week(g, wt, conn, limit, anchor))
                    if g.spend.stopped():
                        break
            else:
                outcomes += _run_weeks_concurrently(g, conn, rest, anchor, concurrency)
        head_anchor = dataclasses.replace(anchor, new_wave=True)
    return outcomes


def _run_weeks_concurrently(g: _GenerationRun, conn, rest: list[tuple], anchor: BlockAnchor,
                            concurrency: int) -> list["_WeekOutcome"]:
    """Weeks 2..N on a thread pool; sessions are saved here, on the main
    thread's connection, in (week, day) order. Re-raises the first worker error
    after the pool has joined."""
    # Retrieval stays on this thread, in the sequential order, so the
    # query cache fills exactly as it would sequentially.
    prefetched = {
        wt.week_number: {
            t.day_number: _session_chunks(g, wt, t)
            for t in g.program_plan.session_templates[:limit]
            if (wt.week_number, t.day_number) not in g.saved_sessions
        }
        for wt, limit in rest
    }
    outcomes: list[_WeekOutcome] = []
    error: BaseException | None = None
    with ThreadPoolExecutor(
        max_workers=min(concurrency, len(rest)), thread_name_prefix="gen-week",
    ) as pool:
        futures = [pool.submit(_week_worker, g, wt, limit, anchor, prefetched[wt.week_number])
                   for wt, limit in rest]
        try:
            for fut in futures:  # week order: rows are inserted by (week, day)
                failed = False
                try:
                    out = fut.result()
                except BaseException as e:
                    if not fut.done():
                        raise               # interrupted while waiting (Ctrl-C), not a worker error
                    error = error or e
                    # RESUME-1: keep what the failed week did finish, so a resume
                    # doesn't pay for it again (LLMRunStop is a BaseException)
                    out, failed = getattr(e, "partial_week", None), True
                    if out is None:
                        continue
                # completed weeks are saved even after another week failed (RESUME-1)
                for session, template in zip(out.sessions, out.templates, strict=True):
                    if session.get("session_id") is None:          # replayed sessions are saved already
                        session["session_id"] = _save_session(
                            conn, g.program_id, session["week"], session["day"],
                            template, session["exercises"],
                        )
                if not failed:
                    outcomes.append(out)
        except BaseException:
            g.spend.stop()  # a failed save: stop the workers before the pool joins them
            raise
    if error is not None:
        raise error
    return outcomes


def _week_worker(g: _GenerationRun, week_target, day_limit: int, anchor: BlockAnchor,
                 prefetched: dict[int, list[dict]]) -> "_WeekOutcome":
    # Own psycopg2 connection per worker — never share one
    # across threads. It carries only generation_log writes.
    worker_conn = get_connection(g.settings.database_url)
    try:
        out = _generate_week(
            g, week_target, worker_conn, day_limit, anchor,
            prefetched=prefetched, save=False,
        )
        worker_conn.commit()
        return out
    except BaseException:
        g.spend.stop()
        worker_conn.rollback()
        raise
    finally:
        worker_conn.close()


def _generate_week(g: _GenerationRun, week_target, conn, day_limit: int, anchor: BlockAnchor,
                   prefetched: dict[int, list[dict]] | None = None, save: bool = True) -> "_WeekOutcome":
    """Generate one week's sessions in day order on `conn`.

    Weeks are independent: the Prilepin budget (week_cumulative_reps)
    and the already-prescribed list reset every week, and the only
    program-level state — spend, the stop flag — lives in `g.spend`.
    `prefetched` ({day: chunks}) replaces retrieval on worker threads;
    `save=False` buffers sessions for the main thread to insert in
    (week, day) order.
    """
    week = _WeekState()
    outcome = _WeekOutcome(week_target.week_number)
    try:
        for session_template in g.program_plan.session_templates[:day_limit]:
            saved = g.saved_sessions.get((week_target.week_number, session_template.day_number))
            if saved is not None:
                _replay_saved_session(g, week_target, session_template, week, outcome, saved)
                continue
            if g.generate_only is not None and \
                    (week_target.week_number, session_template.day_number) not in g.generate_only:
                continue        # FEAT-1: not the slot being regenerated, and nothing saved there
            if g.spend.stopped():       # another week hit the deadline / cost limit / an error
                outcome.abort = ("stopped", week_target.week_number, session_template.day_number)
                break
            logger.info(
                f"  Generating W{week_target.week_number}D{session_template.day_number}: {session_template.label}"
            )
            prefetched_chunks = prefetched[session_template.day_number] if prefetched is not None else None
            if not _generate_session(g, conn, week_target, session_template, week, outcome,
                                     anchor, prefetched_chunks, save and not g.defer_save):
                break
    except BaseException as e:
        try:
            e.partial_week = outcome    # ty: ignore[missing-attribute] — RESUME-1: the main thread saves what finished
        except AttributeError:
            pass
        raise
    return outcome


def _replay_saved_session(g: _GenerationRun, week_target, session_template, week: _WeekState,
                          outcome: "_WeekOutcome", saved: dict) -> None:
    """A session the resumed draft already holds (RESUME-1): no LLM call — its
    exercises feed the week's Prilepin running total and already-prescribed
    list exactly as if it had just been generated, and it joins the outcome
    (with its session_id, so nothing saves it again)."""
    logger.info(f"  W{week_target.week_number}D{session_template.day_number}: kept from the draft")
    validation = validate_session(
        session_exercises=saved["exercises"],
        week_target=asdict(week_target),
        active_principles=[],
        athlete=g.athlete_context.athlete,
        week_cumulative_reps=week.cumulative_reps,
        week_already_prescribed=week.already_prescribed,
    )
    for zone, reps in validation.session_comp_reps.items():
        week.cumulative_reps[zone] = week.cumulative_reps.get(zone, 0) + reps
    for ex in saved["exercises"]:
        week.already_prescribed.append({**ex, "day_number": session_template.day_number})
    outcome.sessions.append({
        "week": week_target.week_number,
        "day": session_template.day_number,
        "label": saved.get("label") or session_template.label,
        "session_id": saved["session_id"],
        "exercises": saved["exercises"],
    })
    outcome.templates.append(session_template)


def _session_chunks(g: _GenerationRun, week_target, session_template) -> list[dict]:
    """Per-session knowledge context (RAG-H4): this template's own query
    (cached per template + phase + intensity band), fault chunks
    round-robined, per-source cap — not the same four snippets for all
    sixteen sessions. Called on the main thread only: the VectorLoader holds a
    psycopg2 connection and the query cache is a plain dict (AUD-4)."""
    return retrieve_session_context(
        g.vector_loader, g.athlete_context, g.program_plan, session_template, week_target,
        g.retrieval_context, top_k=g.settings.vector_search_top_k, cache=g.session_context_cache,
    )


def _session_principles(g: _GenerationRun, week_target, session_template) -> list[dict]:
    """Per-session principle selection (RAG-H3): the plan's list is a
    phase/level superset; apply every condition field for THIS week and THIS
    day's primary movement before prompting/validating. AUD-1: ranked by
    overlap with this session's retrieval query and capped per category;
    limited to what the prompt shows so the validator enforces exactly the
    rules the model saw."""
    session_state = build_session_state(
        g.athlete_context, g.program_plan, week_target.week_number, session_template
    )
    return select_principles(
        g.retrieval_context.active_principles, session_state,
        limit=MAX_PRINCIPLES_IN_PROMPT,
        query=build_session_query(g.athlete_context, g.program_plan, session_template, week_target),
    )


def _retrieval_set(session_chunks: list[dict]) -> list[dict]:
    """What this call was shown, labelled as in the prompt — logged with
    every attempt so retrieval can be audited per call (RAG-M5). A population
    chunk (RAGX-8) carries its `population`, which the audit's citation check
    reads: it is advice for the athlete, so it names no exercise."""
    return [
        {
            "label": f"C{i}", "id": c.get("id"), "chunk_type": c.get("chunk_type"),
            "source_id": c.get("source_id"), "similarity": c.get("similarity"),
            "score": c.get("score"), "session_query": c.get("session_query"),
            **({"population": c["population"]} if c.get("population") else {}),
        }
        for i, c in enumerate(session_chunks[:MAX_CONTEXT_CHUNKS], 1)
    ]


def _admit_session(g: _GenerationRun, outcome: "_WeekOutcome", week_number: int, day_number: int) -> bool:
    """The deadline and cost guards; on False the week's abort is recorded and
    every week is told to stop. On True one session is in flight in `g.spend`."""
    # Deadline guard — the ARQ job timeout can only cancel the
    # awaiting coroutine, never this worker thread, so the thread
    # must stop itself before the deadline (WEB-M8). The draft is
    # marked once, by the main thread, after every week returns.
    if g.deadline is not None and time.monotonic() > g.deadline:
        logger.error(
            f"Job deadline reached. Aborting before W{week_number}D{day_number}."
        )
        outcome.abort = ("deadline", week_number, day_number)
        g.spend.stop()
        return False
    # Cost guard (limit hoisted above the loop; also gates EXPLAIN).
    # try_start also counts sessions other weeks have in flight.
    if not g.spend.try_start():
        logger.error(
            f"Cost limit ${g.cost_limit:.2f} reached "
            f"(spent ${g.spend.spent:.4f}). Aborting before "
            f"W{week_number}D{day_number}."
        )
        outcome.abort = ("cost", week_number, day_number)
        g.spend.stop()
        return False
    return True


def _resolve_session_exercises(g: _GenerationRun, exercises: list[dict], week_number: int, day_number: int,
                               session_chunks: list[dict]) -> list[dict]:
    """Exercise ids, absolute weights and [Cn]-citation chunk ids."""
    exercises = resolve_exercise_ids(exercises, g.exercise_lookup)
    unresolved = [ex.get("exercise_name") for ex in exercises if ex.get("exercise_id") is None]
    if unresolved:
        logger.warning(
            f"W{week_number}D{day_number}: {len(unresolved)} exercise(s) have no "
            f"exercise_id (will store with NULL): {unresolved}"
        )
    exercises = resolve_weights(exercises, g.effective_maxes)
    # Trace against what THIS session was shown: [Cn] citations in the
    # rationale map onto the labelled list; [none] stores no chunk (BUG-30)
    return attach_source_chunk_ids(exercises, {"context_chunks": session_chunks[:MAX_CONTEXT_CHUNKS]})


def _generate_session(g: _GenerationRun, conn, week_target, session_template, week: _WeekState,
                      outcome: "_WeekOutcome", anchor: BlockAnchor,
                      prefetched_chunks: list[dict] | None, save: bool) -> bool:
    """Prompt → guards → generate/validate → resolve → save one session.

    Returns False when the deadline or cost guard stopped the week (the abort
    is on `outcome`); a failed generation is stored empty and returns True.
    """
    week_number = week_target.week_number
    day_number = session_template.day_number

    # Session rep target from the week's volume table (Prilepin / Medvedev — PLAN-3d)
    from shared.volume_tables import session_rep_target as _session_rep_target
    session_rep_target = _session_rep_target(
        getattr(week_target, "volume_table", "prilepin"),
        intensity_floor=week_target.intensity_floor,
        intensity_ceiling=week_target.intensity_ceiling,
        session_volume_share=session_template.session_volume_share,
        volume_modifier=week_target.volume_modifier,
        sessions_per_week=len(g.program_plan.session_templates),
        level=g.athlete_context.level,
        phase=g.program_plan.phase,
    )
    cumulative_comp_reps = sum(week.cumulative_reps.values())
    session_principles = _session_principles(g, week_target, session_template)
    session_chunks = (
        prefetched_chunks if prefetched_chunks is not None
        else _session_chunks(g, week_target, session_template)
    )

    prompt = build_session_prompt(
        athlete_context=g.athlete_context,
        week_target=week_target,
        session_template=session_template,
        retrieval_context=g.retrieval_context,
        week_number=week_number,
        duration_weeks=g.program_plan.duration_weeks,
        already_prescribed=week.already_prescribed,
        session_rep_target=session_rep_target,
        cumulative_comp_reps=cumulative_comp_reps,
        effective_maxes=g.effective_maxes,
        phase=g.program_plan.phase,
        sessions_per_week=g.program_plan.sessions_per_week,
        active_principles=session_principles,
        context_chunks=session_chunks,
        block_anchor=anchor,
        session_note=g.session_notes.get((week_number, day_number)),
    )

    if not _admit_session(g, outcome, week_number, day_number):
        return False

    try:
        result = generate_session_with_retries(
            prompt=prompt,
            llm_client=g.llm_client,
            settings=g.settings,
            available_exercise_names=g.available_exercise_names,
            week_target=asdict(week_target),
            athlete=g.athlete_context.athlete,
            active_principles=session_principles,
            week_cumulative_reps=week.cumulative_reps,
            program_id=g.program_id,
            week_number=week_number,
            day_number=day_number,
            conn=conn,  # this week's connection: generation_log rows per attempt
            fault_exercise_names=g.fault_exercise_names,
            retrieval_set=_retrieval_set(session_chunks),
            week_already_prescribed=week.already_prescribed,
            available_complexes=getattr(g.retrieval_context, "available_complexes", None),
            session_rep_target=session_rep_target,
            deadline=g.deadline,   # BUG-7: no retry starts past it; the last call is timed out at it
        )
    except BaseException:
        g.spend.abandon()
        raise

    g.spend.finish(result.cost_usd)     # the sum of its generation_log rows (BUG-75)

    if result.exercises is None:
        outcome.failed.append(f"W{week_number}D{day_number}")
        logger.warning(
            f"  W{week_number}D{day_number} generation failed — "
            f"storing empty session"
        )
        exercises = []
    else:
        exercises = result.exercises
        if result.status == "flagged":
            outcome.flagged.append(f"W{week_number}D{day_number}")
    exercises = _resolve_session_exercises(g, exercises, week_number, day_number, session_chunks)

    # Accumulate volume for next session's context
    validation = validate_session(
        session_exercises=exercises,
        week_target=asdict(week_target),
        active_principles=session_principles,
        athlete=g.athlete_context.athlete,
        week_cumulative_reps=week.cumulative_reps,
        week_already_prescribed=week.already_prescribed,
    )
    for zone, reps in validation.session_comp_reps.items():
        week.cumulative_reps[zone] = week.cumulative_reps.get(zone, 0) + reps

    # Persist session to DB — inline weeks save as they go; worker
    # weeks buffer and the main thread inserts them in week order
    session_id = _save_session(
        conn, g.program_id, week_number, day_number,
        session_template, exercises,
    ) if save else None

    # Track for within-week context
    for ex in exercises:
        week.already_prescribed.append({**ex, "day_number": day_number})

    outcome.sessions.append({
        "week": week_number,
        "day": day_number,
        "label": session_template.label,
        "session_id": session_id,
        "exercises": exercises,
    })
    outcome.templates.append(session_template)
    return True


# ── DB helpers ─────────────────────────────────────────────────

def _save_session(
    conn, program_id, week_number, day_number, session_template, exercises
) -> int:
    """Persist a program session + its exercises (program_store, CLEAN-2) and commit."""
    session_id, _ = program_store.insert_session(
        conn, program_id, week_number, day_number,
        label=session_template.label, focus_area=session_template.primary_movement, exercises=exercises,
    )
    conn.commit()
    return session_id


def _mark_program_draft(conn, program_id: int, reason: str | None = None):
    """Keep a program in 'draft'. When `reason` is given (cost-limit abort), also
    store it as the rationale so the truncated draft explains itself (A-L1)."""
    if reason is not None:
        execute(
            conn,
            "UPDATE generated_programs SET status = 'draft', rationale = %s, "
            "updated_at = NOW() WHERE id = %s",
            (reason, program_id),
        )
    else:
        execute(
            conn,
            "UPDATE generated_programs SET status = 'draft', updated_at = NOW() WHERE id = %s",
            (program_id,),
        )
    conn.commit()


def _macrocycle_block(conn, athlete_id: int, ctx: AthleteContext, macrocycle_id: int | None,
                      macrocycle_weeks: int | None, dry_run: bool) -> tuple[int | None, int, dict | None]:
    """(macrocycle_id, block_index, block) to generate (PLAN-3e).

    New macrocycle: plan the blocks and store them (not on a dry run, which
    prints them). Existing one: the first block without a program; when every
    block has one the macrocycle is marked completed and the block is None.
    """
    if macrocycle_id is None:
        total = macrocycle_weeks_for(ctx.weeks_to_competition, macrocycle_weeks)
        competition = ctx.weeks_to_competition is not None
        blocks = plan_blocks(ctx.level, total, competition=competition)
        if dry_run:
            print(f"\nMACROCYCLE: {total} weeks{' to the meet' if competition else ''}")
            for i, b in enumerate(blocks, 1):
                print(f"  {i}. {b['phase']:<16} {b['weeks']} wks  {b['note']}")
            return None, 0, blocks[0]
        comp_date = (ctx.active_goal or {}).get("competition_date") if competition else None
        # Not committed here (BUG-9): the macrocycle — and the abandoning of the
        # athlete's previous one — commit with the program record, so a PLAN
        # failure rolls both back instead of leaving an empty active macrocycle.
        mc_id = create_macrocycle(conn, athlete_id, blocks, comp_date)
        logger.info(f"Macrocycle {mc_id} planned: {[(b['phase'], b['weeks']) for b in blocks]}")
        return mc_id, 0, blocks[0]
    mc = load_macrocycle(conn, macrocycle_id, athlete_id)
    if not mc or mc["status"] != "active":
        raise ValueError(f"Macrocycle {macrocycle_id} is not an active macrocycle of athlete {athlete_id}")
    idx = next_block_index(conn, macrocycle_id)
    pending = unfinished_blocks_before(conn, macrocycle_id, idx)
    if pending:
        # BUG-9: the generate page only offers the next block once every earlier
        # one is completed or abandoned; a direct POST must not skip ahead
        raise ValueError(f"Macrocycle {macrocycle_id}: block {pending[0] + 1} is not completed — finish, "
                         f"resume or delete it before generating block {idx + 1}")
    if idx >= len(mc["blocks"]):
        execute(conn, "UPDATE macrocycles SET status = 'completed', updated_at = now() WHERE id = %s",
                (macrocycle_id,))
        conn.commit()
        logger.info(f"Macrocycle {macrocycle_id} has no blocks left — marked completed")
        return macrocycle_id, idx, None
    return macrocycle_id, idx, mc["blocks"][idx]


def _print_plan(ctx: AthleteContext, p: ProgramPlan):
    """Print plan summary for dry-run mode."""
    print(f"\n{'='*60}")
    print(f"PLAN: {p.phase.upper()} — {p.duration_weeks} weeks")
    print(f"Athlete: {ctx.athlete['name']} ({ctx.level})")
    print(f"Sessions/week: {p.sessions_per_week}")
    print(f"Cold start: {'yes' if ctx.previous_program is None else 'no'}")
    print("\nWeekly targets:")
    for wt in p.weekly_targets:
        deload = " [DELOAD]" if wt.is_deload else ""
        print(
            f"  Week {wt.week_number}{deload}: "
            f"{wt.intensity_floor}-{wt.intensity_ceiling}% | "
            f"vol={wt.volume_modifier:.0%} | "
            f"target {wt.total_competition_lift_reps} comp reps"
        )
    print("\nSession templates:")
    for st in p.session_templates:
        print(f"  D{st.day_number}: {st.label} ({st.session_volume_share:.0%} volume)")
    print(f"\nPrinciples loaded: {len(p.active_principles)}")
    print(f"{'='*60}\n")


# ── CLI ────────────────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Generate a training program for an athlete")
    parser.add_argument("--athlete-id", type=int, required=True,
                        help="Athlete ID from the athletes table")
    parser.add_argument("--dry-run", action="store_true",
                        help="Run ASSESS + PLAN only; don't call LLM or write sessions")
    parser.add_argument("--weeks", type=int, default=None,
                        help="Block length; clamped to the athlete's level bounds, ignored when a competition date fixes it (PLAN-1)")
    parser.add_argument("--macrocycle", type=int, nargs="?", const=0, default=None, metavar="WEEKS",
                        help="Plan a macrocycle to the goal's competition date (else WEEKS, default "
                             "MACROCYCLE_WEEKS_DEFAULT) and generate its first block (PLAN-3e)")
    parser.add_argument("--resume", type=int, default=None, metavar="PROGRAM_ID",
                        help="continue an aborted / failed draft of this athlete (RESUME-1)")
    parser.add_argument("--macrocycle-id", type=int, default=None,
                        help="Generate the next block of this macrocycle (PLAN-3e)")
    args = parser.parse_args()

    settings = Settings()
    program_id = run(args.athlete_id, settings, dry_run=args.dry_run, duration_weeks=args.weeks,
                     new_macrocycle=args.macrocycle is not None,
                     macrocycle_weeks=args.macrocycle or None,
                     macrocycle_id=args.macrocycle_id, resume_program_id=args.resume)

    if program_id:
        print(f"\nProgram generated: id={program_id}")
        print(f"View in DB: SELECT * FROM generated_programs WHERE id = {program_id};")
    elif not args.dry_run:
        print("\nProgram generation failed. Check logs above.")
        sys.exit(1)
