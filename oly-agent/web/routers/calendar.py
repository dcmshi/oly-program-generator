# web/routers/calendar.py
"""The active program by date (FEAT-15): a month grid and an .ics download."""

import logging
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from web.auth import get_current_athlete_id
from web.deps import get_db
from web.program_calendar import build_ics, dated_sessions, month_grids, why_no_dates
from web.queries import dashboard as dq
from web.queries import program as q
from web.routers.export import _attachment

from shared.timeutil import today_in_tz

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/program")


async def _dated(conn, program_id: int, athlete_id: int) -> tuple[dict, str, list, list]:
    """(program, why it has no dates, [(date, session)], sessions without a date)."""
    program = await q.get_program_head(conn, program_id)
    if not program or program["athlete_id"] != athlete_id:
        raise HTTPException(status_code=404, detail="Program not found")
    weekdays = await dq.get_training_weekdays(conn, athlete_id)
    if reason := why_no_dates(program, weekdays):
        return program, reason, [], []
    dated, undated = dated_sessions(program, await q.get_program_weeks(conn, program_id), weekdays)
    return program, "" if dated else "This program has no sessions yet.", dated, undated


@router.get("/{program_id}/calendar", response_class=HTMLResponse)
async def calendar_page(program_id: int, request: Request, conn=Depends(get_db),
                        athlete_id: int = Depends(get_current_athlete_id)):
    from web.app import templates
    program, reason, dated, undated = await _dated(conn, program_id, athlete_id)
    today = today_in_tz(await dq.get_athlete_timezone(conn, athlete_id))
    return templates.TemplateResponse(request, "program_calendar.html", {
        "request": request, "program": program, "reason": reason, "undated": undated,
        "months": month_grids(dated, today)})


@router.get("/{program_id}/calendar.ics")
async def calendar_file(program_id: int, request: Request, conn=Depends(get_db),
                        athlete_id: int = Depends(get_current_athlete_id)):
    program, reason, dated, _ = await _dated(conn, program_id, athlete_id)
    if reason:       # the calendar page says why
        return RedirectResponse(f"/program/{program_id}/calendar", status_code=303)
    logger.info(f"Calendar exported: athlete {athlete_id}, program {program_id}, {len(dated)} sessions")
    return Response(build_ics(program, dated, datetime.now(UTC)), media_type="text/calendar; charset=utf-8",
                    headers={"Content-Disposition": _attachment(program["name"] or "", "ics")})
