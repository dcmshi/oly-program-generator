# web/plan_compare.py
"""Plan skeletons without generating anything (FEAT-33).

ASSESS and PLAN are deterministic, so what a block would look like — phase,
weeks, intensity, lift counts, the shape of each day — can be shown before
anything is paid for. They are the pipeline's own functions on a psycopg2
connection, so callers run `skeletons` in a thread (like the importers); its
transaction is READ ONLY. No LLM call, no job, no write.
"""

import dataclasses
import logging
from dataclasses import dataclass

from assess import assess
from coach import CoachConstraints, apply_constraints
from macrocycle import macrocycle_weeks, plan_blocks, set_block_weeks
from models import AthleteContext, ProgramPlan
from plan import plan
from prefs import training_preferences

from shared.constants import MACROCYCLE_WEEKS_DEFAULT

logger = logging.getLogger(__name__)

VOLUME_TABLE_LABELS = {"prilepin": "Prilepin", "medvedev": "Medvedyev"}


@dataclass(frozen=True)
class PlanOptions:
    """What the generate form can change about a plan. None = the profile's own."""
    weeks: int | None = None
    macrocycle: bool = False
    macrocycle_weeks: int | None = None
    volume_table: str | None = None
    coach: dict | None = None              # CoachConstraints.to_json()


def _phase(phase: str) -> str:
    return phase.replace("_", " ").capitalize()


def _with_volume_table(ctx: AthleteContext, table: str) -> AthleteContext:
    stored = ctx.athlete.get("exercise_preferences") or {}
    prefs = {**training_preferences(ctx.athlete), "volume_table": table}
    return dataclasses.replace(ctx, athlete={**ctx.athlete, "exercise_preferences": {**stored, "prefs": prefs}})


def _skeleton(conn, ctx: AthleteContext, options: PlanOptions) -> dict:
    """The plan `orchestrator.run` would make from these options, for the page."""
    constraints = CoachConstraints.from_json(options.coach) if options.coach else None
    if options.volume_table:
        ctx = _with_volume_table(ctx, options.volume_table)
    ctx = apply_constraints(ctx, constraints)
    blocks: list[dict] = []
    if options.macrocycle:
        blocks = plan_blocks(ctx.level, macrocycle_weeks(ctx.weeks_to_competition, options.macrocycle_weeks),
                             competition=ctx.weeks_to_competition is not None)
    planned = plan(ctx, conn, duration_weeks=options.weeks, block=blocks[0] if blocks else None,
                   phase=constraints.phase if constraints and not blocks else None,
                   intensity_cap=constraints.intensity_cap if constraints else None)
    if blocks and planned.duration_weeks != blocks[0]["weeks"]:
        blocks = set_block_weeks(blocks, 0, planned.duration_weeks, "first program, capped")
    return _view(ctx, planned, blocks, options)


def _view(ctx: AthleteContext, planned: ProgramPlan, blocks: list[dict], options: PlanOptions) -> dict:
    weeks = [{"week": t.week_number, "phase": _phase(planned.phase), "deload": "Deload" if t.is_deload else "",
              "intensity": f"{t.intensity_floor:g}–{t.intensity_ceiling:g}%",
              "reps": str(t.total_competition_lift_reps)} for t in planned.weekly_targets]
    deloads = [str(w["week"]) for w in weeks if w["deload"]]
    table = training_preferences(ctx.athlete)["volume_table"]
    meet = ctx.weeks_to_competition
    notes = []
    if options.weeks and not blocks and planned.duration_weeks != options.weeks:
        why = ("the meet date sets the length" if meet is not None and not (options.coach or {}).get("phase")
               else "the athlete's level, or having no completed program yet, limits it")
        notes.append(f"You asked for {options.weeks} weeks; {why}.")
    if len(blocks) > 1:
        notes.append("The weeks below are block 1. Each later block is planned when the one before it is "
                     "completed, from how it went.")
    return {
        "facts": {
            "Phase": _phase(planned.phase),
            "Length": f"{planned.duration_weeks} weeks",
            "Days a week": str(planned.sessions_per_week),
            "Weeks to the meet": str(meet) if meet is not None else "no meet date",
            "Volume table": VOLUME_TABLE_LABELS.get(table, table),
            "Deload weeks": ", ".join(deloads) or "none",
            "Competition-lift reps": str(sum(t.total_competition_lift_reps for t in planned.weekly_targets)),
            "Macrocycle": " → ".join(f"{_phase(b['phase'])} {b['weeks']} wk" for b in blocks) or "no",
        },
        "weeks": weeks,
        "days": [{"day": t.day_number, "label": t.label} for t in planned.session_templates],
        "notes": notes,
    }


def skeletons(database_url: str, athlete_id: int, options: list[PlanOptions]) -> list[dict]:
    """One skeleton per option set, or {"error": why} for one that can't be
    planned (a meet too close for a macrocycle, a date in the past)."""
    from shared.db import get_connection
    conn = get_connection(database_url)
    try:
        conn.set_session(readonly=True)
        ctx = assess(athlete_id, conn)
        out = []
        for o in options:
            try:
                out.append(_skeleton(conn, ctx, o))
            except ValueError as e:              # CoachConstraintError included
                out.append({"error": str(e)})
        return out
    finally:
        conn.rollback()
        conn.close()


_WEEK_FIELDS = (("phase", "phase"), ("deload", "deload"), ("intensity", "intensity"), ("reps", "reps"))


def compare(a: dict, b: dict) -> dict:
    """Two skeletons row by row. `differs` marks a fact or a day; a week lists
    what differs in it, so the page can say so in words."""
    facts = [{"label": k, "a": a["facts"][k], "b": b["facts"][k], "differs": a["facts"][k] != b["facts"][k]}
             for k in a["facts"]]
    weeks = []
    for i in range(max(len(a["weeks"]), len(b["weeks"]))):
        wa, wb = (p["weeks"][i] if i < len(p["weeks"]) else None for p in (a, b))
        if wa and wb:
            differs = [name for key, name in _WEEK_FIELDS if wa[key] != wb[key]]
        else:
            differs = ["only in plan A" if wa else "only in plan B"]
        weeks.append({"week": i + 1, "a": wa, "b": wb, "differs": differs})
    by_day = [{d["day"]: d["label"] for d in p["days"]} for p in (a, b)]
    days = [{"day": n, "a": by_day[0].get(n), "b": by_day[1].get(n), "differs": by_day[0].get(n) != by_day[1].get(n)}
            for n in sorted(by_day[0].keys() | by_day[1].keys())]
    return {"facts": facts, "weeks": weeks, "days": days,
            "same": not any(r["differs"] for r in (*facts, *weeks, *days))}


MACROCYCLE_HINT = f"To the meet date, or {MACROCYCLE_WEEKS_DEFAULT} weeks without one."
