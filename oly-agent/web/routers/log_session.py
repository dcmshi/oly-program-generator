# web/routers/log_session.py
import logging
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from web.auth import get_current_athlete_id
from web.deps import get_db, limiter
from web.formparse import parse_float, text_fields
from web.queries import log_session as q
from web.queries.dashboard import get_athlete_timezone

from shared.timeutil import today_in_tz

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/log")


def _log_date(log: dict) -> date:
    """The training log's own date — a promoted max is dated when it was
    lifted, not when the server happened to receive the form (BUG-12)."""
    value = log.get("log_date")
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


def _stored_make_rate(tle: dict | None) -> float | None:
    """The logged entry's make rate as a 0–1 float (asyncpg returns Decimal)."""
    if not tle or tle.get("make_rate") is None:
        return None
    return float(tle["make_rate"])


async def _get_owned_session(conn, session_id: int, athlete_id: int) -> dict:
    session = await q.get_session_with_exercises(conn, session_id)
    if not session or session["athlete_id"] != athlete_id:
        logger.warning(f"Session {session_id} not found or not owned by athlete {athlete_id}")
        raise HTTPException(status_code=404, detail="Session not found")
    return session


async def _get_owned_log(conn, log_id: int, athlete_id: int) -> dict:
    log = await q.get_log_by_id(conn, log_id)
    if not log or log["athlete_id"] != athlete_id:
        logger.warning(f"Log {log_id} not found or not owned by athlete {athlete_id}")
        raise HTTPException(status_code=404, detail="Log not found")
    return log


@router.get("/{session_id}", response_class=HTMLResponse)
async def log_form(
    session_id: int,
    request: Request,
    conn=Depends(get_db),
    athlete_id: int = Depends(get_current_athlete_id),
):
    from web.app import templates
    session = await _get_owned_session(conn, session_id, athlete_id)
    existing_log = await q.get_existing_log(conn, session_id)
    logged_exercises = await q.get_logged_exercises(conn, existing_log["id"]) if existing_log else []
    # Default the log date to the athlete's local today, not the server's (W-L5).
    today = today_in_tz(await get_athlete_timezone(conn, athlete_id))
    logger.info(f"Log form: session {session_id}, already_logged={existing_log is not None}")
    return templates.TemplateResponse(request, "log_session.html", {
        "request": request,
        "session": session,
        "existing_log": existing_log,
        "logged_exercises": logged_exercises,
        "log": existing_log,
        "log_id": existing_log["id"] if existing_log else None,
        "today": str(today),
    })


@router.post("/{session_id}", response_class=HTMLResponse)
@limiter.limit("30/minute")
async def submit_session_log(
    session_id: int,
    request: Request,
    conn=Depends(get_db),
    athlete_id: int = Depends(get_current_athlete_id),
):
    from web.app import templates
    form = await request.form()
    session = await q.get_session_with_exercises(conn, session_id)
    if not session or session["athlete_id"] != athlete_id:
        logger.warning(f"Log submit: session {session_id} not found or not owned by athlete {athlete_id}")
        raise HTTPException(status_code=404, detail="Session not found — if it was regenerated, open it again "
                                                    "from the program page")

    # Clamp the log date against the ATHLETE's local today, not the server's —
    # otherwise an athlete east of the server gets valid dates re-dated (WEB-M2).
    local_today = today_in_tz(await get_athlete_timezone(conn, athlete_id))

    existing = await q.get_existing_log(conn, session_id)
    if existing:
        log_id = existing["id"]
        await q.update_session_log(conn, log_id, text_fields(form), today=local_today)
        logger.info(f"Session {session_id} log updated (log_id={log_id})")
    else:
        # BUG-42: the regenerate deletes this row when its paid call returns; a
        # log saved meanwhile makes that delete fail and the result is lost.
        from web import jobs
        slot = await jobs.running_regeneration(athlete_id)
        if slot == {"program_id": session["program_id"], "week": session["week_number"], "day": session["day_number"]}:
            logger.info(f"Log of session {session_id} refused: it is being regenerated")
            raise HTTPException(status_code=409, detail="This session is being regenerated — when it finishes, open "
                                                        "the new version from the program page and log that")
        log_id = await q.create_session_log(conn, athlete_id, session_id, text_fields(form), today=local_today)
        logger.info(f"Session {session_id} logged for athlete {athlete_id} (log_id={log_id})")

    log = await q.get_existing_log(conn, session_id)
    logged_exercises = await q.get_logged_exercises(conn, log_id)
    return templates.TemplateResponse(request, "partials/exercise_log_section.html", {
        "request": request,
        "session": session,
        "log": log,
        "log_id": log_id,
        "logged_exercises": logged_exercises,
    })


