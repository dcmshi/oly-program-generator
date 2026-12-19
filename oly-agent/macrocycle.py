# oly-agent/macrocycle.py
"""
Macrocycles (PLAN-3e): the whole block sequence to a meet date (or a chosen
length) planned up front, then generated one block at a time.

The plan is laid out *backward* from the end: realization (the peak or a
max-test block), intensification, then accumulation blocks of the level's
default length; a plan of MACROCYCLE_GENERAL_PREP_MIN_WEEKS or more opens with
general prep. Leftover weeks too short for a block are folded into a
neighbour (up to the level's maximum), otherwise that block is shortened.

When a block completes, `reflow` re-fits what remains:
  * competition date → the tail is re-planned from the weeks actually left, so
    a late or early finish never pushes the peak off the meet. The tail never
    goes back to a phase before the one just completed (no second general-prep
    opener, BUG-25), and always ends in exactly one realization block: after
    intensification it is the realization block alone (BUG-26);
  * a held phase (the outcome verdict repeats it) becomes the next block —
    without a meet it is inserted and the plan grows; with a meet it replaces
    the next preparatory block, and is skipped when only intensification /
    realization remain (the date wins).

Block status is not stored: a block with a generated_programs row
(`macrocycle_block_index`) takes that program's status, the rest are planned.
"""

import json
import logging
from datetime import date
from typing import Any

from phase_profiles import PHASE_PROFILES

from shared.constants import (
    BLOCK_WEEKS_DEFAULT_BY_LEVEL,
    BLOCK_WEEKS_MAX_BY_LEVEL,
    BLOCK_WEEKS_MIN,
    MACROCYCLE_GENERAL_PREP_MIN_WEEKS,
    MACROCYCLE_WEEKS_DEFAULT,
    MACROCYCLE_WEEKS_MAX,
    MACROCYCLE_WEEKS_MIN,
)
from shared.db import execute, execute_returning, fetch_all, fetch_one

logger = logging.getLogger(__name__)

# The date fixes these: a hold never displaces them.
_PROTECTED_PHASES = frozenset({"intensification", "realization"})


def _level(level: str) -> str:
    return level if level in BLOCK_WEEKS_MAX_BY_LEVEL else "intermediate"


def block_weeks(level: str, phase: str) -> int:
    """The level's default length for a phase (same rule as plan.resolve_block_length)."""
    default = PHASE_PROFILES[phase]["default_weeks"]
    return min(BLOCK_WEEKS_DEFAULT_BY_LEVEL.get(_level(level), {}).get(phase, default),
               BLOCK_WEEKS_MAX_BY_LEVEL[_level(level)])


def macrocycle_weeks(weeks_to_competition: int | None, requested: int | None) -> int:
    """Total weeks: the meet decides when there is one, else the request (clamped).
    Raises ValueError when the meet is too close for more than one block."""
    if weeks_to_competition is not None:
        if weeks_to_competition < MACROCYCLE_WEEKS_MIN:
            raise ValueError(f"The competition is {weeks_to_competition} weeks out — too close for a "
                             f"macrocycle (minimum {MACROCYCLE_WEEKS_MIN}); generate a single block instead.")
        return min(weeks_to_competition, MACROCYCLE_WEEKS_MAX)
    weeks = MACROCYCLE_WEEKS_DEFAULT if requested is None else int(requested)
    return max(MACROCYCLE_WEEKS_MIN, min(MACROCYCLE_WEEKS_MAX, weeks))


