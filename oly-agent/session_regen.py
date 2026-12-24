# oly-agent/session_regen.py
"""Regenerate one session of a stored program (FEAT-1).

The resume machinery (RESUME-1) does the work: the plan comes back from the
program's snapshot, every other saved session is replayed into its week's
running state with no LLM call (so the Prilepin total, the already-prescribed
list and the wave anchors are what they were), and only the requested slot is
generated — with the version it replaces and the coach's request in the
prompt's dynamic tail (`session_prompt._session_note_section`). The new
session replaces the old one in a single transaction, so a failed or empty
attempt leaves the program as it was. The audit re-runs (free); EXPLAIN does
not, so one session costs one session.

Allowed on a draft or the active program, never on a logged session or the
max-test day. Loads use today's maxes (goal projection in realization), like
FEAT-4's re-dose.

    uv run python session_regen.py --athlete-id 1 --program-id 50 --week 3 --day 2 --note "no jerks"
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import UTC, datetime

import program_store
from assess import assess
from coach import CoachConstraints, apply_constraints
from max_test import MAX_TEST_LABEL
from orchestrator import audit_and_store, make_vector_loader, plan_or_resume
from program_audit import last_attempt_id
from program_resume import load_saved_sessions, snapshot_anchor_scheme
from retrieve import retrieve
from run_trace import RunTrace
from week_scheduler import (
    GenerationRun,
    SlotRequest,
    SlotResult,
    SpendGuard,
    regenerate_slots,
    resolve_cost_limit,
    summarize_block_template,
)
from weight_resolver import apply_projected_maxes

from shared.config import Settings
from shared.db import execute, fetch_all, get_connection
from shared.llm import LLMRunStop, create_llm_client
from shared.timeutil import today_in_tz

logger = logging.getLogger(__name__)

SESSION_NOTE_MAX_CHARS = 500


class RegenerateError(Exception):
    """The slot can't be regenerated (not found, logged, max test, …)."""


def _note_text(old_exercises: list[dict], note: str | None) -> str:
    lines = []
    old = summarize_block_template(old_exercises) if old_exercises else None
    if old:
        lines.append(f"The version of this session being replaced: {old}")
    if note:
        lines.append(f"The coach asks for this change: {note.strip()[:SESSION_NOTE_MAX_CHARS]}")
        lines.append("Keep what the request doesn't touch; the plan, volume and intensity rules above still apply.")
    else:
        lines.append("Write a different version of this session; the plan, volume and intensity rules above still apply.")
    return "\n".join(lines)


def _check_slot(conn, program_id: int, athlete_id: int, week: int, day: int) -> tuple[dict, dict]:
    rows = fetch_all(conn, "SELECT athlete_id, status, generation_params FROM generated_programs WHERE id = %s",
                     (program_id,))
    if not rows or rows[0]["athlete_id"] != athlete_id:
        raise RegenerateError(f"Program {program_id} not found for athlete {athlete_id}")
    prog = rows[0]
    if prog["status"] not in ("draft", "active"):
        raise RegenerateError(f"Program {program_id} is {prog['status']} — only a draft or the active program")
    params = prog["generation_params"] or {}
    if isinstance(params, str):
        params = json.loads(params)
    resume = params.get("resume")
    if not resume:
        raise RegenerateError(f"Program {program_id} was generated before RESUME-1 — it has no plan to rebuild")
    sessions = fetch_all(conn, """
        SELECT ps.id, ps.session_label,
               EXISTS (SELECT 1 FROM training_logs tl WHERE tl.session_id = ps.id) AS logged
        FROM program_sessions ps WHERE ps.program_id = %s AND ps.week_number = %s AND ps.day_number = %s
        """, (program_id, week, day))
    if not sessions:
        raise RegenerateError(f"Program {program_id} has no week {week} day {day}")
    if sessions[0]["session_label"] == MAX_TEST_LABEL:
        raise RegenerateError("The max-test day is built in code, not generated")
    if sessions[0]["logged"]:
        raise RegenerateError(f"Week {week} day {day} is already logged")
    return resume, sessions[0]


