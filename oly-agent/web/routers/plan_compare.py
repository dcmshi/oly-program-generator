# web/routers/plan_compare.py
"""Free looks at a plan before generating it: preview one, compare two
(FEAT-33), and the lift-emphasis hint of the coach form (FEAT-29).

Nothing here submits a job, calls a model or writes: the plans are computed in
a thread, in a READ ONLY transaction (`web.plan_compare`).
"""

import asyncio
import logging
from datetime import date

from coach import COACH_PHASES, INTENSITY_CAP_RANGE, SESSIONS_PER_WEEK_RANGE
from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from web.auth import get_current_athlete_id, get_form_athlete_id
from web.coach_form import parse_coach_form, profile_defaults
from web.deps import get_db, get_settings, limiter
from web.emphasis import suggest_emphasis
from web.formparse import text_fields
from web.plan_compare import MACROCYCLE_HINT, VOLUME_TABLE_LABELS, PlanOptions, compare, skeletons
from web.queries import dashboard as dq
from web.queries import profile as qprof

from shared.constants import BLOCK_WEEKS_MAX_BY_LEVEL, BLOCK_WEEKS_MIN, MACROCYCLE_WEEKS_MAX, MACROCYCLE_WEEKS_MIN
from shared.timeutil import today_in_tz

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/generate")

BLOCK_WEEKS = (BLOCK_WEEKS_MIN, max(BLOCK_WEEKS_MAX_BY_LEVEL.values()))


def _whole(raw: str | None, name: str, bounds: tuple[int, int], errors: list[str]) -> int | None:
    """A blank is None; anything but a whole number within bounds is an error."""
    text = (raw or "").strip().rstrip("%").strip()
    if not text:
        return None
    lo, hi = bounds
    if text.isascii() and text.isdigit() and lo <= int(text) <= hi:
        return int(text)
    errors.append(f"{name} must be a whole number between {lo} and {hi}.")
    return None


def _side(params, side: str, today: date) -> tuple[PlanOptions, list[str]]:
    """One plan's options from the compare form (`a_…` or `b_…` fields)."""
    errors: list[str] = []

    def value(name: str) -> str:
        return (params.get(f"{side}_{name}") or "").strip()

    coach: dict = {}
    phase, macro = value("phase"), value("macrocycle") == "on"
    if phase and phase not in COACH_PHASES:
        errors.append("Unknown phase.")
    elif phase and macro:
        errors.append("A macrocycle sets each block's phase. Leave the phase on auto.")
    elif phase:
        coach["phase"] = phase
    coach["sessions_per_week"] = _whole(value("sessions"), "Days a week", SESSIONS_PER_WEEK_RANGE, errors)
    coach["intensity_cap"] = _whole(value("cap"), "Intensity cap", INTENSITY_CAP_RANGE, errors)
    if raw := value("meet"):
        try:
            meet = date.fromisoformat(raw)
        except ValueError:
            errors.append("Meet date must be a date (YYYY-MM-DD).")
        else:
            if meet < today:
                errors.append("The meet date is in the past.")
            coach["competition_date"] = meet.isoformat()
    table = value("volume_table")
    if table and table not in VOLUME_TABLE_LABELS:
        errors.append("Unknown volume table.")
    return PlanOptions(weeks=_whole(value("weeks"), "Block length", BLOCK_WEEKS, errors), macrocycle=macro,
                       volume_table=table or None,
                       coach={k: v for k, v in coach.items() if v is not None} or None), errors


async def _plans(athlete_id: int, options: list[PlanOptions]) -> list[dict]:
    return await asyncio.to_thread(skeletons, get_settings().database_url, athlete_id, options)


