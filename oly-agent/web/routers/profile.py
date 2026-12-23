# web/routers/profile.py
"""Profile and account settings routes."""
import asyncio
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from web.async_db import async_fetch_one
from web.auth import (
    ACTING_ID_KEY,
    ACTING_NAME_KEY,
    SESSION_VERSION_KEY,
    get_account_id,
    get_current_athlete_id,
    get_form_athlete_id,
    hash_password,
    password_too_long,
    verify_password,
)
from web.deps import get_db, limiter
from web.formparse import text_fields
from web.options import (
    EQUIPMENT_OPTIONS,
    FAULT_OPTIONS,
    STRENGTH_LIMITER_OPTIONS,
    athlete_field_errors,
    keep_known,
    parse_list_text,
)
from web.queries import profile as q
from web.training_days import training_weekdays
from web.units import unit_prefs

from shared.constants import DELOAD_EVERY_WEEKS_OPTIONS, TRAINING_PREFERENCE_DEFAULTS, TRAINING_PREFERENCE_OPTIONS

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/profile")

# ?error= codes, never raw query text (like login's). They belong to the
# Security section, which the template shows under `security_error` (BUG-47).
_SECURITY_ERROR_MESSAGES = {
    "own_account": "Switch back to your own account to change login details.",
    "own_account_data": "Switch back to your own account to download its data or delete it.",
}


@router.get("", response_class=HTMLResponse)
async def profile_page(
    request: Request,
    conn=Depends(get_db),
    athlete_id: int = Depends(get_current_athlete_id),
):
    from web.app import templates
    athlete = await q.get_athlete(conn, athlete_id)
    goal = await q.get_active_goal(conn, athlete_id)
    error = _SECURITY_ERROR_MESSAGES.get(request.query_params.get("error") or "")
    return templates.TemplateResponse(request, "profile.html", {
        "request": request,
        "athlete": athlete,
        "goal": goal,
        "success": request.query_params.get("success"),
        "error": error,
        "security_error": bool(error),
    })


