# web/routers/labels.py
"""FEAT-6: grade two programs side by side (coach labels for AGENT-0c).

The pair's sides are shuffled on every load — position bias is the first
thing a pairwise grade has to control for — and the grade is stored against
the lower program id as A (`coach_rubric.canonical_pair`). Programs are the
current athlete's (a coach coaching someone grades theirs); the label belongs
to the login (`get_account_id`).
"""

import logging
import random
from typing import Annotated

from coach_rubric import COACH_RUBRIC, COACH_RUBRIC_KEYS, canonical_pair
from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from web.auth import get_account_id, get_current_athlete_id
from web.deps import get_db, limiter
from web.queries import labels as q

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/labels")

NOTE_MAX_CHARS = 2000


@router.get("", response_class=HTMLResponse)
async def labels_page(
    request: Request,
    x: Annotated[int | None, Query()] = None,
    y: Annotated[int | None, Query()] = None,
    saved: Annotated[int, Query()] = 0,
    conn=Depends(get_db),
    athlete_id: int = Depends(get_current_athlete_id),
    account_id: int = Depends(get_account_id),
):
    from web.app import templates
    if not await q.table_ready(conn):
        return templates.TemplateResponse(request, "labels.html", {
            "request": request, "needs_migration": True, "programs": [], "rubric": COACH_RUBRIC})
    programs = await q.labelable_programs(conn, athlete_id)
    ctx: dict = {"request": request, "programs": programs, "rubric": COACH_RUBRIC, "saved": bool(saved),
                 "recent": await q.recent_labels(conn, account_id, athlete_id),
                 "sel_x": x if x is not None else (programs[0]["id"] if programs else None),
                 "sel_y": y if y is not None else (programs[1]["id"] if len(programs) > 1 else None)}
    if x is not None and y is not None:
        by_id = {p["id"]: p for p in programs}
        if x == y or x not in by_id or y not in by_id:
            ctx["error"] = "Pick two different programs of this athlete."
        else:
            left, right = (x, y) if random.random() < 0.5 else (y, x)
            a, b = sorted((x, y))
            previous = await q.get_label(conn, account_id, a, b)
            ctx.update(left=by_id[left], right=by_id[right],
                       left_view=await q.program_view(conn, left), right_view=await q.program_view(conn, right),
                       previous=previous)
    return templates.TemplateResponse(request, "labels.html", ctx)


@router.post("", response_class=HTMLResponse)
@limiter.limit("30/minute")
async def save_label(
    request: Request,
    left_id: Annotated[int, Form()],
    right_id: Annotated[int, Form()],
    overall: Annotated[str, Form()],
    note: Annotated[str, Form(max_length=NOTE_MAX_CHARS)] = "",
    conn=Depends(get_db),
    athlete_id: int = Depends(get_current_athlete_id),
    account_id: int = Depends(get_account_id),
):
    if not await q.table_ready(conn):
        raise HTTPException(status_code=503, detail="Coach labels need migration 0024 (make migrate)")
    form = await request.form()
    owned = {p["id"] for p in await q.labelable_programs(conn, athlete_id)}
    if left_id not in owned or right_id not in owned:
        raise HTTPException(status_code=404, detail="Program not found")
    choices = {k: str(form.get(f"crit_{k}") or "tie") for k in COACH_RUBRIC_KEYS}
    try:
        a, b, criteria, a_left = canonical_pair(left_id, right_id, {**choices, "overall": overall})
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    preferred = criteria.pop("overall")
    await q.save_label(conn, account_id, a, b, preferred, criteria, note.strip() or None, a_left)
    logger.info(f"Coach label: account {account_id}, programs {a} vs {b} → {preferred}")
    return RedirectResponse("/labels?saved=1", status_code=303)