@router.post("/{log_id}/exercise", response_class=HTMLResponse)
@limiter.limit("60/minute")
async def submit_exercise_log(
    log_id: int,
    request: Request,
    conn=Depends(get_db),
    athlete_id: int = Depends(get_current_athlete_id),
):
    from web.app import templates
    log = await _get_owned_log(conn, log_id, athlete_id)
    form = await request.form()
    tle_id = await q.create_exercise_log(conn, log_id, text_fields(form))
    exercise_name = form.get("exercise_name", "Exercise")
    weight_kg_raw = form.get("weight_kg", "")
    rpe = form.get("rpe", "")
    logger.info(f"Exercise logged: log_id={log_id}, tle_id={tle_id}, {exercise_name} {weight_kg_raw}kg RPE={rpe}")

    # Auto-promote new max if this is a max attempt exercise. Use the STORED
    # session_exercise_id — create_exercise_log validated it belongs to this
    # log's session, unlike the raw form value (WEB-L9). parse_float, not bare
    # float(): nan/inf is truthy and beats any stored max, poisoning
    # athlete_maxes — the exact harm WEB-L4 removed one layer down (audit2-M1).
    # The stored make rate (bounded) and the log's own date go along (BUG-12).
    try:
        tle = await q.get_exercise_log_entry(conn, tle_id, log_id)
        se_id = tle["session_exercise_id"] if tle else None
        weight_kg = parse_float(weight_kg_raw)
        if se_id and weight_kg:
            promoted = await q.maybe_promote_max(conn, athlete_id, se_id, weight_kg, _log_date(log),
                                                 make_rate=_stored_make_rate(tle))
            if promoted:
                logger.info(
                    f"New max auto-promoted: athlete={athlete_id}, "
                    f"{exercise_name} {weight_kg}kg"
                )
    except Exception as e:
        logger.warning(f"Max promotion check failed (non-fatal): {e}")

    session = await q.get_session_with_exercises(conn, log["session_id"])
    logged_exercises = await q.get_logged_exercises(conn, log_id)
    return templates.TemplateResponse(request, "partials/exercise_log_section.html", {
        "request": request,
        "session": session,
        "log": log,
        "log_id": log_id,
        "logged_exercises": logged_exercises,
    })


@router.delete("/{log_id}/exercise/{tle_id}", response_class=HTMLResponse)
@limiter.limit("60/minute")
async def delete_exercise_log(
    log_id: int,
    tle_id: int,
    request: Request,
    conn=Depends(get_db),
    athlete_id: int = Depends(get_current_athlete_id),
):
    from web.app import templates
    log = await _get_owned_log(conn, log_id, athlete_id)
    await q.delete_exercise_log(conn, tle_id, log_id)
    logger.info(f"Exercise deleted: tle_id={tle_id}, log_id={log_id}")
    session = await q.get_session_with_exercises(conn, log["session_id"])
    logged_exercises = await q.get_logged_exercises(conn, log_id)
    return templates.TemplateResponse(request, "partials/exercise_log_section.html", {
        "request": request,
        "session": session,
        "log": log,
        "log_id": log_id,
        "logged_exercises": logged_exercises,
    })


@router.post("/{log_id}/exercise/{tle_id}", response_class=HTMLResponse)
@limiter.limit("60/minute")
async def update_exercise_log(
    log_id: int,
    tle_id: int,
    request: Request,
    conn=Depends(get_db),
    athlete_id: int = Depends(get_current_athlete_id),
):
    from web.app import templates
    log = await _get_owned_log(conn, log_id, athlete_id)
    form = await request.form()
    await q.update_exercise_log(conn, tle_id, text_fields(form), log_id)
    logger.info(f"Exercise updated: tle_id={tle_id}, log_id={log_id}")

    # Auto-promote new max if this is a max attempt exercise. parse_float, not
    # bare float(): nan/inf must never reach athlete_maxes (audit2-M1).
    try:
        weight_kg = parse_float(form.get("weight_kg"))
        tle = await q.get_exercise_log_entry(conn, tle_id, log_id)
        if tle and tle["session_exercise_id"] and weight_kg:
            promoted = await q.maybe_promote_max(
                conn, athlete_id, tle["session_exercise_id"], weight_kg, _log_date(log),
                make_rate=_stored_make_rate(tle),
            )
            if promoted:
                logger.info(f"New max auto-promoted on edit: athlete={athlete_id}, {weight_kg}kg")
    except Exception as e:
        logger.warning(f"Max promotion check on edit failed (non-fatal): {e}")

    tle = await q.get_exercise_log_entry(conn, tle_id, log_id)
    return templates.TemplateResponse(request, "partials/exercise_log_entry.html", {
        "request": request,
        "tle": tle,
        "log_id": log_id,
        "session_id": log["session_id"],
    })
