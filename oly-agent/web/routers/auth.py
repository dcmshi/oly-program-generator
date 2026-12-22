# web/routers/auth.py
import asyncio
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from web.async_db import async_fetch_one, get_async_pool
from web.auth import verify_password
from web.deps import get_db, get_settings, limiter
from web.queries.setup import any_login_exists

logger = logging.getLogger(__name__)
router = APIRouter()

# Unknown usernames must burn the same bcrypt cost as a wrong password, or the
# ~100 ms difference is a username-existence oracle (WEB-L7). A constant, not
# hash_password(...) at import, which cost every process start 160 ms
# (PERF-10); its cost factor must equal hash_password's — a test pins that.
_TIMING_DUMMY_HASH = "$2b$12$1JeNj58Nu7RtxWnuIE.dsex3E5nAbEHtNrx0beSp1iKbh4B4BDRxG"


# Map ?error= codes to messages instead of reflecting arbitrary query text into
# the trusted login card (audit5 web-L8). Autoescaping already blocks XSS; this
# stops attacker-chosen copy from being painted inside a styled error box.
_LOGIN_ERROR_MESSAGES = {
    "session_expired": "Your session expired — please sign in again.",
    "logged_out": "You have been signed out.",
    "signup_closed": "New accounts are closed on this server. Ask its owner for one.",
}


async def _signup_open() -> bool:
    """Whether the login page offers "Create one": /setup's rule for a visitor
    (SEC-2). Queries only when ALLOW_SIGNUP=false, on its own connection, so
    the page itself needs no database."""
    if get_settings().allow_signup:
        return True
    try:
        async with get_async_pool().acquire() as conn:
            return not await any_login_exists(conn)
    except Exception as e:
        logger.warning(f"Could not check for a first account: {e}")
        return False


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    from web.app import templates
    code = request.query_params.get("error")
    return templates.TemplateResponse(request, "login.html", {
        "request": request,
        "error": _LOGIN_ERROR_MESSAGES.get(code or ""),
        "signup_open": await _signup_open(),
    })


@router.post("/login")
@limiter.limit("10/minute")
async def login_submit(
    request: Request,
    username: Annotated[str, Form(min_length=1, max_length=100)],
    password: Annotated[str, Form(min_length=1, max_length=200)],
    conn=Depends(get_db),
):
    from web.app import templates
    row = await async_fetch_one(
        conn,
        "SELECT id, name, password_hash, is_admin, exercise_preferences FROM athletes WHERE username = $1",
        username.strip(),
    )
    # bcrypt takes ~160 ms: off the event loop (PERF-10)
    valid = await asyncio.to_thread(verify_password, password, row["password_hash"] if row else _TIMING_DUMMY_HASH)
    if not valid or not row:
        logger.warning("Failed login attempt — invalid credentials")
        return templates.TemplateResponse(request,
            "login.html",
            {"request": request, "error": "Invalid username or password", "signup_open": await _signup_open()},
            status_code=401,
        )
    request.session.clear()   # a fresh login never inherits a previous user's state (COACH-2 acting)
    request.session["athlete_id"] = row["id"]
    request.session["athlete_name"] = row["name"]
    request.session["is_admin"] = bool(row["is_admin"])
    from web.units import unit_prefs  # UX-5: the login's display unit / bar
    unit, bar = unit_prefs(((row.get("exercise_preferences") if isinstance(row, dict) else None) or {}).get("prefs"))
    request.session["unit"], request.session["bar_kg"] = unit, bar
    logger.info(f"Login: athlete_id={row['id']} ({row['name']}) is_admin={row['is_admin']}")
    return RedirectResponse("/", status_code=303)


@router.post("/logout")
async def logout(request: Request):
    athlete_name = request.session.get("athlete_name", "unknown")
    request.session.clear()
    logger.info(f"Logout: {athlete_name}")
    return RedirectResponse("/login", status_code=303)
