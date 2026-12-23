# web/routers/setup.py
import asyncio
import logging
from typing import Any

from asyncpg import UniqueViolationError
from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from web.auth import hash_password, password_too_long, session_account
from web.deps import get_db, get_settings, limiter
from web.formparse import text_fields
from web.queries import setup as q
from web.units import entered_kg

from shared.constants import LB_PER_KG

logger = logging.getLogger(__name__)
router = APIRouter()

# Canonical vocabularies live in web/options.py (WEB-M3) — re-exported here
# because retrieve.py's fault mapping and existing tests reference this module.
from web.options import (  # noqa: F401  (re-export)
    EQUIPMENT_OPTIONS,
    FAULT_OPTIONS,
    FIELD_BOUNDS,
    MAX_EMAIL_CHARS,
    MAX_EXERCISES,
    MAX_KG,
    STRENGTH_LIMITER_OPTIONS,
    VALID_GOALS,
    VALID_SEXES,
    athlete_field_errors,
    keep_known,
    parse_list_text,
    timezone_error,
)


def _template_ctx(request, errors=None, form=None):
    return {
        "request": request,
        "errors": errors or [],                        # [(field, message)], in form order
        "field_errors": dict(reversed(errors or [])),  # the first message of each field
        "form": form or {},
        "max_kg": MAX_KG,
        "equipment_options": EQUIPMENT_OPTIONS,
        "fault_options": FAULT_OPTIONS,
        "max_exercises": MAX_EXERCISES,
    }


async def _signup_closed(request: Request, conn) -> bool:
    """SEC-2: True when ALLOW_SIGNUP=false keeps this request out of /setup.
    Two ways stay open whatever the setting: the first account on a new
    install, and an admin adding one while logged in — by the database, not
    the cookie (SEC-1)."""
    if get_settings().allow_signup:
        return False
    account = await session_account(request, conn)
    if account and account["is_admin"]:
        return False
    return await q.any_login_exists(conn)


def _closed_response() -> RedirectResponse:
    return RedirectResponse("/login?error=signup_closed", status_code=303)


def _max_field(exercise_name: str) -> str:
    return f"max_{exercise_name.lower().replace(' ', '_').replace('&', 'and')}"


@router.get("/setup", response_class=HTMLResponse)
async def setup_page(request: Request, conn=Depends(get_db)):
    from web.app import templates
    if await _signup_closed(request, conn):
        return _closed_response()
    return templates.TemplateResponse(request, "setup.html", _template_ctx(request))


