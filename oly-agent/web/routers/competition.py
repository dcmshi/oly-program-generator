# web/routers/competition.py
"""The competition-day plan (FEAT-7: `competition_day`) and the meets logged
afterwards (FEAT-12: `queries.competition`)."""

import logging

from competition_day import competition_plan
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from web.auth import get_current_athlete_id, get_form_athlete_id
from web.deps import get_db, limiter
from web.formparse import text_fields
from web.queries import competition as q
from web.units import display_unit_var

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/competition")


async def _today(conn, athlete_id: int):
    from web.queries.dashboard import get_athlete_timezone

    from shared.timeutil import today_in_tz
    return today_in_tz(await get_athlete_timezone(conn, athlete_id))


async def _results_context(conn, athlete_id: int, goal: dict | None, today, **extra) -> dict:
    """What `partials/meet_results.html` reads. A fresh form starts on the goal's
    meet when that is today or past and not logged yet."""
    results = await q.list_results(conn, athlete_id)
    meet_date = (goal or {}).get("competition_date")
    due = meet_date and meet_date <= today and all(r["meet_date"] != meet_date for r in results)
    return {
        "results": results, "lift_names": q.LIFT_NAMES, "unit": display_unit_var.get(), "today": today.isoformat(),
        "defaults": {"name": ((goal or {}).get("competition_name") or "") if due else "",
                     "meet_date": (meet_date if due else today).isoformat(),
                     "weight_class": results[0]["weight_class"] if results else None},
        "form": {}, "errors": {}, "outcomes": [], "message": None, **extra,
    }


@router.get("", response_class=HTMLResponse)
async def competition_page(request: Request, conn=Depends(get_db),
                           athlete_id: int = Depends(get_current_athlete_id)):
    from web.app import templates
    from web.queries.profile import get_active_goal
    from web.queries.program import get_athlete_maxes
    from weight_resolver import build_maxes_dict

    rows = [r for r in await get_athlete_maxes(conn, athlete_id) if not r["is_estimated"]]
    maxes = build_maxes_dict([{"name": r["exercise_name"], "weight_kg": r["weight_kg"]} for r in rows])
    goal = await get_active_goal(conn, athlete_id)
    return templates.TemplateResponse(request, "competition.html", {
        "request": request, "plan": competition_plan(maxes, goal),
        **await _results_context(conn, athlete_id, goal, await _today(conn, athlete_id))})


@router.post("/results", response_class=HTMLResponse)
@limiter.limit("20/minute")
async def log_meet_result(request: Request, conn=Depends(get_db),
                          athlete_id: int = Depends(get_form_athlete_id)):
    from web.app import templates
    from web.queries.profile import get_active_goal

    form = text_fields(await request.form())
    goal, today = await get_active_goal(conn, athlete_id), await _today(conn, athlete_id)
    data, errors = q.parse_meet_form(form, today)
    outcomes, message = [], None
    if not errors:
        data |= q.goal_targets(goal, data["meet_date"])
        if await q.save_result(conn, athlete_id, data) is None:
            errors = {"meet_date": "You already logged a meet on this date. Remove it first to log it again."}
        else:
            outcomes = await q.apply_to_maxes(conn, athlete_id, data)
            message = f"{data['name']} saved"
            logger.info(f"Meet logged: athlete {athlete_id}, {data['meet_date']}, "
                        f"{[(o['lift'], o['outcome']) for o in outcomes]}")
    return templates.TemplateResponse(request, "partials/meet_results.html", {
        "request": request, **await _results_context(conn, athlete_id, goal, today, errors=errors, outcomes=outcomes,
                                                     message=message, form=form if errors else {})})


@router.post("/results/{result_id}/delete", response_class=HTMLResponse)
@limiter.limit("20/minute")
async def delete_meet_result(request: Request, result_id: int, conn=Depends(get_db),
                             athlete_id: int = Depends(get_current_athlete_id)):
    from web.app import templates
    from web.queries.profile import get_active_goal

    if not await q.delete_result(conn, athlete_id, result_id):
        raise HTTPException(status_code=404, detail="Meet result not found")
    logger.info(f"Meet result {result_id} deleted: athlete {athlete_id}")
    return templates.TemplateResponse(request, "partials/meet_results.html", {
        "request": request, **await _results_context(
            conn, athlete_id, await get_active_goal(conn, athlete_id), await _today(conn, athlete_id),
            message="Result removed. If it set a max, check that on the dashboard.")})
