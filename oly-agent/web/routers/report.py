# web/routers/report.py
"""The printable end-of-block report (FEAT-28): the stored outcome of one
completed program and its weekly volume. Computes nothing new, calls no model."""
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from web.auth import get_current_athlete_id
from web.deps import get_db
from web.queries import profile as qprof
from web.queries import program as q

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/program")


@router.get("/{program_id}/report", response_class=HTMLResponse)
async def block_report(
    program_id: int,
    request: Request,
    conn=Depends(get_db),
    athlete_id: int = Depends(get_current_athlete_id),
):
    from web.app import templates
    program = await q.get_program(conn, program_id)
    if not program or program["athlete_id"] != athlete_id:
        logger.warning(f"Report for program {program_id} refused to athlete {athlete_id}")
        raise HTTPException(status_code=404, detail="Program not found")
    athlete = await qprof.get_athlete(conn, athlete_id) or {}
    return templates.TemplateResponse(request, "block_report.html", {
        "request": request, "program": program, "athlete_name": athlete.get("name"),
        "outcome": program["outcome_summary"] if program["status"] == "completed" else None,
        "volume": await q.get_program_volume_by_week(conn, program_id),
    })
