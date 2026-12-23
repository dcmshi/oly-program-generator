# web/routers/log_session.py
"""The training-log page (UX-17).

`GET /log/{session_id}` shows the whole prescription. Each row, and each extra
exercise, is saved through `POST /log/session/{session_id}/exercise`, which
creates the training log on the first save and answers with that row alone, so
nothing half-typed elsewhere on the page is lost. "Finish session" posts the
RPE and wellness fields to `POST /log/{session_id}`.

`POST /log/{log_id}/exercise` and a `POST /log/{session_id}` without `finish`
are what the page before UX-17 sent; they still answer an open tab with the
exercise area it swaps in.
"""

import logging
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from web.auth import get_current_athlete_id
from web.deps import get_db, limiter
from web.formparse import parse_int, text_fields
from web.queries import log_session as q
from web.queries.dashboard import get_athlete_timezone
from web.queries.share import session_sources
from web.set_log import MAX_SET_ROWS, LogEntryError, entered_sets, entered_video_url
from web.units import display_unit_var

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
        raise HTTPException(status_code=404, detail="Session not found — if it was regenerated, open it again "
                                                    "from the program page")
    return session


async def _get_owned_log(conn, log_id: int, athlete_id: int) -> dict:
    log = await q.get_log_by_id(conn, log_id)
    if not log or log["athlete_id"] != athlete_id:
        logger.warning(f"Log {log_id} not found or not owned by athlete {athlete_id}")
        raise HTTPException(status_code=404, detail="Log not found")
    return log


async def _refuse_while_regenerating(session: dict, athlete_id: int) -> None:
    """BUG-42: the regenerate deletes this session's row when its paid call
    returns; a first log saved meanwhile makes that delete fail and the result
    is lost."""
    from web import jobs
    slot = await jobs.running_regeneration(athlete_id)
    if slot == {"program_id": session["program_id"], "week": session["week_number"], "day": session["day_number"]}:
        logger.info(f"Log of session {session['id']} refused: it is being regenerated")
        raise HTTPException(status_code=409, detail="This session is being regenerated — when it finishes, open "
                                                    "the new version from the program page and log that")


async def _check_max(conn, athlete_id: int, log: dict, tle: dict | None) -> q.MaxAttempt | None:
    """Promote a logged max attempt, and say what happened (UX-31).

    Works from the STORED entry: its session_exercise_id was checked against
    this log's session (WEB-L9), and its weight is finite and already in kg, so
    neither nan (audit2-M1) nor a pounds value reaches athlete_maxes. The make
    rate and the log's own date go along (BUG-12). Never fails the save."""
    try:
        if not tle or not tle["session_exercise_id"] or not tle["weight_kg"]:
            return None
        attempt = await q.maybe_promote_max(conn, athlete_id, tle["session_exercise_id"], float(tle["weight_kg"]),
                                            _log_date(log), make_rate=_stored_make_rate(tle))
        if attempt:
            logger.info(f"Max attempt: athlete={athlete_id}, {tle['exercise_name']} {tle['weight_kg']}kg, "
                        f"promoted={attempt.promoted}")
        return attempt
    except Exception as e:
        logger.warning(f"Max promotion check failed (non-fatal): {e}")
        return None


def _check_entry(form: dict[str, str]) -> None:
    """422 with the reason, before anything is written, for sets or a video link
    that can't be stored as typed (FEAT-9 / FEAT-16). The form stays as it was."""
    try:
        entered_sets(form, form.get("exercise_name"))
        entered_video_url(form)
    except LogEntryError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e


def _makes_dropped(form: dict[str, str], tle: dict | None) -> bool:
    """The form stated its makes, and they couldn't be stored (more makes than
    attempts). Logged set by set, the "made __ of __" pair isn't read."""
    return bool(form.get("makes")) and not form.get("by_set") and _stored_make_rate(tle) is None


def _context(request: Request, session: dict | None, log: dict | None, logged: list[dict]) -> dict:
    """What every log template reads."""
    unit = display_unit_var.get()
    return {
        "request": request,
        "session": session,
        "session_id": session["id"] if session else None,
        "log": log,
        "log_id": log["id"] if log else None,
        "view": q.log_view(session, logged, unit),
        "bodyweight": q.shown_bodyweight(log, unit),
        "sources": {},          # `_sources`, on the answers that draw rows still to log
    }


async def _sources(conn, session: dict | None) -> dict:
    """The sources the session's rationales cite, for the "Why" of the rows
    still to log (UX-27). Not looked up when there is no rationale to show."""
    if not session or not any(e.get("selection_rationale") for e in session["exercises"]):
        return {}
    return await session_sources(conn, session["program_id"], session["week_number"], session["day_number"])


