# web/routers/generate.py
import html
import logging

from coach import COACH_NOTE_MAX_CHARS, COACH_PHASES, INTENSITY_CAP_RANGE, SESSIONS_PER_WEEK_RANGE
from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, Response
from web import jobs
from web.async_db import async_fetch_all
from web.auth import get_account_id, get_current_athlete_id, get_form_athlete_id
from web.coach_form import parse_coach_form, profile_defaults
from web.coach_presets import preset_context
from web.deps import get_db, limiter
from web.formparse import text_fields
from web.queries import profile as qprof
from web.queries import program as qp

from shared.constants import BLOCK_WEEKS_MAX_BY_LEVEL, BLOCK_WEEKS_MIN, MACROCYCLE_WEEKS_MAX, MACROCYCLE_WEEKS_MIN
from shared.timeutil import today_in_tz

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/generate")


@router.get("", response_class=HTMLResponse)
async def generate_page(
    request: Request,
    conn=Depends(get_db),
    athlete_id: int = Depends(get_current_athlete_id),
    account_id: int = Depends(get_account_id),
    preset_id: str = "",
):
    from web.app import templates
    programs = await qp.get_all_programs(conn, athlete_id)
    last = programs[0] if programs else None
    # Pick up a job that is still running from an earlier visit, so leaving the
    # page and coming back resumes polling instead of showing nothing.
    inflight = await jobs.get_inflight_job_id(athlete_id)
    # The guard is shared with FEAT-1's session regenerate: show that job as one (BUG-48)
    regen = await jobs.running_regeneration(athlete_id) if inflight else None
    macro = await qp.get_macrocycle_view(conn, athlete_id)
    athlete = await qprof.get_athlete(conn, athlete_id)
    goal = await qprof.get_active_goal(conn, athlete_id)
    exercise_names = [r["name"] for r in await async_fetch_all(conn, "SELECT name FROM exercises ORDER BY name")]
    return templates.TemplateResponse(request, "generate.html", {
        "request": request, "last_program": last, "macro": macro,
        "macro_min": MACROCYCLE_WEEKS_MIN, "macro_max": MACROCYCLE_WEEKS_MAX,
        "job_id": inflight,
        "job": {"status": "running", "regen": regen} if inflight else None,
        "last_stats": await qp.generation_stats(conn, athlete_id),     # UX-32: what the last one took
        # COACH-1: the coach form, pre-filled from the profile
        "coach": profile_defaults(athlete, goal), "coach_phases": COACH_PHASES,
        "coach_spw_range": SESSIONS_PER_WEEK_RANGE, "coach_note_max": COACH_NOTE_MAX_CHARS,
        "coach_cap_range": INTENSITY_CAP_RANGE,
        "exercise_names": exercise_names,
        # FEAT-21: the saved briefs; a chosen one replaces the `coach` pre-fill above
        **await preset_context(conn, account_id, preset_id, profile_defaults(athlete, goal),
                               today_in_tz((athlete or {}).get("timezone"))),
    })


