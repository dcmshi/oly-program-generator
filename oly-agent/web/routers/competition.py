# web/routers/competition.py
"""FEAT-7: the competition-day plan — attempts and a warm-up timeline (`competition_day`)."""

from competition_day import competition_plan
from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from web.auth import get_current_athlete_id
from web.deps import get_db

router = APIRouter(prefix="/competition")


@router.get("", response_class=HTMLResponse)
async def competition_page(request: Request, conn=Depends(get_db),
                           athlete_id: int = Depends(get_current_athlete_id)):
    from web.app import templates
    from web.queries.profile import get_active_goal
    from web.queries.program import get_athlete_maxes
    from weight_resolver import build_maxes_dict

    rows = [r for r in await get_athlete_maxes(conn, athlete_id) if not r["is_estimated"]]
    maxes = build_maxes_dict([{"name": r["exercise_name"], "weight_kg": r["weight_kg"]} for r in rows])
    plan = competition_plan(maxes, await get_active_goal(conn, athlete_id))
    return templates.TemplateResponse(request, "competition.html", {"request": request, "plan": plan})
