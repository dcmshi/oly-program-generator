# web/routers/account.py
"""Delete my account (FEAT-17).

Acts on the login (`get_account_id`), never on a coached athlete: refused while
acting as one, like the password and username routes. The download beside it is
`/export/account.json` (routers/export.py).
"""

import asyncio
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from web import jobs
from web.auth import ACTING_ID_KEY, SessionEnded, get_account_id, verify_password
from web.deps import get_db, limiter
from web.queries import account as q

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/account")


def _going(summary: dict) -> str:
    """The coached athletes deleted with the account, as the form carries them back."""
    return ",".join(str(i) for i in sorted(a["id"] for a in summary["athletes"]))


def _page(request: Request, login: dict, summary: dict, *, blocked: str = "", error: str = "", status: int = 200):
    from web.app import templates
    return templates.TemplateResponse(request, "account_delete.html", {
        "request": request, "username": login["username"], "summary": summary, "going": _going(summary),
        "blocked": blocked, "error": error}, status_code=status)


async def _login(conn, account_id: int) -> dict:
    login = await q.get_login(conn, account_id)
    if login is None:            # deleted in another tab since the session was checked
        raise SessionEnded()
    return login


async def _blocked(conn, account_id: int, summary: dict) -> str:
    """Why the account can't be deleted right now, or ""."""
    if await q.is_last_admin(conn, account_id):
        return ("You are the only administrator who can sign in. Make another account an administrator first, "
                "or nobody could manage this server.")
    if await jobs.generation_running(account_id):
        return "A program is being generated for you. Wait for it to finish, then delete your account."
    for a in summary["athletes"]:
        if await jobs.generation_running(a["id"]):
            return f"A program is being generated for {a['name']}. Wait for it to finish, then delete your account."
    return ""


@router.get("/delete", response_class=HTMLResponse)
async def delete_page(request: Request, conn=Depends(get_db), account_id: int = Depends(get_account_id)):
    if request.session.get(ACTING_ID_KEY):
        return RedirectResponse("/profile?error=own_account_data", status_code=303)
    login = await _login(conn, account_id)
    summary = await q.deletion_summary(conn, account_id)
    return _page(request, login, summary, blocked=await _blocked(conn, account_id, summary))


@router.post("/delete", response_class=HTMLResponse)
@limiter.limit("5/minute")
async def delete_account(
    request: Request,
    conn=Depends(get_db),
    account_id: int = Depends(get_account_id),
    password: Annotated[str, Form(max_length=200)] = "",
    confirm_username: Annotated[str, Form(max_length=100)] = "",
    going: Annotated[str, Form(max_length=20_000)] = "",
):
    if request.session.get(ACTING_ID_KEY):
        return RedirectResponse("/profile?error=own_account_data", status_code=303)
    login = await _login(conn, account_id)
    if not await asyncio.to_thread(verify_password, password, login["password_hash"]):
        return _page(request, login, await q.deletion_summary(conn, account_id),
                     error="Password is incorrect. Nothing was deleted.", status=422)
    await q.lock_account(conn, account_id)
    summary = await q.deletion_summary(conn, account_id)
    if confirm_username.strip() != login["username"]:
        return _page(request, login, summary, status=422,
                     error="The username you typed doesn't match yours. Nothing was deleted.")
    if blocked := await _blocked(conn, account_id, summary):
        return _page(request, login, summary, blocked=blocked, status=409)
    if going != _going(summary):
        # only the people named on the page that was confirmed are ever deleted
        return _page(request, login, summary, status=409,
                     error="The athletes you coach changed since you opened this page, so nothing was deleted. "
                           "Check the list again.")
    ids = [account_id, *(a["id"] for a in summary["athletes"])]
    await q.delete_athletes(conn, ids)
    # every other session of the account ends too: its row is gone (web.auth.session_account)
    request.session.clear()
    logger.info(f"Account {account_id} deleted, with coach-created athletes {ids[1:]}")
    return RedirectResponse("/login?error=account_deleted", status_code=303)
