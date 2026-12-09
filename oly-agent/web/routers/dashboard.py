# web/routers/dashboard.py
import logging
from datetime import date

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from web.auth import get_current_athlete_id
from web.deps import get_db
from web.queries import dashboard as q
from web.queries import log_session as lq
from web.queries import program as pq

from shared.timeutil import today_in_tz

logger = logging.getLogger(__name__)
router = APIRouter()


def _current_week(start_date, duration_weeks: int, today: date | None = None) -> int:
    if isinstance(start_date, str):
        start_date = date.fromisoformat(start_date)
    today = today or date.today()  # caller passes the athlete's local today (W-L5)
    days_in = (today - start_date).days
    return max(1, min(duration_weeks, (days_in // 7) + 1))


@router.get("/", response_class=HTMLResponse)
async def dashboard(
    request: Request,
    conn=Depends(get_db),
    athlete_id: int = Depends(get_current_athlete_id),
):
    from web.app import templates
    program = await q.get_active_program(conn, athlete_id)
    # the athlete's local today (W-L5), for the week, the meet countdown and
    # the warnings window alike (BUG-22)
    today = today_in_tz(await q.get_athlete_timezone(conn, athlete_id))
    maxes = await pq.get_athlete_maxes(conn, athlete_id)
    ratios = await q.get_lift_ratios(conn, athlete_id)
    goal_progress = await q.get_goal_progress(conn, athlete_id, today)
    ctx: dict = {"request": request, "program": None, "sessions": [],
                 "adherence": {}, "warnings": [], "current_week": 1,
                 "maxes": maxes, "ratios": ratios, "goal_progress": goal_progress,
                 "draft": None, "next_session": None}

    if program and program["status"] == "draft":
        # UX-15: a draft hasn't started — no week maths, no adherence, no
        # logging; say how far its generation got and whether it stopped.
        ctx.update({
            "program": program,
            "draft": {
                "saved": await q.get_saved_session_count(conn, program["id"]),
                "planned": program["duration_weeks"] * program["sessions_per_week"],
                "reason": pq.stopped_reason(program),
            },
        })
    elif program:
        week = _current_week(program["start_date"], program["duration_weeks"], today)
        sessions = await q.get_current_week_sessions(conn, program["id"], week)
        adherence = await q.get_adherence(conn, program["id"], week)
        warnings = await q.get_warnings(conn, athlete_id, today)
        # UX-4: the next unlogged session, with its exercises, first — this
        # week's, else the first of next week once this one is all logged
        upcoming = next((x for x in sessions if not x["log_id"]), None)
        if upcoming is None and week < program["duration_weeks"]:
            upcoming = next((x for x in await q.get_current_week_sessions(conn, program["id"], week + 1)
                             if not x["log_id"]), None)
        next_session = await lq.get_session_with_exercises(conn, upcoming["id"]) if upcoming else None
        ctx.update({
            "next_session": next_session,
            "program": program,
            "current_week": week,
            "sessions": sessions,
            "adherence": adherence,
            "warnings": warnings,
        })

    logger.info(f"Dashboard: athlete {athlete_id}, program={program['id'] if program else None}, week={ctx['current_week']}")
    return templates.TemplateResponse(request, "dashboard.html", ctx)
