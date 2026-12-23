# oly-agent/program_resume.py
"""
Resuming a stopped generation (RESUME-1), split out of orchestrator.py
(REFAC-1): the plan snapshot stored in `generation_params.resume`, reading it
back, and reopening the draft (keep the saved sessions, delete the empty ones,
total the spend so far).
"""

import dataclasses
import json
import logging
from dataclasses import asdict

from max_test import MAX_TEST_LABEL
from models import ProgramPlan, SessionTemplate, WeekTarget
from program_audit import attach_complex_definitions, load_final_attempts

from shared.db import execute, fetch_all, plain_row

logger = logging.getLogger(__name__)

# Week anchoring (AUD-4 / DOG-2e), recorded in the resume snapshot so a resume
# keeps the scheme the draft's saved weeks were generated under
ANCHOR_SCHEME_WAVES = "waves"            # a mid-block deload starts a new wave (DOG-2e)
ANCHOR_SCHEME_FIRST_WEEK = "first_week"  # every week on the first (pre-DOG-2e drafts)
_PLAN_SNAPSHOT_FIELDS = ("phase", "duration_weeks", "sessions_per_week", "deload_week",
                         "intensity_ceiling_override", "max_complexity")


class ResumeError(ValueError):
    """The program can't be resumed (not this athlete's, not a draft, or made
    before generation_params.resume existed)."""


def plan_snapshot(program_plan: ProgramPlan) -> dict:
    """The plan's shape — everything generation reads except the principle and
    chunk lists, which a resume reloads — plus the week-anchoring scheme the
    draft was generated under."""
    return {
        **{f: getattr(program_plan, f) for f in _PLAN_SNAPSHOT_FIELDS},
        "weekly_targets": [asdict(w) for w in program_plan.weekly_targets],
        "session_templates": [asdict(t) for t in program_plan.session_templates],
        "anchor_scheme": ANCHOR_SCHEME_WAVES,
    }


def snapshot_anchor_scheme(snap: dict) -> str:
    """The anchoring a resumed draft was generated under. A snapshot without the
    key predates DOG-2e, when every week was anchored on the first — resuming
    it under waves would anchor the weeks after a mid-block deload on a
    different week than the ones already saved."""
    return snap.get("anchor_scheme") or ANCHOR_SCHEME_FIRST_WEEK


def apply_plan_snapshot(program_plan: ProgramPlan, snap: dict) -> ProgramPlan:
    return dataclasses.replace(
        program_plan,
        **{f: snap[f] for f in _PLAN_SNAPSHOT_FIELDS if f in snap},
        weekly_targets=[WeekTarget(**w) for w in snap["weekly_targets"]],
        session_templates=[SessionTemplate(**t) for t in snap["session_templates"]],
    )


def load_resume(conn, program_id: int, athlete_id: int) -> dict:
    rows = fetch_all(conn, "SELECT athlete_id, status, generation_params FROM generated_programs WHERE id = %s",
                     (program_id,))
    if not rows or rows[0]["athlete_id"] != athlete_id:
        raise ResumeError(f"Program {program_id} not found for athlete {athlete_id}")
    if rows[0]["status"] != "draft":
        raise ResumeError(f"Program {program_id} is {rows[0]['status']}, not a draft — only a draft can be resumed")
    params = rows[0]["generation_params"] or {}
    if isinstance(params, str):
        params = json.loads(params)
    resume = params.get("resume")
    if not resume:
        raise ResumeError(f"Program {program_id} was generated before resume support — generate a new program")
    return resume


def load_saved_sessions(conn, program_id: int) -> tuple[dict, dict | None, list[int]]:
    """(saved sessions by (week, day), the max-test session or None, ids of the
    sessions stored empty). Read-only; shared by the resume, FEAT-1's
    single-session regenerate and the audit repair. A saved complex carries its
    definition as `complex`, as a freshly generated one does, so the replay
    counts its components (BUG-27)."""
    sessions = fetch_all(conn, "SELECT id, week_number, day_number, session_label, focus_area FROM program_sessions "
                               "WHERE program_id = %s ORDER BY week_number, day_number, id", (program_id,))
    exercises = fetch_all(conn, """
        SELECT se.* FROM session_exercises se JOIN program_sessions ps ON ps.id = se.session_id
        WHERE ps.program_id = %s ORDER BY se.session_id, se.exercise_order""", (program_id,))
    by_session: dict[int, list[dict]] = {}
    for ex in exercises:
        by_session.setdefault(ex["session_id"], []).append(
            plain_row({k: v for k, v in ex.items() if k not in ("id", "session_id", "created_at")}))
    attach_complex_definitions(conn, [ex for exs in by_session.values() for ex in exs], fetch=fetch_all)
    saved: dict[tuple[int, int], dict] = {}
    max_test, empty = None, []
    for s in sessions:
        row = {"week": s["week_number"], "day": s["day_number"], "label": s["session_label"],
               "focus_area": s.get("focus_area"), "session_id": s["id"], "exercises": by_session.get(s["id"], [])}
        if s["session_label"] == MAX_TEST_LABEL:
            max_test = row
        elif not row["exercises"]:
            empty.append(s["id"])
        else:
            saved[(s["week_number"], s["day_number"])] = row
    return saved, max_test, empty


def reopen_draft(conn, program_id: int) -> tuple[dict, dict | None, float]:
    """(saved sessions by (week, day), the max-test session or None, spend so
    far). Sessions stored empty (generation failed) are deleted so they are
    generated again; a training log on one is detached first (DOG-2j). A saved
    session whose final attempt was flagged carries `flagged` (BUG-80)."""
    saved, max_test, empty = load_saved_sessions(conn, program_id)
    for attempt in load_final_attempts(conn, program_id, fetch=fetch_all):
        slot = (attempt["week_number"], attempt["day_number"])
        if attempt["outcome"] == "flagged" and slot in saved:
            saved[slot]["flagged"] = True       # the replay lists it for review again (BUG-80)
    if empty:
        # Every empty session is regenerated, so every one must go: a kept row
        # would collide with the regenerated one on UNIQUE(program_id, week,
        # day). A training log on one is kept and detached, as delete_program
        # does (training_logs.session_id has no ON DELETE CASCADE); an empty
        # session has no session_exercises, so no log exercise points into it.
        execute(conn, "UPDATE training_logs SET session_id = NULL WHERE session_id = ANY(%s)", (empty,))
        execute(conn, "DELETE FROM program_sessions WHERE id = ANY(%s)", (empty,))
    spent = fetch_all(conn, "SELECT COALESCE(SUM(estimated_cost_usd), 0) AS spent FROM generation_log "
                            "WHERE program_id = %s", (program_id,))[0]["spent"]
    execute(conn, "UPDATE generated_programs SET generation_params = generation_params || "
                  "jsonb_build_object('resumed_at', COALESCE(generation_params->'resumed_at', '[]'::jsonb) "
                  "|| to_jsonb(NOW()::text)), updated_at = NOW() WHERE id = %s", (program_id,))
    conn.commit()
    logger.info(f"Resuming program {program_id}: {len(saved)} session(s) kept, {len(empty)} failed one(s) "
                f"to regenerate, ${float(spent):.4f} spent so far")
    return saved, max_test, float(spent)
