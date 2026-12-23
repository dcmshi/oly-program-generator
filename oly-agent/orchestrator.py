# oly-agent/orchestrator.py
"""
Main agent pipeline: runs all 6 steps in order to generate a program.

The weeks themselves (GENERATE + VALIDATE, session by session) are scheduled by
`week_scheduler`; resuming a draft is `program_resume`.

Usage:
    python orchestrator.py --athlete-id 1
    python orchestrator.py --athlete-id 1 --dry-run   # ASSESS + PLAN only, no generation
"""

import argparse
import json
import logging
import sys
import time
from pathlib import Path

import program_store
from assess import assess
from audit_repair import accept, error_keys, repair_targets
from coach import CoachConstraints, apply_constraints
from explain import explain
from macrocycle import (
    create_macrocycle,
    load_macrocycle,
    next_block_index,
    plan_blocks,
    store_block_weeks,
    unfinished_blocks_before,
)
from macrocycle import macrocycle_weeks as macrocycle_weeks_for
from max_test import MAX_TEST_LABEL, build_max_test_session, compute_max_test_day, compute_peak_week
from models import AthleteContext, ProgramPlan, SessionTemplate
from phase_profiles import PHASE_PROFILES
from plan import plan
from prefs import training_preferences
from program_audit import (
    audit_program,
    last_attempt_id,
    load_citation_context,
    load_program_sessions,
    session_plans_from_plan,
)
from program_resume import (
    ANCHOR_SCHEME_WAVES,
    ResumeError,
    apply_plan_snapshot,
    load_resume,
    load_saved_sessions,
    plan_snapshot,
    reopen_draft,
    snapshot_anchor_scheme,
)
from rationale_markers import (
    GENERATION_ABORTED_COST_LIMIT,
    GENERATION_ABORTED_TIME_LIMIT,
    GENERATION_WARNING,
    PARTIAL_PROGRAM,
    RATIONALE_SKIPPED,
    RATIONALE_SKIPPED_COST_LIMIT,
    RATIONALE_SKIPPED_TIME_LIMIT,
    REVIEW_BEFORE_ACTIVATING,
)
from retrieve import retrieve
from run_trace import RunTrace
from week_scheduler import (
    GenerationRun,
    KnowledgeLoader,
    SlotRequest,
    SlotResult,
    SpendGuard,
    WeekOutcome,
    regenerate_slots,
    resolve_cost_limit,
    run_weeks,
    save_session,
    schedule_weeks,
)
from weight_resolver import apply_projected_maxes

