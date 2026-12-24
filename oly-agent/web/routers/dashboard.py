# web/routers/dashboard.py
import logging
from datetime import date, timedelta

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from web.auth import get_current_athlete_id
from web.deps import get_db
from web.queries import dashboard as q
from web.queries import log_session as lq
from web.queries import max_history as mh
from web.queries import program as pq
from web.training_days import session_calendar

from shared.timeutil import today_in_tz

logger = logging.getLogger(__name__)
router = APIRouter()


def _as_date(v) -> date:
    return date.fromisoformat(v) if isinstance(v, str) else v


def _current_week(start_date, duration_weeks: int, today: date | None = None) -> int:
    start_date = _as_date(start_date)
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
    ratios = await q.get_lift_ratios(conn, athlete_id, maxes)
    goal_progress = await q.get_goal_progress(conn, athlete_id, today, maxes)
    ctx: dict = {"request": request, "program": None, "sessions": [],
                 "adherence": {}, "warnings": [], "current_week": 1,
                 "maxes": maxes, "ratios": ratios, "goal_progress": goal_progress,
                 "sparklines": await mh.load_sparklines(conn, athlete_id),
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
        # UX-4 / UX-18: the next session to train is the first unlogged one in
        # program order, whatever the calendar says — an athlete a week behind
        # otherwise never saw the sessions skipped
        unlogged = await q.get_unlogged_sessions(conn, program["id"])
        next_session = await lq.get_session_with_exercises(conn, unlogged[0]["id"]) if unlogged else None
        ends = _as_date(program["start_date"]) + timedelta(weeks=program["duration_weeks"])
        ctx.update({
            "next_session": next_session,
            # unlogged sessions of the weeks before the calendar's current one
            "sessions_behind": sum(1 for s in unlogged if s["week_number"] < week),
            # UX-19: everything logged, or the last week is past with some left
            "block_finished": bool(adherence.get("prescribed")) and not unlogged,
            "block_over": bool(unlogged) and today >= ends,
            "unlogged_count": len(unlogged),
            # UX-25: the date of a (week, day), when the athlete chose training weekdays
            "session_day": session_calendar(program, await q.get_training_weekdays(conn, athlete_id)),
            "program": program,
            "current_week": week,
            "sessions": sessions,
            "adherence": adherence,
            "warnings": warnings,
        })

    logger.info(f"Dashboard: athlete {athlete_id}, program={program['id'] if program else None}, week={ctx['current_week']}")
    return templates.TemplateResponse(request, "dashboard.html", ctx)