def _swap(request: Request, main: str, context: dict, **extra):
    """An HTMX answer: the partial that replaces the target, plus the status
    line and progress count out of band. `focus` is the id of the element that
    takes the keyboard focus the swap would otherwise drop (UX-54)."""
    from web.app import templates
    return templates.TemplateResponse(request, "partials/log_response.html",
                                      {**context, "main": f"partials/{main}.html", **extra})


def _row_swap(request: Request, context: dict, row_id: int, **extra):
    row = next(r for r in context["view"]["rows"] if r["id"] == row_id)
    return _swap(request, "log_row", context, row=row, focus=f"ex-{row_id}", **extra)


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
        **_context(request, session, existing_log, logged_exercises), "today": str(today),
        "max_set_rows": MAX_SET_ROWS, "sources": await _sources(conn, session)})


@router.post("/session/{session_id}/exercise", response_class=HTMLResponse)
@limiter.limit("60/minute")
async def log_session_exercise(
    session_id: int,
    request: Request,
    conn=Depends(get_db),
    athlete_id: int = Depends(get_current_athlete_id),
):
    """Save one exercise of a session, creating its training log if this is the
    first. `session_exercise_id` names a prescribed row; without it the form is
    an extra. `as_prescribed` takes the numbers from the row itself."""
    session = await _get_owned_session(conn, session_id, athlete_id)
    form = text_fields(await request.form())
    se_id = parse_int(form.get("session_exercise_id"))
    ex = next((e for e in session["exercises"] if e["id"] == se_id), None)
    shown_name = form.get("exercise_name")
    if se_id is not None and (ex is None or (shown_name and shown_name != ex["exercise_name"])):
        # swapped (FEAT-1) since the page was opened: the tap was for another lift
        raise HTTPException(status_code=409, detail="This exercise changed since you opened the page — reload it")
    if not form.get("as_prescribed"):
        _check_entry(form)

    log = await q.get_existing_log(conn, session_id)
    if not log:
        await _refuse_while_regenerating(session, athlete_id)
    today = today_in_tz(await get_athlete_timezone(conn, athlete_id))
    log = await q.ensure_session_log(conn, athlete_id, session_id, today)

    logged = await q.get_logged_exercises(conn, log["id"])
    if ex and any(t["session_exercise_id"] == ex["id"] for t in logged):
        # a double tap, or a second tab: keep what is stored
        return _row_swap(request, _context(request, session, log, logged), ex["id"],
                         notice=f"{ex['exercise_name']} was already logged — edit the entry to change it.")

    if ex:
        weight, rpe = ex.get("absolute_weight_kg"), ex.get("rpe_target")
        if form.get("as_prescribed"):
            form = q.prescribed_form(ex)
        form = {**form, "session_exercise_id": str(ex["id"]), "exercise_name": ex["exercise_name"],
                "prescribed_weight_kg": str(weight or ""), "prescribed_rpe": str(rpe or "")}
    tle_id = await q.create_exercise_log(conn, log["id"], form)
    logger.info(f"Exercise logged: session={session_id}, log_id={log['id']}, tle_id={tle_id}, "
                f"{form.get('exercise_name')}")
    tle = await q.get_exercise_log_entry(conn, tle_id, log["id"])
    attempt = await _check_max(conn, athlete_id, log, tle)

    logged = await q.get_logged_exercises(conn, log["id"])
    context = _context(request, session, log, logged)
    said = {"attempt": attempt, "makes_dropped": _makes_dropped(form, tle),
            "notice": f"{tle['exercise_name'] if tle else 'Exercise'} logged."}
    if ex:
        return _row_swap(request, context, ex["id"], **said)
    return _swap(request, "log_extras", context, focus="extra-exercises", **said)


