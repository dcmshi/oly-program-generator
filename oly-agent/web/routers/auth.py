# web/routers/auth.py
import asyncio
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from web import login_throttle
from web.async_db import async_fetch_one, get_async_pool
from web.auth import SESSION_VERSION_KEY, verify_password
from web.deps import get_db, get_settings, limiter
from web.queries.profile import end_sessions
from web.queries.setup import any_login_exists

from shared.constants import LOGIN_FAILURE_WINDOW_SECONDS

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
    "account_deleted": "Your account and its data have been deleted.",
    "signup_closed": "New accounts are closed on this server. Ask its owner for one.",
}


_THROTTLED_MESSAGE = ("Too many failed sign-ins for this username. "
                      f"Try again in {LOGIN_FAILURE_WINDOW_SECONDS // 60} minutes.")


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
    username = username.strip()
    if await login_throttle.is_throttled(username):
        logger.warning("Login refused — too many failures for one username")
        return templates.TemplateResponse(request,
            "login.html",
            {"request": request, "error": _THROTTLED_MESSAGE, "signup_open": await _signup_open()},
            status_code=429,
        )
    row = await async_fetch_one(
        conn,
        "SELECT id, name, password_hash, is_admin, session_version, exercise_preferences "
        "FROM athletes WHERE username = $1",
        username,
    )
    # bcrypt takes ~160 ms: off the event loop (PERF-10)
    valid = await asyncio.to_thread(verify_password, password, row["password_hash"] if row else _TIMING_DUMMY_HASH)
    if not valid or not row:
        logger.warning("Failed login attempt — invalid credentials")
        await login_throttle.record_failure(username)
        return templates.TemplateResponse(request,
            "login.html",
            {"request": request, "error": "Invalid username or password", "signup_open": await _signup_open()},
            status_code=401,
        )
    await login_throttle.clear_failures(username)
    request.session.clear()   # a fresh login never inherits a previous user's state (COACH-2 acting)
    request.session["athlete_id"] = row["id"]
    request.session["athlete_name"] = row["name"]
    request.session["is_admin"] = bool(row["is_admin"])
    request.session[SESSION_VERSION_KEY] = row["session_version"]
    from web.units import unit_prefs  # UX-5: the login's display unit / bar
    unit, bar = unit_prefs(((row.get("exercise_preferences") if isinstance(row, dict) else None) or {}).get("prefs"))
    request.session["unit"], request.session["bar_kg"] = unit, bar
    logger.info(f"Login: athlete_id={row['id']} ({row['name']}) is_admin={row['is_admin']}")
    return RedirectResponse("/", status_code=303)


@router.post("/logout")
async def logout(request: Request):
    """Ends every session of the account, not only this browser's (SEC-1). The
    session is cleared even when the database can't be reached; a session that
    was already revoked ends nothing."""
    athlete_name = request.session.get("athlete_name", "unknown")
    account_id = request.session.get("athlete_id")
    if account_id:
        try:
            async with get_async_pool().acquire() as conn:
                await end_sessions(conn, int(account_id), int(request.session.get(SESSION_VERSION_KEY) or 0))
        except Exception as e:
            logger.error(f"Logout of account {account_id}: its other sessions could not be ended: {e}")
    request.session.clear()
    logger.info(f"Logout: {athlete_name}")
    return RedirectResponse("/login", status_code=303)