@router.post("/run", response_class=HTMLResponse)
@limiter.limit("2/minute")
async def run_generation(
    request: Request,
    conn=Depends(get_db),
    athlete_id: int = Depends(get_form_athlete_id),
    account_id: int = Depends(get_account_id),
):
    from web.app import templates
    raw_form = await request.form()
    form = text_fields(raw_form)
    dry_run = form.get("dry_run") == "on"
    duration_weeks = None
    raw_weeks = (form.get("weeks") or "").strip()
    if raw_weeks:
        try:
            duration_weeks = int(raw_weeks)
        except ValueError:
            return HTMLResponse('<div class="text-red-700 text-sm">Block length must be a whole number of weeks.</div>', status_code=422)
        if not BLOCK_WEEKS_MIN <= duration_weeks <= max(BLOCK_WEEKS_MAX_BY_LEVEL.values()):
            return HTMLResponse(
                f'<div class="text-red-700 text-sm">Block length must be between {BLOCK_WEEKS_MIN} and '
                f'{max(BLOCK_WEEKS_MAX_BY_LEVEL.values())} weeks.</div>', status_code=422)
    macrocycle = None
    if (form.get("macrocycle_id") or "").strip():
        try:
            macrocycle = {"id": int(form["macrocycle_id"])}
        except ValueError:
            return HTMLResponse('<div class="text-red-700 text-sm">Unknown macrocycle.</div>', status_code=422)
        # BUG-9: the page offers the next block only when every earlier one is
        # completed or abandoned (`can_generate`); a direct POST is held to it too
        view = await qp.get_macrocycle_view(conn, athlete_id, macrocycle["id"])
        if view is None:
            return HTMLResponse('<div class="text-red-700 text-sm">Unknown macrocycle.</div>', status_code=422)
        if not view["can_generate"]:
            return HTMLResponse('<div class="text-amber-700 text-sm">The next block can be generated when the '
                                'current block is completed.</div>', status_code=409)
    elif form.get("macrocycle") == "on":
        macrocycle = {"new": True, "weeks": None}
        raw_total = (form.get("macrocycle_weeks") or "").strip()
        if raw_total:
            try:
                macrocycle["weeks"] = int(raw_total)
            except ValueError:
                return HTMLResponse('<div class="text-red-700 text-sm">Macrocycle length must be a whole '
                                    'number of weeks.</div>', status_code=422)
            if not MACROCYCLE_WEEKS_MIN <= macrocycle["weeks"] <= MACROCYCLE_WEEKS_MAX:
                return HTMLResponse(
                    f'<div class="text-red-700 text-sm">Macrocycle length must be between {MACROCYCLE_WEEKS_MIN} '
                    f'and {MACROCYCLE_WEEKS_MAX} weeks.</div>', status_code=422)
    coach = None
    if form.get("coach_mode") == "on":
        athlete = await qprof.get_athlete(conn, athlete_id)
        goal = await qprof.get_active_goal(conn, athlete_id)
        coach, errors = parse_coach_form(raw_form, profile_defaults(athlete, goal),
                                         today_in_tz((athlete or {}).get("timezone")))
        if errors:
            return HTMLResponse('<div class="text-red-700 text-sm">' + " ".join(map(html.escape, errors))
                                + "</div>", status_code=422)
        if coach and coach.get("phase") and macrocycle is not None:
            return HTMLResponse('<div class="text-red-700 text-sm">A macrocycle sets each block\'s phase — '
                                "leave the coach phase on auto.</div>", status_code=422)
    request_id = getattr(request.state, "request_id", "-")
    if not dry_run:                      # FEAT-40; a dry run plans only and pays for nothing
        await jobs.require_budget(conn, account_id)
    try:
        job_id = await jobs.submit_generation(athlete_id, dry_run=dry_run, request_id=request_id,
                                              duration_weeks=duration_weeks, macrocycle=macrocycle, coach=coach,
                                              account_id=account_id)
    except jobs.GenerationInFlightError:
        logger.info(f"Generation rejected — already in flight for athlete {athlete_id}")
        return HTMLResponse(
            '<div class="text-amber-700 text-sm">A program generation is already '
            "running for your account — wait for it to finish before starting "
            "another.</div>",
            status_code=409,
        )
    logger.info(f"Generation submitted: job_id={job_id}, athlete={athlete_id}, dry_run={dry_run}, "
                f"macrocycle={macrocycle}, coach={coach}")
    return templates.TemplateResponse(request, "partials/generate_result.html", {
        "request": request, "job_id": job_id, "job": {"status": "running"},
    })


@router.get("/pill", response_class=HTMLResponse)
async def generation_pill(
    request: Request,
    conn=Depends(get_db),
    athlete_id: int = Depends(get_current_athlete_id),
):
    """UX-21: the nav's job pill, asked for once per page load. 204 with no job in
    flight (htmx swaps nothing, so nothing polls); else it polls the status route."""
    job_id = await jobs.get_inflight_job_id(athlete_id)
    if not job_id:
        return Response(status_code=204)
    return await generation_status(job_id, request, conn=conn, athlete_id=athlete_id, pill=True)


@router.get("/status/{job_id}", response_class=HTMLResponse)
async def generation_status(
    job_id: str,
    request: Request,
    conn=Depends(get_db),
    athlete_id: int = Depends(get_current_athlete_id),
    pill: bool = False,
):
    from web.app import templates

    from shared.constants import STOPPED_DRAFT_LOOKBACK_MINUTES
    job = await jobs.get_job_status(job_id, athlete_id)
    # UX-2: a run stopped by the cost limit (or anything but a clean finish)
    # still returns its draft, and a failed job can leave one — say so and link
    # it, instead of a green "generated" or a dead-end error.
    if job.get("regen"):
        pass     # one session's regenerate: no draft, progress or stop reason to look up (BUG-48)
    elif job["status"] == "done" and job.get("program_id"):
        program = await qp.get_program_head(conn, job["program_id"])
        if program and program["athlete_id"] == athlete_id and (reason := qp.stopped_reason(program)):
            job = {**job, "status": "stopped", "reason": reason}
        if not pill:
            job = {**job, "stats": await qp.generation_stats(conn, athlete_id, int(job["program_id"]))}     # UX-32
    elif job["status"] == "running":
        # UX-1: sessions land in the DB as they finish — show the count and spend
        progress = await jobs.get_progress(job.get("job_id") or job_id)      # the worker's report (PERF-17)
        if progress is None:
            progress = await qp.generation_progress(conn, athlete_id, STOPPED_DRAFT_LOOKBACK_MINUTES)
        if progress:
            job = {**job, "progress": progress}
    elif job["status"] == "failed" and job.get("error") != "Job not found":
        draft = await qp.latest_stopped_draft(conn, athlete_id, STOPPED_DRAFT_LOOKBACK_MINUTES)
        if draft:
            job = {**job, "program_id": draft["id"], "reason": qp.stopped_reason(draft)}
    return templates.TemplateResponse(request, "partials/job_pill.html" if pill else "partials/generate_result.html", {
        # a continued run (GEN-4) is polled on its new job from here on
        "request": request, "job_id": job.get("job_id") or job_id, "job": job,
    })
