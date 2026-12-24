# web/routers/history.py
"""Exercise history view."""

import logging

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse
from web.auth import get_current_athlete_id
from web.deps import get_db
from web.queries import max_history
from web.queries.history import compute_history_summary, get_exercise_history, list_logged_exercises

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/history")


def _safe_back(url: str) -> str:
    """Return url only if it is a safe relative path, else fall back to /.

    Rejects protocol-relative forms: browsers treat //host and /\\host as
    absolute URLs, so a plain leading-slash check is an open redirect (WEB-M4).
    Also rejects control characters: browsers strip TAB/LF/CR before URL
    parsing, so '/\\t/evil.com' becomes '//evil.com' client-side (audit2-M2).
    """
    if (
        url.startswith("/")
        and not url.startswith(("//", "/\\"))
        and "://" not in url
        and not any(c in url for c in "\t\n\r\x00")
    ):
        return url
    return "/"


@router.get("", response_class=HTMLResponse)
async def exercise_history(
    request: Request,
    exercise: str = Query(default="", max_length=200),
    back: str = Query(default="/"),
    conn=Depends(get_db),
    athlete_id: int = Depends(get_current_athlete_id),
):
    from web.app import templates

    if not exercise:     # UX-23: the nav's History opens the list of logged exercises
        return templates.TemplateResponse(request, "history_index.html", {
            "request": request, "exercises": await list_logged_exercises(conn, athlete_id),
            "timeline": await max_history.load_timeline(conn, athlete_id)})

    rows = await get_exercise_history(conn, athlete_id, exercise)
    summary = compute_history_summary(rows)
    logger.info(f"History: athlete={athlete_id}, exercise={exercise!r}, rows={len(rows)}")

    return templates.TemplateResponse(request, "history.html", {
        "request":  request,
        "exercise": exercise,
        "rows":     rows,
        "summary":  summary,
        "back":     _safe_back(back),
    })
