# web/queries/share.py
"""Data for the shareable program page (SHARE-1): one JSON blob the standalone
page renders from — athlete card, each program's sessions, coach brief,
macrocycle, model cost, and the sources each session's prompt cited, resolved
from generation_log.retrieval_set to titles."""

import re
from decimal import Decimal

from web.queries import program as pq

MAX_SHARED_PROGRAMS = 6


async def sources_by_session(conn, program_id: int) -> dict[str, dict]:
    """{"<week>-<day>": {"C1": {title, author, type}, …}} from each session's
    final attempt (the labels its rationale cites). The attempt comes from the
    shared final-attempt query (REFAC-3), so a flagged session — saved from a
    validation_error attempt — shows its sources too (BUG-6)."""
    from program_audit import final_attempts_sql
    from web.async_db import async_fetch_all
    rows = await async_fetch_all(
        conn, final_attempts_sql("week_number, day_number, retrieval_set", "$1"), program_id)
    return {f"{r['week_number']}-{r['day_number']}": labels for r, labels in await _cited_sources(conn, rows)}


async def session_sources(conn, program_id: int, week: int, day: int) -> dict[str, dict]:
    """`sources_by_session` for one session, {"C1": …} — the log page's "Why" (UX-27)."""
    from program_audit import final_attempts_sql
    from web.async_db import async_fetch_all
    attempts = final_attempts_sql("week_number, day_number, retrieval_set", "$1")
    rows = await async_fetch_all(
        conn, f"SELECT * FROM ({attempts}) AS final WHERE week_number = $2 AND day_number = $3", program_id, week, day)
    return next((labels for _, labels in await _cited_sources(conn, rows)), {})


async def sources_by_program(conn, program_ids: list[int]) -> dict[int, dict[str, dict]]:
    """`sources_by_session` for several programs in the same two queries
    (PERF-12): the shared final-attempt query once per id, inside one statement."""
    from program_audit import final_attempts_sql
    from web.async_db import async_fetch_all
    attempts = final_attempts_sql("week_number, day_number, retrieval_set", "asked.id")
    rows = await async_fetch_all(
        conn,
        f"SELECT asked.id AS program_id, final.* FROM unnest($1::int[]) AS asked(id) "
        f"CROSS JOIN LATERAL ({attempts}) AS final",
        program_ids,
    )
    out: dict[int, dict[str, dict]] = {pid: {} for pid in program_ids}
    for r, labels in await _cited_sources(conn, rows):
        out[r["program_id"]][f"{r['week_number']}-{r['day_number']}"] = labels
    return out


async def _cited_sources(conn, attempts: list[dict]) -> list[tuple[dict, dict]]:
    """(attempt, {"C1": {title, author, type}, …}) for each final attempt that
    was stored and logged a retrieval set."""
    from web.async_db import async_fetch_all
    rows = [r for r in attempts if r["outcome"] != "failed" and r["retrieval_set"] is not None]
    source_ids = {item.get("source_id") for r in rows for item in (r["retrieval_set"] or [])
                  if isinstance(item, dict) and item.get("source_id")}
    titles = {}
    if source_ids:
        for s in await async_fetch_all(conn, "SELECT id, title, author, source_type FROM sources WHERE id = ANY($1::int[])",
                                       sorted(source_ids)):
            titles[s["id"]] = {"title": s["title"], "author": s["author"], "type": s["source_type"]}
    return [(r, {item["label"]: titles[item["source_id"]] for item in (r["retrieval_set"] or [])
                 if isinstance(item, dict) and item.get("label") and item.get("source_id") in titles})
            for r in rows]


_CITATION = re.compile(r"\s*\[((?:C?\d+)(?:\s*,\s*C?\d+)*)\]")


def exercise_why(exercise: dict, session_sources: dict | None) -> dict | None:
    """FEAT-2: an exercise's selection rationale with its `[Cn]` labels taken
    out, and the sources those labels name — the program page's "Why" line,
    the same reading the share page does in JS. None when there is no
    rationale (imported programs, the max test)."""
    text = (exercise.get("selection_rationale") or "").strip()
    if not text:
        return None
    labels = [f"C{n.strip().lstrip('C')}" for m in _CITATION.finditer(text) for n in m.group(1).split(",")]
    cited, seen = [], set()
    for label in labels:
        src = (session_sources or {}).get(label)
        if src and src["title"] not in seen:
            seen.add(src["title"])
            cited.append(src)
    return {"why": _CITATION.sub("", text).strip(), "sources": cited}


def _num(v):
    """NUMERIC columns arrive as Decimal; the page's JSON wants plain numbers."""
    return float(v) if isinstance(v, Decimal) else v