@router.get("/compare", response_class=HTMLResponse)
@limiter.limit("20/minute")
async def compare_page(request: Request, conn=Depends(get_db), athlete_id: int = Depends(get_current_athlete_id)):
    """The form, and with its fields in the URL the two plans side by side."""
    from prefs import training_preferences
    from web.app import templates
    athlete = await qprof.get_athlete(conn, athlete_id) or {}
    goal = await qprof.get_active_goal(conn, athlete_id)
    today = today_in_tz(athlete.get("timezone"))
    profile = profile_defaults(athlete, goal)
    meet = profile["competition_date"]
    defaults = {"phase": "", "weeks": "", "sessions": profile["sessions_per_week"], "cap": "", "macrocycle": "",
                "volume_table": training_preferences(athlete)["volume_table"],
                "meet": meet.isoformat() if meet and meet >= today else ""}
    params = request.query_params
    asked = any(k.startswith(("a_", "b_")) for k in params)
    form = {s: {k: params.get(f"{s}_{k}", "") for k in defaults} if asked else defaults for s in ("a", "b")}
    errors: dict[str, list[str]] = {"a": [], "b": []}
    result = plans = None
    if asked:
        sides = {s: _side(params, s, today) for s in ("a", "b")}
        errors = {s: e for s, (_, e) in sides.items()}
        if not any(errors.values()):
            plans = await _plans(athlete_id, [sides["a"][0], sides["b"][0]])
            for s, p in zip(("a", "b"), plans, strict=True):
                if "error" in p:
                    errors[s] = [p["error"]]
            if not any(errors.values()):
                result = compare(*plans)
    return templates.TemplateResponse(request, "plan_compare.html", {
        "request": request, "form": form, "errors": errors, "result": result, "plans": plans,
        "phases": COACH_PHASES, "volume_tables": VOLUME_TABLE_LABELS, "macrocycle_hint": MACROCYCLE_HINT,
        "bounds_weeks": BLOCK_WEEKS, "bounds_sessions": SESSIONS_PER_WEEK_RANGE, "bounds_cap": INTENSITY_CAP_RANGE})


@router.post("/preview", response_class=HTMLResponse)
@limiter.limit("20/minute")
async def preview(request: Request, conn=Depends(get_db), athlete_id: int = Depends(get_form_athlete_id)):
    """The generate form's plan, shown on the page instead of generated."""
    from web.app import templates
    raw_form = await request.form()
    form = text_fields(raw_form)
    errors: list[str] = []
    macro = form.get("macrocycle") == "on"
    options = PlanOptions(
        weeks=_whole(form.get("weeks"), "Block length", BLOCK_WEEKS, errors), macrocycle=macro,
        macrocycle_weeks=_whole(form.get("macrocycle_weeks"), "Macrocycle length",
                                (MACROCYCLE_WEEKS_MIN, MACROCYCLE_WEEKS_MAX), errors) if macro else None)
    if form.get("coach_mode") == "on":
        athlete = await qprof.get_athlete(conn, athlete_id) or {}
        goal = await qprof.get_active_goal(conn, athlete_id)
        coach, coach_errors = parse_coach_form(raw_form, profile_defaults(athlete, goal),
                                               today_in_tz(athlete.get("timezone")))
        errors += coach_errors
        if coach and coach.get("phase") and macro:
            errors.append("A macrocycle sets each block's phase. Leave the coach phase on auto.")
        options = PlanOptions(options.weeks, macro, options.macrocycle_weeks, None, coach)
    plan_ = None
    if not errors:
        [plan_] = await _plans(athlete_id, [options])
        if "error" in plan_:
            errors.append(plan_["error"])
    # 200 with the reasons in it: htmx drops the body of a 4xx
    return templates.TemplateResponse(request, "partials/plan_preview.html",
                                      {"request": request, "errors": errors, "plan": plan_})


@router.get("/emphasis-hint", response_class=HTMLResponse)
async def emphasis_hint(request: Request, conn=Depends(get_db), athlete_id: int = Depends(get_current_athlete_id)):
    from web.app import templates
    ratios = await dq.get_lift_ratios(conn, athlete_id)
    return templates.TemplateResponse(request, "partials/emphasis_hint.html", {
        "request": request, "ratios": ratios, "suggestion": suggest_emphasis(ratios)})