from shared.config import Settings
from shared.constants import AUDIT_REPAIR_ENABLED, AUDIT_REPAIR_MIN_SECONDS_LEFT, GENERATION_WEEK_CONCURRENCY
from shared.db import execute, fetch_all, get_connection
from shared.llm import LLMRunStop, create_llm_client
from shared.timeutil import today_in_tz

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
            the program has left; None = GENERATION_WEEK_CONCURRENCY, 1 = sequential.
            Week 1 always runs first and alone; the first week after a mid-block
            deload starts a new wave (DOG-2e), and only the rest of its wave
            waits for it (`week_scheduler.run_weeks`).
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
    trace = RunTrace("generate" if resume_program_id is None else "resume")
    conn = get_connection(settings.database_url)

    vector_loader = make_vector_loader(settings)

    # ── Build exercise lookup (name -> id) ────────────────────
    exercise_lookup = program_store.exercise_lookup(conn)

    try:
        resume = None
        if resume_program_id is not None:
            resume = load_resume(conn, resume_program_id, athlete_id)
            coach, max_sessions = resume["coach"], resume["max_sessions"]
            new_macrocycle, macrocycle_id = False, None

        # ── Step 1: ASSESS ────────────────────────────────────
        logger.info(f"=== Step 1: ASSESS (athlete {athlete_id}) ===")
        _t0 = time.perf_counter()
        with trace.step("assess"):
            athlete_context = assess(athlete_id, conn)
        coach_constraints = CoachConstraints.from_json(coach) if coach else None
        athlete_context = apply_constraints(athlete_context, coach_constraints)
        if athlete_context.coach_constraints:
            logger.info(f"Coach constraints applied: {athlete_context.coach_constraints}")
        logger.info("Step 1 complete", extra={"step": "assess", "duration_seconds": round(time.perf_counter() - _t0, 2)})

        # ── Step 2: PLAN ──────────────────────────────────────
        with trace.step("plan"):
            planned = plan_or_resume(conn, athlete_id, athlete_context, coach_constraints, resume,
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
            today=today_in_tz(athlete_context.athlete.get("timezone")),
        ))

        # ── Create program record (or reopen the draft) ───────
        llm_client = create_llm_client(settings)
        saved_sessions: dict[tuple[int, int], dict] = {}
        saved_max_test = None
        prior_spend = 0.0
        if resume is not None:
            assert resume_program_id is not None   # resume is only loaded for an id
            program_id = resume_program_id
            saved_sessions, saved_max_test, prior_spend = reopen_draft(conn, program_id)
        else:
            program_id = _create_program_record(
                conn, athlete_id, athlete_context, program_plan, settings, max_sessions,
                macrocycle=macrocycle,
                resume_record={"coach": coach, "max_sessions": max_sessions,
                               "plan": plan_snapshot(program_plan), "effective_maxes": effective_maxes})
        trace.program_id = program_id

        # ── Step 3: RETRIEVE ──────────────────────────────────
        logger.info("=== Step 3: RETRIEVE ===")
        _t0 = time.perf_counter()
        with trace.step("retrieve"):
            retrieval_context = retrieve(athlete_context, program_plan, conn, vector_loader, settings=settings)
        logger.info("Step 3 complete", extra={"step": "retrieve", "program_id": program_id, "duration_seconds": round(time.perf_counter() - _t0, 2)})

        # ── Step 4+5: GENERATE + VALIDATE (session by session) ─
        logger.info("=== Step 4+5: GENERATE + VALIDATE ===")
        _t_gen_start = time.perf_counter()
        cost_limit = resolve_cost_limit(athlete_context.athlete, settings)
        g = GenerationRun(
            settings=settings, program_id=program_id, athlete_context=athlete_context,
            program_plan=program_plan, retrieval_context=retrieval_context,
            effective_maxes=effective_maxes, exercise_lookup=exercise_lookup,
            llm_client=llm_client, vector_loader=vector_loader, deadline=deadline,
            cost_limit=cost_limit, spend=SpendGuard(cost_limit), saved_sessions=saved_sessions,
            anchor_scheme=(snapshot_anchor_scheme(resume["plan"]) if resume is not None
                           else ANCHOR_SCHEME_WAVES),
            trace=trace,
        )
        if resume is not None:
            g.spend.preload(prior_spend, len(saved_sessions))

        concurrency = max(1, GENERATION_WEEK_CONCURRENCY if week_concurrency is None else week_concurrency)
        with trace.step("generate"):
            outcomes = run_weeks(g, conn, schedule_weeks(program_plan, max_sessions), concurrency)

        return _finish_program(g, conn, outcomes, max_sessions=max_sessions,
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
        logger.exception(f"Generation failed: {e}")
        conn.rollback()
        return None
    finally:
        trace.save(conn)
        conn.close()
        if vector_loader:
            try:
                vector_loader.close()
            except Exception as e:
                logger.debug(f"vector_loader.close() failed (non-fatal): {e}")


def make_vector_loader(settings: Settings) -> KnowledgeLoader | None:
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


# ── Step 2: PLAN and the program record ────────────────────────

def plan_or_resume(conn, athlete_id: int, athlete_context: AthleteContext,
                   coach_constraints: CoachConstraints | None, resume: dict | None, *,
                   new_macrocycle: bool = False, macrocycle_id: int | None = None,
                   macrocycle_weeks: int | None = None, duration_weeks: int | None = None,
                   dry_run: bool = False) -> tuple[ProgramPlan, tuple[int, int] | None] | None:
    """Step 2: PLAN — rebuilt from the draft's snapshot on a resume, else
    planned (for a macrocycle block when asked; a coach's forced phase yields
    to the block). Returns (plan, (macrocycle id, block index) or None), or
    None when the macrocycle has no block left to plan (CLEAN-4)."""
    logger.info("=== Step 2: PLAN ===")
    _t0 = time.perf_counter()
    mc_id, mc_index, mc_block = None, 0, None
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
        program_plan = apply_plan_snapshot(
            plan(athlete_context, conn, block={"phase": snap["phase"], "weeks": snap["duration_weeks"]}),
            snap)
    else:
        program_plan = plan(athlete_context, conn, duration_weeks=duration_weeks, block=mc_block,
                            phase=forced_phase,
                            intensity_cap=coach_constraints.intensity_cap if coach_constraints else None)
        if (mc_block is not None and mc_id is not None and not dry_run
                and program_plan.duration_weeks != int(mc_block["weeks"])):
            # BUG-9: plan's cold-start cap shortens a first program even under a
            # block; store the length the program really has, or the timeline
            # (start weeks, total) disagrees with it. Commits with the program.
            logger.info(f"Macrocycle {mc_id} block {mc_index + 1}: {mc_block['weeks']} → "
                        f"{program_plan.duration_weeks} weeks (first-program cap)")
            store_block_weeks(conn, mc_id, mc_index, program_plan.duration_weeks, "first program, capped")
    logger.info("Step 2 complete", extra={"step": "plan", "duration_seconds": round(time.perf_counter() - _t0, 2)})
    return program_plan, ((mc_id, mc_index) if mc_id is not None else None)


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


def _create_program_record(conn, athlete_id: int, athlete_context: AthleteContext, program_plan: ProgramPlan,
                           settings: Settings, max_sessions: int | None,
                           macrocycle: tuple[int, int] | None, resume_record: dict) -> int:
    """INSERT the draft generated_programs row and commit; returns its id.
    `resume_record` (RESUME-1) is stored as generation_params.resume — what
    `run(resume_program_id=…)` needs to continue the draft exactly."""
    # recorded-only, not the estimation-merged dict: else a later real max
    # replacing an estimate reads as "strength progress" (audit5-L3)
    maxes_snapshot = athlete_context.recorded_maxes or athlete_context.maxes
    coach_record = athlete_context.coach_constraints
    today = today_in_tz(athlete_context.athlete.get("timezone"))
    program_id = program_store.insert_program(
        conn,
        athlete_id=athlete_id,
        name=(f"{program_plan.phase.replace('_', ' ').title()} Block"
              + (f" {macrocycle[1] + 1} of macrocycle" if macrocycle else "") + f" — {today}"),
        status="draft",
        phase=program_plan.phase,
        duration_weeks=program_plan.duration_weeks,
        sessions_per_week=program_plan.sessions_per_week,
        start_date=today,
        athlete=athlete_context.athlete,
        maxes_snapshot=maxes_snapshot,
        generation_params={
            "model": settings.generation_model,
            "temperature": settings.generation_temperature,
            "top_k": settings.vector_search_top_k,
            "thinking": settings.generation_thinking or None,
            "effort": settings.generation_effort or None,
            **({"coach": coach_record} if coach_record else {}),
            **({"max_sessions": max_sessions} if max_sessions is not None else {}),
            "resume": resume_record,
        },
        macrocycle_id=macrocycle[0] if macrocycle else None,
        macrocycle_block_index=macrocycle[1] if macrocycle else None,
    )
    conn.commit()
    logger.info(f"Created program record: id={program_id}", extra={"program_id": program_id})
    return program_id


# ── After the weeks ────────────────────────────────────────────

def _finish_program(g: GenerationRun, conn, outcomes: list[WeekOutcome], *, max_sessions: int | None,
                    saved_max_test: dict | None, t_gen_start: float) -> int:
    """After the weeks: a deadline / cost abort keeps the draft with its reason;
    otherwise the max-test session, the audit (AGENT-0a) and EXPLAIN, and the
    rationale with its warnings. Returns the program id (CLEAN-4)."""
    program_id, program_plan = g.program_id, g.program_plan
    days_per_week = len(program_plan.session_templates)
    total_planned = len(program_plan.weekly_targets) * days_per_week
    session_cap = max_sessions if max_sessions is not None and max_sessions < total_planned else None
    all_sessions_data: list[dict] = [s for o in outcomes for s in o.sessions]
    failed_sessions: list[str] = [f for o in outcomes for f in o.failed]
    flagged_sessions: list[str] = [f for o in outcomes for f in o.flagged]

    reason = _abort_reason(outcomes, len(all_sessions_data), total_planned, g.cost_limit, g.spend.spent)
    if reason is not None:
        _mark_program_draft(conn, program_id, reason)
        return program_id

    if session_cap is not None:
        next_week = program_plan.weekly_targets[session_cap // days_per_week].week_number
        next_day = program_plan.session_templates[session_cap % days_per_week].day_number
        logger.info(f"  Session cap reached ({session_cap}); stopping before W{next_week}D{next_day}")
    elif saved_max_test is not None:
        all_sessions_data.append(saved_max_test)        # resumed: built before the abort
    else:
        _add_max_test_session(conn, program_id, g.athlete_context, program_plan, g.exercise_lookup, all_sessions_data)

    logger.info("Step 4+5 complete", extra={
        "step": "generate_validate",
        "program_id": program_id,
        "duration_seconds": round(time.perf_counter() - t_gen_start, 2),
        "total_cost_usd": round(g.spend.spent, 4),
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
    with g.trace.step("audit"):
        audit = audit_and_store(g, conn, session_cap)
    if session_cap is None:
        # GEN-2: one repair round over the audit's slot / volume errors
        with g.trace.step("repair") as step:
            audit, repaired = _repair_from_audit(g, conn, audit, all_sessions_data)
            step["repaired"] = [f"W{w}D{d}" for w, d in sorted(repaired)]
        if repaired:
            _store_audit(conn, program_id, audit)
            fixed = {f"W{w}D{d}" for w, d in repaired}
            failed_sessions = [s for s in failed_sessions if s not in fixed]
            labels = {t.day_number: t.label for t in program_plan.session_templates}
            all_sessions_data = [s for s in all_sessions_data if (s["week"], s["day"]) not in repaired]
            all_sessions_data += [{"week": w, "day": d, "label": labels[d], "exercises": slot.exercises or []}
                                  for (w, d), slot in repaired.items()]
            all_sessions_data.sort(key=lambda s: (s["week"], s["day"]))
            # a repair can itself be saved with validation errors: it stays in the banner
            flagged = (set(flagged_sessions) - fixed) | {f"W{w}D{d}" for (w, d), slot in repaired.items() if slot.flagged}
            flagged_sessions = [slot for s in all_sessions_data if (slot := f"W{s['week']}D{s['day']}") in flagged]

    # ── Step 6: EXPLAIN ───────────────────────────────────
    logger.info("=== Step 6: EXPLAIN ===")
    _t0 = time.perf_counter()
    explained, total_cost = _explain_program(g, all_sessions_data, g.spend.spent, audit)
    skipped = explained.startswith(RATIONALE_SKIPPED)
    rationale = _prefix_rationale_warnings(
        "" if skipped else explained, session_cap, len(all_sessions_data), total_planned,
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
        f"Total cost: ${total_cost:.4f}",
        extra={"program_id": program_id, "total_cost_usd": round(total_cost, 4)},
    )
    return program_id


def _mark_program_draft(conn, program_id: int, reason: str) -> None:
    """Keep a stopped program in 'draft', with the reason as its rationale so the
    truncated draft explains itself (A-L1)."""
    execute(
        conn,
        "UPDATE generated_programs SET status = 'draft', rationale = %s, "
        "updated_at = NOW() WHERE id = %s",
        (reason, program_id),
    )
    conn.commit()


def _abort_reason(outcomes: list[WeekOutcome], n_sessions: int, total_planned: int,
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
            f"{GENERATION_ABORTED_TIME_LIMIT}\n"
            f"Stopped before W{week_number}D{day_number}: the job's time "
            f"limit was reached. {n_sessions} of {total_planned} "
            f"sessions were generated. Re-run generation to continue."
        )
    # Store a self-explanatory rationale so a cost-truncated draft
    # is never mistaken for a finished program (A-L1).
    return (
        f"{GENERATION_ABORTED_COST_LIMIT}\n"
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
    max_test_pref = training_preferences(athlete_context.athlete)["max_test"]
    wants_max_test = {"always": True, "never": False}.get(
        max_test_pref, bool(PHASE_PROFILES.get(program_plan.phase, {}).get("includes_max_test")))
    if not wants_max_test or peak_week is None:
        return
    cap = (athlete_context.coach_constraints or {}).get("intensity_cap")
    if cap is not None and cap < 100:
        # a max single is 100% — the coach capped the block below that
        logger.info(f"  Max test skipped — coach intensity cap {cap}%")
        return
    max_test_day = compute_max_test_day(program_plan.session_templates, program_plan.sessions_per_week)
    logger.info(f"  Building max test session W{peak_week}D{max_test_day}")
    max_test_exercises = build_max_test_session(athlete_context, exercise_lookup)
    max_test_template = SessionTemplate(
        day_number=max_test_day,
        label=MAX_TEST_LABEL,
        primary_movement="snatch",
        secondary_movements=["clean"],
        session_volume_share=0.0,
        notes="Work up to a max single on snatch and clean & jerk. Log new maxes.",
    )
    max_test_session_id = save_session(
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


# ── The audit and its repair round ─────────────────────────────

def _audit_report(g: GenerationRun, conn, max_sessions: int | None = None) -> dict:
    """`program_audit` over the program as stored on `conn` (uncommitted rows
    included) — computed, not stored. The sessions and each one's final attempt
    are read back, because they are what is audited; the text of the cited
    chunks comes from the run that showed them (PERF-8)."""
    plans = session_plans_from_plan(g.program_plan, g.athlete_context.level)
    if max_sessions is not None:
        plans = plans[:max_sessions]
    sessions = load_program_sessions(conn, g.program_id, fetch=fetch_all)
    retrieval_sets, chunk_texts = load_citation_context(conn, g.program_id, fetch=fetch_all,
                                                        known_texts=g.chunk_texts)
    g.chunk_texts.update(chunk_texts)           # a resumed draft's chunks: read once
    return audit_program(
        sessions, plans,
        coach=g.athlete_context.coach_constraints or None,
        avoid=(g.athlete_context.athlete.get("exercise_preferences") or {}).get("avoid") or [],
        faults=list(g.athlete_context.technical_faults or []),
        retrieval_sets=retrieval_sets, chunk_texts=chunk_texts,
    )


def _store_audit(conn, program_id: int, report: dict | None) -> bool:
    """Write the report to generation_params.audit. A failure is logged and
    returns False — the audit is advisory (AGENT-0a)."""
    if report is None:
        return False
    try:
        # RAGX-6: the uncited-session count sits beside the report, so a
        # program generated without knowledge context is visible at a glance
        execute(conn, "UPDATE generated_programs SET generation_params = "
                      "COALESCE(generation_params, '{}'::jsonb) || jsonb_build_object('audit', %s::jsonb, "
                      "'sessions_without_context', %s::int) "
                      "WHERE id = %s", (json.dumps(report, default=str), report.get("sessions_without_context"),
                                        program_id))
        conn.commit()
        return True
    except Exception as e:                      # noqa: BLE001 — the audit is advisory
        _audit_failed(conn, e)
        return False


def _audit_failed(conn, error: Exception) -> None:
    logger.warning(f"Program audit failed (non-fatal): {error}")
    try:
        conn.rollback()
    except Exception:                           # noqa: BLE001
        pass


def audit_and_store(g: GenerationRun, conn, max_sessions: int | None = None) -> dict | None:
    """Run `program_audit` over the stored program (sessions as saved, the max
    test and resumed sessions included) and store the report in
    generation_params.audit. Any failure is logged and returns None — the
    audit never fails a program or triggers a paid call (AGENT-0a)."""
    try:
        report = _audit_report(g, conn, max_sessions)
    except Exception as e:                      # noqa: BLE001 — the audit is advisory
        _audit_failed(conn, e)
        return None
    if not _store_audit(conn, g.program_id, report):
        return None
    logger.info(f"Program audit: {report['counts']}", extra={"program_id": g.program_id})
    if report.get("sessions_without_context"):
        logger.warning(f"Program {g.program_id}: {report['sessions_without_context']} session(s) generated "
                       f"with no knowledge context", extra={"program_id": g.program_id})
    return report


def _repair_from_audit(g: GenerationRun, conn, report: dict | None, sessions: list[dict],
                       ) -> tuple[dict | None, dict[tuple[int, int], SlotResult]]:
    """GEN-2: one repair round over the audit's empty-slot and weekly-volume
    errors (`audit_repair.repair_targets`, which reads the run's `sessions`).
    `week_scheduler.regenerate_slots` takes the targets one at a time in (week,
    day) order, each with the finding in its dynamic tail; a candidate is kept
    only when the re-audit has fewer errors and no new one
    (`audit_repair.accept`), and the round stops paying once no error is left.

    Returns (the audit of what is now stored, {(week, day): its SlotResult} of
    the slots repaired).Never fails the program: an error (a flex outage too) ends
    the round and keeps what was already accepted.
    """
    repaired: dict[tuple[int, int], SlotResult] = {}
    if not AUDIT_REPAIR_ENABLED or not report or not error_keys(report):
        return report, repaired
    if g.deadline is not None and g.deadline - time.monotonic() < AUDIT_REPAIR_MIN_SECONDS_LEFT:
        logger.info("Audit repair skipped: too close to the job deadline")
        return report, repaired
    program_id = g.program_id
    current, candidate = report, report
    rejected: list[str] = []

    def _better(_swap: SlotResult) -> bool:
        nonlocal candidate
        candidate = _audit_report(g, conn)
        return accept(current, candidate)

    try:
        plans = session_plans_from_plan(g.program_plan, g.athlete_context.level)
        logged = {(r["week_number"], r["day_number"]) for r in fetch_all(conn, """
            SELECT ps.week_number, ps.day_number FROM program_sessions ps
            JOIN training_logs tl ON tl.session_id = ps.id WHERE ps.program_id = %s""", (program_id,))}
        targets = [SlotRequest(*t) for t in repair_targets(report, sessions, plans) if (t[0], t[1]) not in logged]
        if not targets:
            return report, repaired
        logger.info(f"Audit repair: regenerating {', '.join(f'W{t.week}D{t.day}' for t in sorted(targets))}")
        spent_before = g.spend.spent
        saved, _max_test, _empty = load_saved_sessions(conn, program_id)
        for slot in regenerate_slots(g, conn, targets, saved,
                                     last_attempt=last_attempt_id(conn, program_id, fetch=fetch_all), stage="repair",
                                     on_swap=_better):
            if slot.status == "kept":
                repaired[(slot.week, slot.day)] = slot
                current = candidate
            else:
                rejected.append(f"W{slot.week}D{slot.day}")
            if not error_keys(current):
                break                       # this repair cleared the rest: accept() could keep nothing more
        cost = g.spend.spent - spent_before
        execute(conn, "UPDATE generated_programs SET generation_params = COALESCE(generation_params, '{}'::jsonb) "
                      "|| jsonb_build_object('repair', %s::jsonb) WHERE id = %s",
                (json.dumps({"targets": [f"W{t.week}D{t.day}" for t in sorted(targets)],
                             "repaired": sorted(f"W{w}D{d}" for w, d in repaired), "rejected": rejected,
                             "cost_usd": round(cost, 4)}), program_id))
        conn.commit()
        logger.info(f"Audit repair: {len(repaired)} of {len(targets)} kept, ${cost:.4f}",
                    extra={"program_id": program_id})
    except (Exception, LLMRunStop) as e:   # noqa: BLE001 — a repair never fails the program
        # regenerate_slots has already put the interrupted slot back (BUG-32)
        logger.warning(f"Audit repair stopped ({len(repaired)} repaired, the rest kept as it was): {e}")
        try:
            conn.rollback()
        except Exception as cleanup_error:      # noqa: BLE001
            logger.warning(f"Audit repair cleanup failed: {cleanup_error}")
    return current, repaired


# ── Step 6: EXPLAIN ────────────────────────────────────────────

def _explain_program(g: GenerationRun, all_sessions_data: list[dict], cumulative_cost: float,
                     audit: dict | None = None) -> tuple[str, float]:
    """Step 6: (rationale, cumulative cost including the explain call)."""
    if g.cost_limit <= 0 or cumulative_cost > g.cost_limit:
        # Generation landed at/over the limit — don't spend more on the
        # rationale call, and don't hide that from the reader (AGT-L7).
        logger.warning("Skipping EXPLAIN — cost limit already reached")
        return (
            f"{RATIONALE_SKIPPED_COST_LIMIT}\n"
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
        return (
            f"{RATIONALE_SKIPPED_TIME_LIMIT}\n"
            "The sessions were generated, but the job's time limit was reached before "
            "the rationale step. Use \"Resume generation\" to write the rationale."
        ), cumulative_cost
    with g.trace.step("explain") as step:
        rationale, _in_tokens, _out_tokens, explain_cost = explain(
            athlete_context=g.athlete_context,
            plan=g.program_plan,
            program_sessions=all_sessions_data,
            llm_client=g.llm_client,
            settings=g.settings,
            audit=audit,
            deadline=g.deadline,
            trace=step,
        )
    # The explain call is paid too — count it (AGT-L7); billed when OpenRouter says
    return rationale, cumulative_cost + explain_cost


def _prefix_rationale_warnings(rationale: str, session_cap: int | None, n_sessions: int,
                               total_planned: int, failed_sessions: list[str],
                               flagged_sessions: list[str] | None = None) -> str:
    """Prepend the partial-program (session cap), flagged-session and
    failed-session warnings."""
    if session_cap is not None:
        rationale = (
            f"{PARTIAL_PROGRAM} — Session Cap\n"
            f"Generation was capped at {session_cap} session(s) for a model baseline run; "
            f"{n_sessions} of {total_planned} planned sessions exist. "
            f"Do not activate this program.\n\n" + rationale
        )
    if flagged_sessions:
        rationale = (
            f"{REVIEW_BEFORE_ACTIVATING}\n"
            f"{len(flagged_sessions)} session(s) ran out of retries and were saved with unresolved "
            f"validation errors (see the generation log): {', '.join(flagged_sessions)}. Check them "
            f"before activating this program.\n\n" + rationale
        )
    if failed_sessions:
        rationale = (
            f"{GENERATION_WARNING}\n"
            f"{len(failed_sessions)} session(s) could not be generated and were stored "
            f"empty: {', '.join(failed_sessions)}. Re-run generation before activating "
            f"this program.\n\n" + rationale
        )
    return rationale


# ── CLI ────────────────────────────────────────────────────────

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


if __name__ == "__main__":
    # Not at import (REFAC-47): the web worker and the eval CLIs import this
    # module and set up their own logging.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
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
