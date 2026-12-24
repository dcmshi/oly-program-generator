# web/auth.py
"""Password hashing and auth dependency for multi-athlete session auth."""

import bcrypt
from fastapi import Depends, HTTPException, Request
from web.async_db import async_fetch_one
from web.deps import get_db

# bcrypt 5.x raises ValueError above 72 bytes instead of silently truncating,
# so unchecked long passwords 500 at login/setup/password-change (WEB-M7).
_BCRYPT_MAX_BYTES = 72


def password_too_long(password: str) -> bool:
    """True when the password exceeds bcrypt's 72-byte input limit.

    Byte length, not character count — multibyte characters (e.g. emoji,
    CJK) hit the limit well before 72 characters.
    """
    return len(password.encode("utf-8")) > _BCRYPT_MAX_BYTES


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(plain: str, hashed: str) -> bool:
    if password_too_long(plain):
        return False  # no stored hash can match — fail closed instead of raising
    return bcrypt.checkpw(plain.encode(), hashed.encode())


# COACH-2: a coach works on one linked athlete at a time. The session keeps the
# logged-in account in "athlete_id" and the athlete being coached here.
ACTING_ID_KEY = "acting_athlete_id"
ACTING_NAME_KEY = "acting_athlete_name"


# SEC-1: `athletes.session_version` at login. A password change or a logout
# raises the stored one, which ends every session that carries a lower one.
SESSION_VERSION_KEY = "session_version"


class SessionEnded(HTTPException):
    """The session was revoked (or its account is gone): back to the login page."""

    def __init__(self) -> None:
        super().__init__(status_code=401, detail="Your session has ended — please sign in again.")


async def load_account(conn, account_id: int) -> dict | None:
    return await async_fetch_one(
        conn, "SELECT session_version, is_admin FROM athletes WHERE id = $1", account_id)


async def session_account(request: Request, conn) -> dict | None:
    """{"id", "is_admin"} of the logged-in account, read from the database, or
    None with nobody logged in, a revoked session or a deleted account (SEC-1).

    A cookie from before session versions existed counts as 0, the column's
    default. Only a lower version is refused: the cookie is signed, so a higher
    one can only be this browser's own password change, whose response goes out
    just before its transaction commits."""
    account_id = request.session.get("athlete_id")
    if not account_id:
        return None
    row = await load_account(conn, int(account_id))
    if row is None or int(request.session.get(SESSION_VERSION_KEY) or 0) < row["session_version"]:
        return None
    # the templates show the Jobs link from the session's copy
    request.session["is_admin"] = bool(row["is_admin"])
    return {"id": int(account_id), "is_admin": bool(row["is_admin"])}


async def get_account(request: Request, conn=Depends(get_db)) -> dict:
    """FastAPI dependency behind every other one here: `session_account`, or
    the login page. FastAPI runs it once per request, so the check costs one
    primary-key lookup however many of them a route uses.

    AuthMiddleware already redirects requests without a session, so the 401 is
    a safety net for any route that bypasses the middleware."""
    if not request.session.get("athlete_id"):
        raise HTTPException(status_code=401, detail="Not authenticated")
    account = await session_account(request, conn)
    if account is None:
        request.session.clear()
        raise SessionEnded()
    return account


def get_account_id(account: dict = Depends(get_account)) -> int:
    """FastAPI dependency: the logged-in account — for what belongs to the
    login itself (password, username, coach links), never the coached athlete."""
    return account["id"]


def require_admin(account: dict = Depends(get_account)) -> None:
    """FastAPI dependency: admins only, by the database's `is_admin` — clearing
    it takes effect on the next request, not when the cookie expires (SEC-1)."""
    if not account["is_admin"]:
        raise HTTPException(status_code=403, detail="Admin access required")


class WrongAthlete(HTTPException):
    """409 for a write meant for an athlete the request no longer resolves to
    (BUG-41): saving it would put one athlete's data on another, or start a
    paid generation for them. HTMX goes to /coach, which shows the message for
    `code`; a plain form post gets the styled 409 page. Raised as a subclass."""

    code = ""
    message = ""

    def __init__(self) -> None:
        super().__init__(status_code=409, detail=self.message,
                         headers={"HX-Redirect": f"/coach?error={self.code}"})


class CoachAccessEnded(WrongAthlete):
    """The coach link behind the session's acting athlete is gone."""
    code = "access_ended"
    message = "You no longer coach that athlete, so nothing was saved. You're back on your own account."


class FormForAnotherAthlete(WrongAthlete):
    """The form names another athlete than the session now works on: the coach
    switched, or someone else logged in, in another tab since it was opened."""
    code = "other_athlete"
    message = ("This form was opened for another athlete, so nothing was saved. "
               "Check whose account you're on, then open the page again.")


def stop_acting(session) -> None:
    session.pop(ACTING_ID_KEY, None)
    session.pop(ACTING_NAME_KEY, None)


async def get_current_athlete_id(request: Request, conn=Depends(get_db),
                                 account: int = Depends(get_account_id)) -> int:
    """FastAPI dependency: the athlete whose data the request reads and writes —
    the coached athlete while a coach is acting as one (COACH-2), else the
    logged-in account. The link is re-checked on every request, so a revoked
    link (or a deleted athlete) drops the coach back to their own account at
    once rather than at the next login. A page view just shows their own data;
    any other method is refused with 409 instead of writing to it (BUG-41)."""
    acting = request.session.get(ACTING_ID_KEY)
    if not acting or int(acting) == account:
        return account
    from web.queries.coach import is_linked
    if await is_linked(conn, account, int(acting)):
        return int(acting)
    stop_acting(request.session)
    if request.method not in ("GET", "HEAD"):
        raise CoachAccessEnded()
    return account


# The hidden input partials/athlete_field.html puts in a form.
FORM_ATHLETE_FIELD = "form_athlete_id"


async def get_form_athlete_id(request: Request, athlete_id: int = Depends(get_current_athlete_id)) -> int:
    """`get_current_athlete_id` for a write whose URL names no program, session
    or log — nothing else ties the form to an athlete, so it carries the id it
    was rendered for and a mismatch is refused (BUG-41).

    A form without the field is accepted: only a page loaded before the field
    existed or a non-browser client sends none, and neither is a stale tab from
    another athlete. A test checks that every such form has it. Anything else
    that isn't this athlete's id, blank included, is refused."""
    sent = (await request.form()).get(FORM_ATHLETE_FIELD)
    if sent is not None and sent != str(athlete_id):
        raise FormForAnotherAthlete()
    return athlete_id
