# oly-agent/eval/queries.py
"""
The evaluation query set (RAG-M6).

Two families:

* **production-shaped** — the exact strings `retrieve.py` sends, built with its
  own builders (`build_session_query`, `build_fault_query`, `build_limiter_query`)
  from the UI vocabularies (`web/options.py`) for an intermediate athlete: one
  session query per (phase × session template), one fault query per
  `FAULT_OPTIONS` value, one limiter query per `STRENGTH_LIMITER_OPTIONS` value.
  Each carries the same `preferred_chunk_types` production uses, so an eval run
  measures what generation actually receives (production parity — the legacy
  report searched unfiltered).

* **legacy** — the 22 free-form coach questions from the design doc
  (`oly-ingestion/eval_queries.py`), scored under the session preference.

EVAL-2 (2026-12-09) added session-shaped variants through the same builder,
each its own `kind` so the original families stay comparable across runs:

* **population** — since RAGX-8 (2026-12-10) the population queries
  production sends (`build_population_query`: female, youth, masters), scored
  raw like the fault and limiter queries. They were the accumulation sessions
  with a "masters athlete"-style qualifier until production dropped it; a
  population athlete's session query is now the plain session query;
* **deload** — accumulation week 4, the deload week (`deload week` in the query);
* **level** — accumulation week 1 for a beginner and an advanced athlete.

Every session-shaped query carries `program` (the program it belongs to) and
`week`, so `run_eval --composed` can replay a program's sessions in order
through `compose_session_context`, and `athlete_populations` (the eval
athlete's: none), so the eval applies the RAGX-7 population-source penalty
the production session search does. Queries without it search unpenalised,
as their production twins do.
"""

import sys
from pathlib import Path

_AGENT = Path(__file__).resolve().parent.parent
_REPO = _AGENT.parent
for p in (str(_REPO), str(_AGENT), str(_REPO / "oly-ingestion")):
    if p not in sys.path:
        sys.path.insert(0, p)

from demographics import athlete_populations
from models import AthleteContext, ProgramPlan, SessionTemplate, WeekTarget
from phase_profiles import PHASE_PROFILES, build_weekly_targets
from retrieve import (
    FAULT_PREFERRED_TYPES,
    SESSION_PREFERRED_TYPES,
    build_fault_query,
    build_limiter_query,
    build_population_query,
    build_session_query,
)
from session_templates import get_session_templates

from shared.schema_enums import SOURCE_POPULATIONS

EVAL_LEVEL = "intermediate"
EVAL_SESSIONS_PER_WEEK = 4


EVAL_DURATION_WEEKS = 4
EVAL_DELOAD_WEEK = 4
LEVEL_VARIANTS: tuple[str, ...] = ("beginner", "advanced")
VARIANT_PHASE = "accumulation"


def _ctx(level: str = EVAL_LEVEL, faults=None, limiters=None, **demographics) -> AthleteContext:
    return AthleteContext(
        athlete={"name": "eval", "level": level, "lift_emphasis": "balanced",
                 "strength_limiters": limiters or []},
        level=level, maxes={}, active_goal=None, previous_program=None, recent_logs=[],
        technical_faults=faults or [], injuries=[], sessions_per_week=EVAL_SESSIONS_PER_WEEK,
        weeks_to_competition=None, **demographics,
    )


def _plan(phase: str, level: str = EVAL_LEVEL, week: int = 1) -> tuple[ProgramPlan, WeekTarget]:
    raw = build_weekly_targets(phase, EVAL_DURATION_WEEKS, level)
    templates = [
        SessionTemplate(day_number=t["day_number"], label=t["label"], primary_movement=t["primary_movement"],
                        secondary_movements=t["secondary_movements"], session_volume_share=t["session_volume_share"])
        for t in get_session_templates(EVAL_SESSIONS_PER_WEEK)
    ]
    target = raw[week - 1]
    wt = WeekTarget(week_number=week, volume_modifier=target["volume_modifier"],
                    intensity_floor=target["intensity_floor"], intensity_ceiling=target["intensity_ceiling"],
                    total_competition_lift_reps=20, reps_per_set_range=target["reps_per_set_range"],
                    is_deload=target["is_deload"])
    plan = ProgramPlan(phase=phase, duration_weeks=EVAL_DURATION_WEEKS, sessions_per_week=EVAL_SESSIONS_PER_WEEK,
                       deload_week=EVAL_DELOAD_WEEK, weekly_targets=[wt], session_templates=templates,
                       active_principles=[], supporting_chunks=[])
    return plan, wt