@router.post("/update", response_class=HTMLResponse)
@limiter.limit("20/minute")
async def update_profile(
    request: Request,
    conn=Depends(get_db),
    athlete_id: int = Depends(get_form_athlete_id),
    name: Annotated[str, Form(min_length=1, max_length=200)] = "",
    email: Annotated[str, Form(max_length=200)] = "",
    level: Annotated[str, Form()] = "intermediate",
    biological_sex: Annotated[str, Form()] = "",
    date_of_birth: Annotated[str, Form()] = "",
    bodyweight_kg: Annotated[str, Form()] = "",
    height_cm: Annotated[str, Form()] = "",
    weight_class: Annotated[str, Form()] = "",
    training_age_years: Annotated[str, Form()] = "",
    sessions_per_week: Annotated[str, Form()] = "",
    session_duration_minutes: Annotated[str, Form()] = "",
    injuries: Annotated[str, Form(max_length=1000)] = "",
    notes: Annotated[str, Form(max_length=2000)] = "",
    lift_emphasis: Annotated[str, Form()] = "balanced",
    competition_experience: Annotated[str, Form()] = "none",
    timezone: Annotated[str, Form(max_length=64)] = "UTC",
):
    from web.app import templates
    # Collect checkbox lists
    form = await request.form()
    fields = text_fields(form)
    # Filtered against the canonical vocabularies like setup: an unknown fault
    # slug silently stopped matching retrieval (BUG-22)
    available_equipment = keep_known(form.getlist("available_equipment"), EQUIPMENT_OPTIONS)
    technical_faults = keep_known(form.getlist("technical_faults"), FAULT_OPTIONS)
    strength_limiters = keep_known(form.getlist("strength_limiters"), STRENGTH_LIMITER_OPTIONS)
    deload_raw = fields.get("pref_deload_every_weeks", "")

    data = {
        "name": name.strip(),
        "email": email.strip(),
        "level": level,
        "biological_sex": biological_sex,
        "date_of_birth": date_of_birth or None,
        "bodyweight_kg": bodyweight_kg,
        "height_cm": height_cm,
        "weight_class": weight_class,
        "training_age_years": training_age_years,
        "sessions_per_week": sessions_per_week,
        "session_duration_minutes": session_duration_minutes,
        "available_equipment": available_equipment,
        "technical_faults": technical_faults,
        "injuries": parse_list_text(injuries) or None,
        "notes": notes.strip() or None,
        "lift_emphasis": lift_emphasis or "balanced",
        "strength_limiters": strength_limiters,
        "competition_experience": competition_experience or "none",
        "olympic_lifting_experience": form.get("olympic_lifting_experience") == "on",
        "timezone": timezone.strip() or "UTC",
        # PLAN-2 training preferences → exercise_preferences["prefs"]; out-of-vocabulary
        # values fall back to the default rather than 500 (the JSONB has no CHECK).
        "prefs": {
            **{k: (fields.get(f"pref_{k}") if fields.get(f"pref_{k}") in opts else TRAINING_PREFERENCE_DEFAULTS[k])
               for k, opts in TRAINING_PREFERENCE_OPTIONS.items()},
            "deload_every_weeks": (int(deload_raw)
                                   if deload_raw.isdigit() and int(deload_raw) in DELOAD_EVERY_WEEKS_OPTIONS else None),
            "training_weekdays": training_weekdays(form.getlist("pref_training_weekdays")),     # UX-25, display only
            # UX-5: display only (web/units.py); the planner reads the four keys above
            **dict(zip(("display_unit", "bar_kg"), unit_prefs({
                "display_unit": fields.get("pref_display_unit"),
                "bar_kg": int(b) if (b := str(fields.get("pref_bar_kg") or "")).isdigit() else None,
            }), strict=True)),
        },
    }

    # DB enum columns — an out-of-vocabulary value 500s at asyncpg (audit5-L7).
    # Sex vocabulary lives in web/options.py so setup validates the same set.
    from web.options import VALID_SEXES
    _VALID_LEVELS = {"beginner", "intermediate", "advanced", "elite"}
    _VALID_SEX = VALID_SEXES | {""}

    error = None
    if not data["name"]:
        error = "Name is required."
    elif level not in _VALID_LEVELS:
        error = "Please select a valid training level."
    elif (biological_sex or "") not in _VALID_SEX:
        error = "Please select a valid biological sex."
    elif field_errors := athlete_field_errors(data):
        error = field_errors[0]           # shared with setup (BUG-22)
    else:
        # shared with setup (web/options.py) — WEB-L1
        from web.options import timezone_error
        error = timezone_error(data["timezone"])

    if error:
        athlete = await q.get_athlete(conn, athlete_id)
        goal = await q.get_active_goal(conn, athlete_id)
        # Echo the SUBMITTED values into the re-render — re-fetching from the
        # DB silently discarded every other edit on the form (audit2-L4;
        # setup already preserves input this way). date_of_birth must be a
        # date object: the template calls .isoformat() on it, and the raw form
        # string 500'd the re-render (audit3-H1).
        from web.queries.profile import _date as _parse_date
        athlete = {
            **dict(athlete or {}),
            **data,
            "date_of_birth": _parse_date(data.get("date_of_birth")),
            "exercise_preferences": {**((athlete or {}).get("exercise_preferences") or {}), "prefs": data["prefs"]},
        }
        return templates.TemplateResponse(request, "profile.html", {
            "request": request,
            "athlete": athlete,
            "goal": goal,
            "error": error,
            "profile_error": True,
        }, status_code=422)

    await q.update_profile(conn, athlete_id, data)

    # Refresh the name the nav shows — the coached athlete's while coaching (COACH-2)
    request.session[ACTING_NAME_KEY if request.session.get(ACTING_ID_KEY) else "athlete_name"] = data["name"]
    if not request.session.get(ACTING_ID_KEY):
        # UX-5: the viewer's own units — a coach editing an athlete keeps theirs
        request.session["unit"] = data["prefs"]["display_unit"]
        request.session["bar_kg"] = data["prefs"]["bar_kg"]
    logger.info(f"Profile updated: athlete_id={athlete_id}")
    return RedirectResponse("/profile?success=profile", status_code=303)