@router.post("/{session_id}", response_class=HTMLResponse)
@limiter.limit("30/minute")
async def submit_session_log(
    session_id: int,
    request: Request,
    conn=Depends(get_db),
    athlete_id: int = Depends(get_current_athlete_id),
):
    session = await _get_owned_session(conn, session_id, athlete_id)
    form = text_fields(await request.form())

    # Clamp the log date against the ATHLETE's local today, not the server's —
    # otherwise an athlete east of the server gets valid dates re-dated (WEB-M2).
    local_today = today_in_tz(await get_athlete_timezone(conn, athlete_id))

    existing = await q.get_existing_log(conn, session_id)
    if existing:
        await q.update_session_log(conn, existing["id"], form, today=local_today)
        logger.info(f"Session {session_id} log updated (log_id={existing['id']})")
    else:
        await _refuse_while_regenerating(session, athlete_id)
        log_id = await q.create_session_log(conn, athlete_id, session_id, form, today=local_today)
        logger.info(f"Session {session_id} logged for athlete {athlete_id} (log_id={log_id})")

    log = await q.get_existing_log(conn, session_id)
    logged = await q.get_logged_exercises(conn, log["id"]) if log else []
    context = _context(request, session, log, logged)
    if form.get("finish"):
        left = len(context["view"]["rows"]) - context["view"]["done"]
        notice = "Session saved." + (f" {left} prescribed exercise{'s' if left != 1 else ''} not logged." if left else "")
        return _swap(request, "log_finish", context, today=str(local_today), focus="finish-session", notice=notice)
    context["sources"] = await _sources(conn, session)
    return _swap(request, "exercise_log_section", context)


@router.post("/{log_id}/exercise", response_class=HTMLResponse)
@limiter.limit("60/minute")
async def submit_exercise_log(
    log_id: int,
    request: Request,
    conn=Depends(get_db),
    athlete_id: int = Depends(get_current_athlete_id),
):
    """Add an exercise to an existing log: tabs from before UX-17, and a log
    whose program was deleted (it has no session to post to)."""
    log = await _get_owned_log(conn, log_id, athlete_id)
    form = text_fields(await request.form())
    _check_entry(form)
    tle_id = await q.create_exercise_log(conn, log_id, form)
    tle = await q.get_exercise_log_entry(conn, tle_id, log_id)
    logger.info(f"Exercise logged: log_id={log_id}, tle_id={tle_id}, {form.get('exercise_name', 'Exercise')}")
    attempt = await _check_max(conn, athlete_id, log, tle)

    session = await q.get_session_with_exercises(conn, log["session_id"])
    logged = await q.get_logged_exercises(conn, log_id)
    return _swap(request, "exercise_log_section", {**_context(request, session, log, logged),
                                                   "sources": await _sources(conn, session)},
                 attempt=attempt, focus="extra-exercises", notice="Exercise logged.", makes_dropped=_makes_dropped(form, tle))


@router.delete("/{log_id}/exercise/{tle_id}", response_class=HTMLResponse)
@limiter.limit("60/minute")
async def delete_exercise_log(
    log_id: int,
    tle_id: int,
    request: Request,
    row: int | None = None,
    conn=Depends(get_db),
    athlete_id: int = Depends(get_current_athlete_id),
):
    """Remove an entry. `row` is the prescribed row it sat in, which takes the
    focus back; the whole area is the answer."""
    log = await _get_owned_log(conn, log_id, athlete_id)
    log_removed = await q.delete_exercise_log(conn, tle_id, log_id)
    logger.info(f"Exercise deleted: tle_id={tle_id}, log_id={log_id}, empty log removed={bool(log_removed)}")
    session = await q.get_session_with_exercises(conn, log["session_id"])
    logged = await q.get_logged_exercises(conn, log_id)
    return _swap(request, "exercise_log_section", {**_context(request, session, None if log_removed else log, logged),
                                                   "sources": await _sources(conn, session)},
                 focus=f"ex-{row}" if row else "extra-exercises", notice="Entry removed.")


@router.post("/{log_id}/exercise/{tle_id}", response_class=HTMLResponse)
@limiter.limit("60/minute")
async def update_exercise_log(
    log_id: int,
    tle_id: int,
    request: Request,
    conn=Depends(get_db),
    athlete_id: int = Depends(get_current_athlete_id),
):
    log = await _get_owned_log(conn, log_id, athlete_id)
    form = text_fields(await request.form())
    _check_entry(form)
    await q.update_exercise_log(conn, tle_id, form, log_id)
    logger.info(f"Exercise updated: tle_id={tle_id}, log_id={log_id}")

    tle = await q.get_exercise_log_entry(conn, tle_id, log_id)
    if not tle:
        raise HTTPException(status_code=404, detail="That entry was removed — reload the page")
    attempt = await _check_max(conn, athlete_id, log, tle)
    context = {"request": request, "tle": q.entry_view(tle, display_unit_var.get()),
               "log_id": log_id, "session_id": log["session_id"]}
    return _swap(request, "exercise_log_entry", context, attempt=attempt, focus=f"tle-{tle_id}",
                 notice=f"{tle['exercise_name']} updated.", makes_dropped=_makes_dropped(form, tle))