@router.post("/setup", response_class=HTMLResponse)
@limiter.limit("10/minute")
async def setup_submit(
    request: Request,
    # Committed before the response goes out: the redirect's page looks the new
    # account up (SEC-1) and would send its owner to the login page
    conn=Depends(get_db, scope="function"),
):
    from web.app import templates
    from web.formparse import parse_float
    if await _signup_closed(request, conn):
        return _closed_response()
    raw_form = await request.form()
    form = text_fields(raw_form)

    errors: list[tuple[str, str]] = []             # (field, message): shown at the top and beside the field (UX-44)

    def fail(field: str, message: str) -> None:
        errors.append((field, message))

    # ── Account validation ────────────────────────────────────
    username = form.get("username", "").strip()
    password = form.get("password", "")
    confirm  = form.get("confirm_password", "")

    if not username:
        fail("username", "Username is required.")
    elif len(username) > 100:
        fail("username", "Username must be 100 characters or fewer.")
    elif await q.username_taken(conn, username):
        fail("username", f"Username '{username}' is already taken.")

    if not password:
        fail("password", "Password is required.")
    elif len(password) < 8:
        fail("password", "Password must be at least 8 characters.")
    elif password_too_long(password):
        fail("password", "Password must be at most 72 bytes (bcrypt limit).")
    elif password != confirm:
        fail("confirm_password", "Passwords do not match.")

    # ── Profile validation ────────────────────────────────────
    name  = form.get("name", "").strip()
    level = form.get("level", "").strip()

    if not name:
        fail("name", "Name is required.")
    elif len(name) > 200:
        fail("name", "Name must be 200 characters or fewer.")

    if len(form.get("email", "").strip()) > MAX_EMAIL_CHARS:      # VARCHAR(300), a 500 past it (BUG-50)
        fail("email", f"Email must be {MAX_EMAIL_CHARS} characters or fewer.")

    if level not in ("beginner", "intermediate", "advanced", "elite"):
        fail("level", "Please select a training level.")

    # Both land in enum columns — a crafted value is an asyncpg
    # InvalidTextRepresentation → unhandled 500 rather than a message (WEB-L10).
    sex = form.get("biological_sex", "").strip()
    if sex and sex not in VALID_SEXES:
        fail("biological_sex", "Please select a valid biological sex.")

    goal_choice = form.get("goal_type", "").strip()
    if goal_choice and goal_choice not in VALID_GOALS:
        fail("goal_type", "Please select a valid training goal.")

    # Dates the athlete's age and every "today" — validated like profile's
    # (DOG-2k: setup used to leave it at the column default)
    timezone = form.get("timezone", "").strip() or "UTC"
    tz_error = timezone_error(timezone)
    if tz_error:
        fail("timezone", tz_error)

    # BUG-22; one field at a time, so each message knows its field
    for field in ("lift_emphasis", "competition_experience", "weight_class", "training_age_years"):
        for message in athlete_field_errors({field: form.get(field)}):
            fail(field, message)

    # UX-45: every weight on the form is in the one unit it asks for; stored in kg
    unit = "lb" if form.get("weight_unit") == "lb" else "kg"

    def limit(kg: float) -> str:
        return f"{kg:g} kg" if unit == "kg" else f"{kg * LB_PER_KG:.0f} lb"

    # The maxes form's own limit: every program's kg loads come from these (BUG-50)
    maxes: list[tuple[str, float]] = []
    for exercise_name in MAX_EXERCISES:
        raw_max = form.get(_max_field(exercise_name), "").strip()
        weight = entered_kg(parse_float(raw_max), unit)     # finite + bounded (WEB-L4)
        if weight and 0 < weight <= MAX_KG:
            maxes.append((exercise_name, weight))
        elif weight or (raw_max and weight is None):
            fail(_max_field(exercise_name), f"{exercise_name} max must be a weight up to {limit(MAX_KG)}.")

    bodyweight = entered_kg(parse_float(form.get("bodyweight_kg")), unit)
    bw = FIELD_BOUNDS["bodyweight_kg"]
    if bodyweight is not None and not bw["min"] <= bodyweight <= bw["max"]:
        fail("bodyweight_kg", f"Bodyweight must be between {limit(bw['min'])} and {limit(bw['max'])}.")
    targets: dict[str, float | None] = {}
    for field, lift in (("target_snatch_kg", "snatch"), ("target_cj_kg", "clean & jerk")):
        targets[field] = target = entered_kg(parse_float(form.get(field)), unit)
        if target is not None and not 0 < target <= MAX_KG:
            fail(field, f"Target {lift} must be a weight up to {limit(MAX_KG)}.")

    def _rerender():
        # Multi-select fields collapse to their last value in text_fields();
        # the template needs the full list to re-check every selected box, and
        # calling .getlist on the plain dict crashed the re-render (WEB-H2).
        rerender: dict[str, Any] = {
            **form,
            **{field: raw_form.getlist(field)
               for field in ("available_equipment", "technical_faults", "strength_limiters")},
        }
        return templates.TemplateResponse(request,
            "setup.html", _template_ctx(request, errors, rerender), status_code=422
        )

    if errors:
        return _rerender()

    # ── Collect equipment + faults ────────────────────────────
    # Multi-value fields, matching profile (FE-M7). Still filtered against the
    # canonical vocabularies: these land in text[] columns, and a fault slug
    # outside FAULT_OPTIONS silently stops matching retrieve.py's fault mapping.
    equipment = keep_known(raw_form.getlist("available_equipment"), EQUIPMENT_OPTIONS)
    faults    = keep_known(raw_form.getlist("technical_faults"), FAULT_OPTIONS)
    limiters  = keep_known(raw_form.getlist("strength_limiters"), STRENGTH_LIMITER_OPTIONS)

    athlete_data = {
        "name": name,
        "email": form.get("email", "").strip() or None,
        "level": level,
        "biological_sex": form.get("biological_sex") or None,
        "bodyweight_kg": bodyweight,
        "height_cm": form.get("height_cm"),
        "date_of_birth": form.get("date_of_birth") or None,
        "weight_class": form.get("weight_class", "").strip() or None,
        "training_age_years": form.get("training_age_years"),
        "sessions_per_week": form.get("sessions_per_week") or "4",
        "session_duration_minutes": form.get("session_duration_minutes") or "90",
        "available_equipment": equipment,
        "injuries": parse_list_text(form.get("injuries", "")) or None,
        "technical_faults": faults,
        "username": username,
        "notes": form.get("notes", "").strip() or None,
        "lift_emphasis": form.get("lift_emphasis") or "balanced",
        "strength_limiters": limiters,
        "competition_experience": form.get("competition_experience") or "none",
        "olympic_lifting_experience": form.get("olympic_lifting_experience") == "on",
        "timezone": timezone,
    }

    password_hash = await asyncio.to_thread(hash_password, password)     # ~160 ms of bcrypt (PERF-10)
    try:
        athlete_id = await q.create_athlete(conn, athlete_data, password_hash)
    except UniqueViolationError:
        # Taken between the check above and this INSERT (BUG-51). `username` is the
        # table's only UNIQUE column. The transaction is aborted; nothing below runs.
        fail("username", f"Username '{username}' is already taken.")
        return _rerender()

    # ── Maxes ─────────────────────────────────────────────────
    from shared.timeutil import today_in_tz
    await q.create_maxes(conn, athlete_id, maxes, today=today_in_tz(timezone))

    # ── Goal ──────────────────────────────────────────────────
    goal_type = form.get("goal_type", "").strip()
    if goal_type:
        await q.create_goal(
            conn,
            athlete_id,
            goal_type,
            competition_date=form.get("competition_date"),
            **targets,
        )

    logger.info(f"New athlete created: id={athlete_id}, username={username}, level={level}")

    # Start a fresh session, as login does: an admin (or a coach acting for an
    # athlete) who creates an account while logged in otherwise handed the new
    # account is_admin / the acting keys (BUG-22).
    request.session.clear()
    request.session["athlete_id"] = athlete_id
    request.session["athlete_name"] = name
    return RedirectResponse("/", status_code=303)