def regenerate_session(athlete_id: int, settings: Settings, program_id: int, week: int, day: int,
                       note: str | None = None, deadline: float | None = None) -> dict:
    """Regenerate (program, week, day). Returns ``{"ok", "status", "error",
    "cost_usd", "session_id"}``; never raises for a refused slot or a failed
    attempt (``ok`` False with the reason)."""
    conn = get_connection(settings.database_url)
    vector_loader = None
    trace = RunTrace("regenerate")
    attempts_before: int | None = None      # set while the old session is still the stored one

    def _failed(error: str, session_id: int | None = None) -> dict:
        """The old session stays (`regenerate_slots` put it back and superseded
        this run's attempts). The cost is the sum of their log rows (BUG-76): a
        run stopped mid-session never reaches the spend guard."""
        cost = 0.0
        try:
            conn.rollback()
            if attempts_before is not None:
                rows = fetch_all(conn, "SELECT COALESCE(SUM(estimated_cost_usd), 0) AS spent FROM generation_log "
                                       "WHERE program_id = %s AND week_number = %s AND day_number = %s AND id > %s",
                                 (program_id, week, day, attempts_before))
                cost = float(rows[0]["spent"]) if rows else 0.0
        except Exception as cost_error:     # noqa: BLE001 — the original failure is what matters
            logger.warning(f"Could not read the cost of the failed attempts of W{week}D{day}: {cost_error}")
        return {"ok": False, "status": "failed", "error": error, "cost_usd": round(cost, 4),
                "session_id": session_id}

    try:
        resume, old_row = _check_slot(conn, program_id, athlete_id, week, day)
        trace.program_id = program_id
        vector_loader = make_vector_loader(settings)
        exercise_lookup = program_store.exercise_lookup(conn)

        with trace.step("assess"):
            ctx = assess(athlete_id, conn)
        constraints = CoachConstraints.from_json(resume["coach"]) if resume.get("coach") else None
        ctx = apply_constraints(ctx, constraints)
        with trace.step("plan"):
            planned = plan_or_resume(conn, athlete_id, ctx, constraints, resume)
        assert planned is not None          # a resume never hits the macrocycle path
        program_plan, _ = planned
        effective_maxes = apply_projected_maxes(ctx.maxes, ctx.active_goal, program_plan.phase,
                                                today=today_in_tz(ctx.athlete.get("timezone")))

        attempts_before = last_attempt_id(conn, program_id, fetch=fetch_all)
        saved, _max_test, _empty = load_saved_sessions(conn, program_id)
        old = saved.get((week, day))
        slot = SlotRequest(week, day, _note_text(old["exercises"] if old else [], note))

        with trace.step("retrieve"):
            retrieval_context = retrieve(ctx, program_plan, conn, vector_loader, settings=settings)
        cost_limit = resolve_cost_limit(ctx.athlete, settings)
        g = GenerationRun(
            settings=settings, program_id=program_id, athlete_context=ctx, program_plan=program_plan,
            retrieval_context=retrieval_context,
            effective_maxes=effective_maxes, exercise_lookup=exercise_lookup,
            llm_client=create_llm_client(settings), vector_loader=vector_loader, deadline=deadline,
            cost_limit=cost_limit, spend=SpendGuard(cost_limit),
            anchor_scheme=snapshot_anchor_scheme(resume["plan"]), trace=trace,
        )

        def _record(swap: SlotResult) -> bool:
            """Note the regeneration on the program, in the swap's transaction."""
            execute(conn, """
                UPDATE generated_programs SET generation_params = COALESCE(generation_params, '{}'::jsonb)
                    || jsonb_build_object('session_regenerations',
                           COALESCE(generation_params->'session_regenerations', '[]'::jsonb) || %s::jsonb),
                    updated_at = NOW()
                WHERE id = %s""",
                (json.dumps([{"week": week, "day": day, "note": (note or "")[:SESSION_NOTE_MAX_CHARS],
                              "status": "flagged" if swap.flagged else "success",
                              "cost_usd": round(g.spend.spent, 4),
                              "at": datetime.now(UTC).isoformat(timespec="seconds")}]), program_id))
            return True

        with trace.step("regenerate"):
            (result,) = regenerate_slots(g, conn, [slot], saved, last_attempt=attempts_before, stage="regenerate",
                                         on_swap=_record)
        if result.status == "logged":
            return _failed(f"Week {week} day {day} was logged while it was being regenerated; "
                           "the logged session is kept")
        if result.status != "kept":
            reason = "the session could not be started" if result.status == "not_started" else "the generation failed"
            return _failed(f"No new version: {reason}; the old one is kept", session_id=old_row["id"])

        attempts_before = None              # swapped: the new attempts are the final ones
        with trace.step("audit"):
            audit_and_store(g, conn)
        status, cost = "flagged" if result.flagged else "success", round(g.spend.spent, 4)
        logger.info(f"Program {program_id} W{week}D{day} regenerated ({status}, ${cost:.4f})")
        return {"ok": True, "status": status, "error": None, "cost_usd": cost, "session_id": result.session_id}
    except RegenerateError as e:
        conn.rollback()
        return {"ok": False, "status": "refused", "error": str(e), "cost_usd": 0.0, "session_id": None}
    except LLMRunStop as e:
        return _failed(f"Model unavailable: {e}")
    except Exception as e:                  # noqa: BLE001 — reported to the caller, old session kept
        logger.exception(f"Regenerate W{week}D{day} of program {program_id} failed")
        return _failed(f"The regeneration failed and the old session is kept ({type(e).__name__})")
    finally:
        trace.save(conn)
        conn.close()
        if vector_loader:
            try:
                vector_loader.close()
            except Exception:               # noqa: BLE001
                pass


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Regenerate one session of a program (FEAT-1; one paid call)")
    ap.add_argument("--athlete-id", type=int, required=True)
    ap.add_argument("--program-id", type=int, required=True)
    ap.add_argument("--week", type=int, required=True)
    ap.add_argument("--day", type=int, required=True)
    ap.add_argument("--note", default=None, help="what to change (optional)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    result = regenerate_session(args.athlete_id, Settings(), args.program_id, args.week, args.day,
                                note=args.note, deadline=time.monotonic() + 570)
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