async def build_share_data(conn, athlete_id: int, program_ids: list[int]) -> dict | None:
    """The page's data, or None when any id isn't one of this athlete's programs."""
    from web.async_db import async_fetch_all, async_fetch_one
    from web.queries import profile as qprof

    ids = list(dict.fromkeys(program_ids))[:MAX_SHARED_PROGRAMS]
    if not ids:
        return None
    rows = await async_fetch_all(
        conn,
        """
        SELECT id, name, phase::text AS phase, status, duration_weeks, sessions_per_week, start_date,
               rationale, generation_params, macrocycle_id, macrocycle_block_index
        FROM generated_programs WHERE athlete_id = $1 AND id = ANY($2::int[])
        """,
        athlete_id, ids,
    )
    if len(rows) != len(ids):
        return None
    by_id = {r["id"]: dict(r) for r in rows}

    athlete = await qprof.get_athlete(conn, athlete_id) or {}
    maxes = await async_fetch_all(
        conn,
        """
        SELECT e.name, am.weight_kg FROM athlete_maxes am JOIN exercises e ON e.id = am.exercise_id
        WHERE am.athlete_id = $1 AND am.max_type = 'current' ORDER BY e.name
        """,
        athlete_id,
    )
    previous = await async_fetch_one(
        conn,
        """
        SELECT name, duration_weeks, outcome_summary FROM generated_programs
        WHERE athlete_id = $1 AND status = 'completed' ORDER BY updated_at DESC LIMIT 1
        """,
        athlete_id,
    )

    # One query each for all the programs, not one per program (PERF-12)
    macro_ids = sorted({p["macrocycle_id"] for p in by_id.values() if p.get("macrocycle_id")})
    blocks = {m["id"]: m["blocks"] for m in await async_fetch_all(
        conn, "SELECT id, blocks FROM macrocycles WHERE id = ANY($1::int[]) AND athlete_id = $2",
        macro_ids, athlete_id)} if macro_ids else {}
    costs = {r["program_id"]: r["cost"] for r in await async_fetch_all(
        conn, "SELECT program_id, SUM(estimated_cost_usd) AS cost FROM generation_log "
              "WHERE program_id = ANY($1::int[]) GROUP BY program_id", ids)}
    all_sources = await sources_by_program(conn, ids)
    all_weeks = await pq.get_weeks_by_program(conn, ids)

    programs = []
    for pid in ids:
        p = by_id[pid]
        params = p.pop("generation_params") or {}
        macro = {"blocks": blocks.get(p["macrocycle_id"]) or []} if p.get("macrocycle_id") else None
        sources = all_sources[pid]
        sessions = []
        for week in all_weeks[pid]:
            for s in week["sessions"]:
                sessions.append({
                    "week_number": s["week_number"], "day_number": s["day_number"],
                    "session_label": s["session_label"],
                    "estimated_duration_minutes": s["estimated_duration_minutes"],
                    "sources": sources.get(f"{s['week_number']}-{s['day_number']}", {}),
                    "exercises": [{
                        k: _num(ex.get(k)) for k in (
                            "exercise_order", "exercise_name", "sets", "reps", "intensity_pct",
                            "intensity_reference", "absolute_weight_kg", "rpe_target", "rest_seconds",
                            "notes", "selection_rationale", "is_warmup", "is_comp_lift")
                    } for ex in s["exercises"]],
                })
        programs.append({
            "id": pid, "name": p["name"], "phase": p["phase"], "status": p["status"],
            "duration_weeks": p["duration_weeks"], "sessions_per_week": p["sessions_per_week"],
            "start_date": str(p["start_date"]) if p["start_date"] else None,
            "rationale": p["rationale"], "coach": params.get("coach"), "model": params.get("model"),
            "macrocycle": macro, "macrocycle_block_index": p.get("macrocycle_block_index"),
            "generation_cost_usd": float(costs.get(pid) or 0),
            "sessions": sessions,
        })

    prev = None
    if previous:
        outcome = previous.get("outcome_summary") or {}
        prev = {"name": previous["name"], "duration_weeks": previous["duration_weeks"],
                "adherence_pct": outcome.get("adherence_pct") if isinstance(outcome, dict) else None}
    return {
        "athlete": {
            "name": athlete.get("name"), "level": athlete.get("level"),
            "bodyweight_kg": _num(athlete.get("bodyweight_kg")), "weight_class": athlete.get("weight_class"),
            "training_age_years": _num(athlete.get("training_age_years")),
            "sessions_per_week": athlete.get("sessions_per_week"),
            "technical_faults": list(athlete.get("technical_faults") or []),
        },
        "maxes": {r["name"]: float(r["weight_kg"]) for r in maxes},
        "previous": prev,
        "programs": programs,
    }