@router.post("/password", response_class=HTMLResponse)
@limiter.limit("10/minute")
async def update_password(
    request: Request,
    conn=Depends(get_db),
    athlete_id: int = Depends(get_account_id),        # the login's own password, never a coached athlete's
    current_password: Annotated[str, Form(min_length=1, max_length=200)] = "",
    new_password: Annotated[str, Form(min_length=8, max_length=200)] = "",
    confirm_password: Annotated[str, Form(min_length=1, max_length=200)] = "",
):
    if request.session.get(ACTING_ID_KEY):
        return RedirectResponse("/profile?error=own_account", status_code=303)
    from web.app import templates

    athlete = await q.get_athlete(conn, athlete_id)
    goal = await q.get_active_goal(conn, athlete_id)

    def _err(msg):
        return templates.TemplateResponse(request, "profile.html", {
            "request": request,
            "athlete": athlete,
            "goal": goal,
            "error": msg,
            "security_error": True,
        }, status_code=422)

    row = await async_fetch_one(conn, "SELECT password_hash FROM athletes WHERE id = $1", athlete_id)
    if not row or not await asyncio.to_thread(verify_password, current_password, row["password_hash"]):
        return _err("Current password is incorrect.")

    if new_password != confirm_password:
        return _err("New passwords do not match.")

    if len(new_password) < 8:
        return _err("New password must be at least 8 characters.")

    if password_too_long(new_password):
        return _err("New password must be at most 72 bytes (bcrypt limit).")

    # every other device is signed out; this one takes the new version (SEC-1)
    request.session[SESSION_VERSION_KEY] = await q.update_password(
        conn, athlete_id, await asyncio.to_thread(hash_password, new_password))
    logger.info(f"Password changed: athlete_id={athlete_id}")
    return RedirectResponse("/profile?success=password", status_code=303)


@router.post("/username", response_class=HTMLResponse)
@limiter.limit("10/minute")
async def update_username(
    request: Request,
    conn=Depends(get_db),
    athlete_id: int = Depends(get_account_id),        # the login's own username, never a coached athlete's
    new_username: Annotated[str, Form(min_length=3, max_length=100)] = "",
    confirm_password_u: Annotated[str, Form(min_length=1, max_length=200)] = "",
):
    if request.session.get(ACTING_ID_KEY):
        return RedirectResponse("/profile?error=own_account", status_code=303)
    from web.app import templates

    athlete = await q.get_athlete(conn, athlete_id)
    goal = await q.get_active_goal(conn, athlete_id)

    def _err(msg):
        return templates.TemplateResponse(request, "profile.html", {
            "request": request,
            "athlete": athlete,
            "goal": goal,
            "error": msg,
            "security_error": True,
        }, status_code=422)

    new_username = new_username.strip()
    if not new_username:
        return _err("Username cannot be empty.")

    row = await async_fetch_one(conn, "SELECT password_hash FROM athletes WHERE id = $1", athlete_id)
    if not row or not await asyncio.to_thread(verify_password, confirm_password_u, row["password_hash"]):
        return _err("Password is incorrect.")

    try:
        await q.update_username(conn, athlete_id, new_username)
    except ValueError as exc:
        return _err(str(exc))

    logger.info(f"Username changed: athlete_id={athlete_id} -> '{new_username}'")
    return RedirectResponse("/profile?success=username", status_code=303)


@router.post("/goals", response_class=HTMLResponse)
@limiter.limit("20/minute")
async def update_goals(
    request: Request,
    conn=Depends(get_db),
    athlete_id: int = Depends(get_form_athlete_id),
    goal: Annotated[str, Form()] = "general_strength",
    competition_date: Annotated[str, Form()] = "",
    competition_name: Annotated[str, Form(max_length=200)] = "",
    target_snatch_kg: Annotated[str, Form()] = "",
    target_cj_kg: Annotated[str, Form()] = "",
    target_total_kg: Annotated[str, Form()] = "",
    goal_notes: Annotated[str, Form(max_length=500)] = "",
):
    # `goal` lands in the goal_type enum column — an out-of-vocabulary value is
    # an asyncpg InvalidTextRepresentation → unhandled 500 (WEB-L10).
    from web.options import VALID_GOALS
    if goal not in VALID_GOALS:
        from web.app import templates
        athlete = await q.get_athlete(conn, athlete_id)
        current = await q.get_active_goal(conn, athlete_id)
        return templates.TemplateResponse(request, "profile.html", {
            "request": request,
            "athlete": athlete,
            "goal": current,
            "error": "Please select a valid training goal.",
            "goal_error": True,
        }, status_code=422)

    await q.upsert_goal(conn, athlete_id, {
        "goal": goal,
        "competition_date": competition_date or None,
        "competition_name": competition_name.strip() or None,
        "target_snatch_kg": target_snatch_kg or None,
        "target_cj_kg": target_cj_kg or None,
        "target_total_kg": target_total_kg or None,
        "notes": goal_notes.strip() or None,
    })
    logger.info(f"Goals updated: athlete_id={athlete_id}, goal={goal}")
    return RedirectResponse("/profile?success=goals", status_code=303)
