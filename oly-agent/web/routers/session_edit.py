# web/routers/session_edit.py
"""FEAT-1: swap one exercise, or regenerate one session, of a stored program."""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from web.auth import get_account_id, get_current_athlete_id
from web.deps import get_db, limiter
from web.queries import session_edit as q

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/program")

NOTE_MAX_CHARS = 500


def _refuse_unless_editable(row: dict | None, athlete_id: int) -> dict:
    if not row or row["athlete_id"] != athlete_id:
        raise HTTPException(status_code=404, detail="Not found")
    if row["status"] not in q.EDITABLE_STATUSES:
        raise HTTPException(status_code=409, detail="Only a draft or the active program can be edited")
    if row["logged"]:
        raise HTTPException(status_code=409, detail="This session is already logged")
    return row


@router.get("/{program_id}/exercise/{exercise_row_id}/swap", response_class=HTMLResponse)
async def swap_form(
    program_id: int,
    exercise_row_id: int,
    request: Request,
    conn=Depends(get_db),
    athlete_id: int = Depends(get_current_athlete_id),
):
    from web.app import templates
    row = _refuse_unless_editable(await q.editable_exercise(conn, program_id, exercise_row_id), athlete_id)
    options = [] if row["complex_id"] else await q.swap_options(
        conn, athlete_id, row["movement_family"], row["exercise_name"])
    return templates.TemplateResponse(request, "partials/exercise_swap.html", {
        "request": request, "program_id": program_id, "row": row, "options": options,
    })


@router.post("/{program_id}/exercise/{exercise_row_id}/swap", response_class=HTMLResponse)
@limiter.limit("30/minute")
async def swap_exercise(
    program_id: int,
    exercise_row_id: int,
    request: Request,
    exercise_name: Annotated[str, Form(min_length=1, max_length=200)],
    conn=Depends(get_db),
    athlete_id: int = Depends(get_current_athlete_id),
):
    from web.queries.adapt import effective_maxes
    row = _refuse_unless_editable(await q.editable_exercise(conn, program_id, exercise_row_id), athlete_id)
    if row["complex_id"]:
        raise HTTPException(status_code=409, detail="A complex can't be swapped — regenerate the session")
    options = await q.swap_options(conn, athlete_id, row["movement_family"], row["exercise_name"])
    if exercise_name not in options:
        raise HTTPException(status_code=422, detail="Pick an exercise from the list")
    await q.apply_swap(conn, row, exercise_name, await effective_maxes(conn, athlete_id, row["phase"]))
    logger.info(f"Program {program_id}: {row['exercise_name']} → {exercise_name} "
                f"(W{row['week_number']}D{row['day_number']}, athlete {athlete_id})")
    return HTMLResponse("", headers={"HX-Redirect": f"/program/{program_id}"})


@router.post("/{program_id}/session/{week}/{day}/regenerate", response_class=HTMLResponse)
@limiter.limit("5/minute")
async def regenerate(
    program_id: int,
    week: int,
    day: int,
    request: Request,
    note: Annotated[str, Form(max_length=NOTE_MAX_CHARS)] = "",
    conn=Depends(get_db),
    athlete_id: int = Depends(get_current_athlete_id),
    account_id: int = Depends(get_account_id),
):
    from web import jobs
    from web.app import templates
    row = _refuse_unless_editable(await q.editable_session(conn, program_id, week, day), athlete_id)
    if not row["resumable_plan"]:
        raise HTTPException(status_code=409, detail="This program predates resume support; its plan can't be rebuilt")
    await jobs.require_budget(conn, account_id)      # FEAT-40
    try:
        job_id = await jobs.submit_session_regeneration(
            athlete_id, program_id, week, day, note=note.strip() or None,
            request_id=getattr(request.state, "request_id", "-"), account_id=account_id)
    except jobs.GenerationInFlightError:
        return HTMLResponse('<p class="text-amber-700 text-xs">A generation is already running for your '
                            "account — try again when it finishes.</p>", status_code=409)
    return templates.TemplateResponse(request, "partials/session_regen_status.html", {
        "request": request, "program_id": program_id, "job_id": job_id, "week": week, "day": day,
        "job": {"status": "running"},
    })


@router.get("/{program_id}/session/{week}/{day}/regenerate/{job_id}", response_class=HTMLResponse)
async def regenerate_status(
    program_id: int,
    week: int,
    day: int,
    job_id: str,
    request: Request,
    athlete_id: int = Depends(get_current_athlete_id),
):
    from web import jobs
    from web.app import templates
    job = await jobs.get_job_status(job_id, athlete_id)
    if job["status"] == "done":
        return HTMLResponse("", headers={"HX-Redirect": f"/program/{program_id}"})
    return templates.TemplateResponse(request, "partials/session_regen_status.html", {
        "request": request, "program_id": program_id, "job_id": job_id, "week": week, "day": day,
        "job": job,
    })