def plan_blocks(level: str, total_weeks: int, *, competition: bool) -> list[dict]:
    """Lay `total_weeks` out backward from the end. Returns [{phase, weeks, note}]."""
    top = BLOCK_WEEKS_MAX_BY_LEVEL[_level(level)]
    real: dict[str, Any] = {"phase": "realization", "weeks": min(block_weeks(level, "realization"), total_weeks),
            "note": "peak for the meet" if competition else "max-test block"}
    rest = total_weeks - real["weeks"]
    if rest < BLOCK_WEEKS_MIN:
        real["weeks"] = min(top, real["weeks"] + rest)
        return [real]
    inten: dict[str, Any] = {"phase": "intensification", "weeks": min(block_weeks(level, "intensification"), rest), "note": ""}
    prep_weeks = rest - inten["weeks"]
    if prep_weeks < BLOCK_WEEKS_MIN:
        # a week or so short of a block: lengthen the later blocks, never a 1-week block
        for b in (inten, real):
            extra = min(prep_weeks, top - b["weeks"])
            b["weeks"] += extra
            prep_weeks -= extra
        return [inten, real]

    # Split the preparatory weeks into near-equal blocks of about the level's
    # accumulation length (≤ the level maximum), longest first.
    default = block_weeks(level, "accumulation")
    n = max(1, round(prep_weeks / default))
    while -(-prep_weeks // n) > top:
        n += 1
    sizes = [prep_weeks // n + (1 if i < prep_weeks % n else 0) for i in range(n)]
    prep = [{"phase": "accumulation", "weeks": w, "note": ""} for w in sizes]
    if total_weeks >= MACROCYCLE_GENERAL_PREP_MIN_WEEKS and n >= 2:
        prep[0]["phase"] = "general_prep"
    return prep + [inten, real]


def _meet_tail(level: str, completed_phase: str, weeks_left: int) -> list[dict]:
    """The blocks from now to the meet after a `completed_phase` block (never
    realization). Always ends in the one realization block, and never holds a
    phase earlier than the one just completed:

      * after intensification only the peak is left — realization alone,
        max(1, min(weeks_left, the level's block maximum)) weeks. Re-planning
        gave a second intensification with 5 weeks left, and no block at all
        (so no peak) with 8-13 days left (BUG-26);
      * otherwise the weeks left are laid out afresh; a meet under
        BLOCK_WEEKS_MIN weeks away (or already past) still gets a realization
        block of at least one week, and the layout's general-prep opener
        becomes accumulation — the macrocycle already has its opener (BUG-25).
        A *held* general prep is put back by `reflow`."""
    if completed_phase == "intensification":
        top = BLOCK_WEEKS_MAX_BY_LEVEL[_level(level)]
        return [{"phase": "realization", "weeks": max(1, min(weeks_left, top)), "note": "peak for the meet"}]
    tail = plan_blocks(level, max(1, weeks_left), competition=True)
    return [{**b, "phase": "accumulation"} if b["phase"] == "general_prep" else b for b in tail]


def reflow(blocks: list[dict], completed_index: int, verdict: dict | None, level: str,
           weeks_to_competition: int | None) -> tuple[list[dict], str]:
    """The block list after block `completed_index` finished, plus a one-line
    explanation for the athlete (empty when the plan simply continues)."""
    done = blocks[:completed_index + 1]
    held_phase = done[-1]["phase"]
    verdict = verdict or {}
    hold = (held_phase != "realization"
            and verdict.get("next_phase") == held_phase
            and not verdict.get("advanced", False))
    reason = verdict.get("reason") or "thresholds not met"

    if weeks_to_competition is not None:
        if held_phase == "realization":
            return done, ""                  # the peak is done — never plan a second one
        tail = _meet_tail(level, held_phase, weeks_to_competition)
        if not hold:
            return done + tail, ""
        if tail and tail[0]["phase"] not in _PROTECTED_PHASES:
            tail[0] = {**tail[0], "phase": held_phase, "note": f"repeat — {reason}"}
            return done + tail, f"{held_phase.replace('_', ' ').title()} repeated: {reason}."
        return done + tail, (f"{held_phase.replace('_', ' ').title()} would repeat ({reason}), but the meet "
                             f"is {weeks_to_competition} weeks out — the plan keeps its peak.")

    tail = [dict(b) for b in blocks[completed_index + 1:]]
    if hold:
        repeat = {"phase": held_phase, "weeks": done[-1]["weeks"], "note": f"repeat — {reason}"}
        return done + [repeat] + tail, f"{held_phase.replace('_', ' ').title()} repeated: {reason}."
    return done + tail, ""


def block_rows(blocks: list[dict], programs: list[dict]) -> list[dict]:
    """Blocks joined with their programs for display: each gets `index`,
    `status` (planned or the program's status), `program_id` and `start_week`."""
    by_index = {p["macrocycle_block_index"]: p for p in programs if p.get("macrocycle_block_index") is not None}
    rows, week = [], 1
    for i, b in enumerate(blocks):
        prog = by_index.get(i)
        rows.append({**b, "index": i, "start_week": week,
                     "status": prog["status"] if prog else "planned",
                     "program_id": prog["id"] if prog else None})
        week += b["weeks"]
    return rows


# ── DB (psycopg2; the pipeline and complete_program's sync connection) ──

def create_macrocycle(conn, athlete_id: int, blocks: list[dict], competition_date: date | None) -> int:
    """Store a new plan; any macrocycle still active for the athlete is abandoned
    (one plan at a time). The caller commits."""
    execute(conn, "UPDATE macrocycles SET status = 'abandoned', updated_at = now() "
                  "WHERE athlete_id = %s AND status = 'active'", (athlete_id,))
    return execute_returning(
        conn,
        "INSERT INTO macrocycles (athlete_id, competition_date, blocks) VALUES (%s, %s, %s) RETURNING id",
        (athlete_id, competition_date, json.dumps(blocks)),
    )


def load_macrocycle(conn, macrocycle_id: int, athlete_id: int) -> dict | None:
    return fetch_one(conn, "SELECT * FROM macrocycles WHERE id = %s AND athlete_id = %s",
                     (macrocycle_id, athlete_id))


# A block whose program reached one of these is done with; any other status
# (draft, active) means the athlete is still on it (get_macrocycle_view's rule).
FINISHED_BLOCK_STATUSES = frozenset({"completed", "abandoned"})


def _block_program_statuses(conn, macrocycle_id: int) -> dict[int, set[str]]:
    rows = fetch_all(conn, "SELECT macrocycle_block_index AS idx, status FROM generated_programs "
                           "WHERE macrocycle_id = %s AND macrocycle_block_index IS NOT NULL", (macrocycle_id,))
    out: dict[int, set[str]] = {}
    for r in rows or []:
        out.setdefault(int(r["idx"]), set()).add(str(r["status"]))
    return out


def next_block_index(conn, macrocycle_id: int) -> int:
    """The first block index with no program — the block the generate page
    offers. MAX(index) + 1 skipped a block whose draft had been deleted
    (BUG-9)."""
    taken = _block_program_statuses(conn, macrocycle_id)
    idx = 0
    while idx in taken:
        idx += 1
    return idx


def unfinished_blocks_before(conn, macrocycle_id: int, index: int) -> list[int]:
    """Earlier block indexes whose program is neither completed nor abandoned
    (a draft that failed, the active block). Generating block `index` while one
    exists runs two blocks at once — the page hides the button (`can_generate`),
    and the pipeline refuses too (BUG-9)."""
    taken = _block_program_statuses(conn, macrocycle_id)
    return sorted(i for i, statuses in taken.items() if i < index and not statuses & FINISHED_BLOCK_STATUSES)


def set_block_weeks(blocks: list[dict], index: int, weeks: int, reason: str) -> list[dict]:
    """`blocks` with block `index` set to the length its program really has
    (plan's cold-start cap shortens a first block; BUG-9), noted with why."""
    out = [dict(b) for b in blocks]
    b = out[index]
    note = f"{reason}: {b['weeks']} → {weeks} weeks"
    out[index] = {**b, "weeks": weeks, "note": f"{b['note']}; {note}" if b.get("note") else note}
    return out


def store_block_weeks(conn, macrocycle_id: int, index: int, weeks: int, reason: str) -> None:
    """Persist set_block_weeks for a stored macrocycle. The caller commits."""
    row = fetch_one(conn, "SELECT blocks FROM macrocycles WHERE id = %s FOR UPDATE", (macrocycle_id,))
    if not row or index >= len(row["blocks"] or []):
        return
    execute(conn, "UPDATE macrocycles SET blocks = %s, updated_at = now() WHERE id = %s",
            (json.dumps(set_block_weeks(row["blocks"], index, weeks, reason)), macrocycle_id))


def reflow_after_completion(conn, program_id: int, outcome, today: date | None = None) -> dict | None:
    """Re-fit the program's macrocycle after it completed. Returns
    {"macrocycle_id", "next_index", "message", "finished"} or None when the
    program is not part of an active macrocycle, isn't completed, or its
    block was already re-flowed. The caller commits.

    BUG-9: without a meet, a held phase inserts a repeat block, so every call
    grew the plan — two concurrent completes inserted two. The macrocycle row
    is locked (FOR UPDATE) for the transaction and the completed block is
    marked `reflowed`; a second call waits for the first to commit, sees the
    mark and changes nothing."""
    prog = fetch_one(conn, "SELECT athlete_id, macrocycle_id, macrocycle_block_index, status, "
                           "athlete_snapshot->>'level' AS level FROM generated_programs WHERE id = %s",
                     (program_id,))
    if not prog or prog["macrocycle_id"] is None or prog["macrocycle_block_index"] is None:
        return None
    if prog.get("status") != "completed":
        logger.warning(f"Macrocycle re-flow skipped: program {program_id} is {prog.get('status')}, not completed")
        return None
    mc = fetch_one(conn, "SELECT * FROM macrocycles WHERE id = %s AND athlete_id = %s FOR UPDATE",
                   (prog["macrocycle_id"], prog["athlete_id"]))
    if not mc or mc["status"] != "active":
        return None
    if prog["macrocycle_block_index"] < len(mc["blocks"]) and mc["blocks"][prog["macrocycle_block_index"]].get("reflowed"):
        logger.info(f"Macrocycle {mc['id']} block {prog['macrocycle_block_index']} already re-flowed — unchanged")
        return None
    today = today or date.today()
    weeks_left = (mc["competition_date"] - today).days // 7 if mc["competition_date"] else None
    verdict = getattr(outcome, "phase_verdict", None)
    if verdict is not None and not isinstance(verdict, dict):
        verdict = verdict.model_dump()
    idx = prog["macrocycle_block_index"]
    blocks, message = reflow(mc["blocks"], idx, verdict, prog["level"] or "intermediate", weeks_left)
    blocks[idx] = {**blocks[idx], "reflowed": True}
    finished = idx + 1 >= len(blocks)
    execute(conn, "UPDATE macrocycles SET blocks = %s, status = %s, updated_at = now() WHERE id = %s",
            (json.dumps(blocks), "completed" if finished else "active", mc["id"]))
    if message:
        logger.info(f"Macrocycle {mc['id']} re-flowed after block {idx}: {message}")
    return {"macrocycle_id": mc["id"], "next_index": idx + 1, "message": message, "finished": finished}