def _session_query(qid: str, kind: str, program: str, week: int, ctx: AthleteContext,
                   plan: ProgramPlan, tmpl: SessionTemplate, wt: WeekTarget) -> dict:
    return {
        "id": qid,
        "kind": kind,
        "query": build_session_query(ctx, plan, tmpl, wt),
        "preferred_chunk_types": list(SESSION_PREFERRED_TYPES),
        "expected_topics": [f"{tmpl.primary_movement}_programming"],
        "program": program,
        "week": week,
        "day": tmpl.day_number,
        "athlete_populations": athlete_populations(ctx),
    }


def variant_queries() -> list[dict]:
    """EVAL-2: population queries (RAGX-8), and deload-week and level variants
    of the accumulation sessions, built by the production query builders."""
    out: list[dict] = [{
        "id": f"population:{population}",
        "kind": "population",
        "query": build_population_query(population),
        "preferred_chunk_types": list(SESSION_PREFERRED_TYPES),
        "expected_topics": [],
    } for population in SOURCE_POPULATIONS]
    phase = VARIANT_PHASE
    deload_plan, deload_wt = _plan(phase, week=EVAL_DELOAD_WEEK)
    assert deload_wt.is_deload, "the eval plan's deload week moved"
    for tmpl in deload_plan.session_templates:
        out.append(_session_query(f"deload:{phase}:d{tmpl.day_number}:{tmpl.primary_movement}",
                                  "deload", phase, EVAL_DELOAD_WEEK, _ctx(), deload_plan, tmpl, deload_wt))
    for level in LEVEL_VARIANTS:
        level_plan, level_wt = _plan(phase, level=level)
        for tmpl in level_plan.session_templates:
            out.append(_session_query(f"level:{phase}:d{tmpl.day_number}:{tmpl.primary_movement}:{level}",
                                      "level", f"{phase}:{level}", 1, _ctx(level=level), level_plan, tmpl, level_wt))
    return out


def production_queries() -> list[dict]:
    """[{id, kind, query, preferred_chunk_types, expected_topics}] — the strings production sends."""
    from web.options import FAULT_OPTIONS, STRENGTH_LIMITER_OPTIONS  # UI vocabularies (dev tool; not pipeline code)

    out: list[dict] = []
    for phase in PHASE_PROFILES:
        plan, wt = _plan(phase)
        for tmpl in plan.session_templates:
            out.append(_session_query(f"session:{phase}:d{tmpl.day_number}:{tmpl.primary_movement}",
                                      "session", phase, 1, _ctx(), plan, tmpl, wt))
    for _label, fault in FAULT_OPTIONS:
        out.append({
            "id": f"fault:{fault}",
            "kind": "fault",
            "query": build_fault_query(fault, EVAL_LEVEL),
            "preferred_chunk_types": list(FAULT_PREFERRED_TYPES),
            "expected_topics": ["fault_correction"],
        })
    for _label, limiter in STRENGTH_LIMITER_OPTIONS:
        out.append({
            "id": f"limiter:{limiter}",
            "kind": "limiter",
            "query": build_limiter_query(limiter, EVAL_LEVEL),
            "preferred_chunk_types": list(SESSION_PREFERRED_TYPES),
            "expected_topics": ["exercise_selection_rationale"],
        })
    return out


def legacy_queries() -> list[dict]:
    from eval_queries import RETRIEVAL_EVAL_QUERIES

    return [
        {
            "id": f"legacy:{i:02d}",
            "kind": "legacy",
            "query": q["query"],
            "preferred_chunk_types": list(SESSION_PREFERRED_TYPES),
            "expected_topics": list(q.get("expected_topics", [])),
            "note": q.get("note", ""),
        }
        for i, q in enumerate(RETRIEVAL_EVAL_QUERIES, 1)
    ]


def all_queries() -> list[dict]:
    queries = production_queries() + variant_queries() + legacy_queries()
    ids = [q["id"] for q in queries]
    assert len(ids) == len(set(ids)), "duplicate query ids"
    return queries
