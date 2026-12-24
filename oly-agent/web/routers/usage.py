# web/routers/usage.py
"""What an account spent on AI calls, and its monthly budget (FEAT-40).

/usage is the logged-in account's own page (`get_account_id`: a coach sees what
they started, whoever it was for). /admin/usage covers every account and sets
the budgets that `web.jobs.require_budget` enforces.
"""

import logging
import math
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from web.auth import ACTING_ID_KEY, get_account_id, require_admin
from web.deps import get_db, limiter
from web.queries import usage as q

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/usage")
admin_router = APIRouter(prefix="/admin/usage", tags=["admin"], dependencies=[Depends(require_admin)])

MONTHLY_BUDGET_MAX_USD = 10_000
ADMIN_DAYS = 30

ROLE_LABELS = {"generation": "Session generation", "explain": "Program rationale", "embed": "Knowledge search",
               "rerank": "Search reranking"}

_MESSAGES = {"budget_saved": "Budget saved."}      # by ?msg= / ?error= code, never the query text (SEC-4)
_ERRORS = {
    "bad_budget": f"A budget is a dollar amount from 0 to {MONTHLY_BUDGET_MAX_USD:,}, or blank for no cap.",
    "no_account": "No such account.",
}


@router.get("", response_class=HTMLResponse)
async def usage_page(request: Request, conn=Depends(get_db), account_id: int = Depends(get_account_id)):
    from web.app import templates
    account = await q.get_budget(conn, account_id) or {}
    tz = account.get("timezone")
    since = q.month_start(tz)
    spent = await q.spent_since(conn, account_id, since)
    budget = account.get("monthly_budget_usd")
    budget = None if budget is None else float(budget)
    return templates.TemplateResponse(request, "usage.html", {
        "request": request, "since": since, "spent": spent, "budget": budget,
        "pct": None if budget is None else min(100, int(100 * spent / budget)) if budget else 100,
        "reached": budget is not None and spent >= budget,
        "programs": await q.spend_by_program(conn, account_id, since),
        "roles": await q.spend_by_role(conn, account_id, since),
        "months": await q.spend_by_month(conn, account_id, tz),
        "role_labels": ROLE_LABELS,
        # /program/{id} opens only for the athlete being worked on
        "viewing_id": request.session.get(ACTING_ID_KEY) or account_id,
    })


@admin_router.get("", response_class=HTMLResponse)
async def admin_usage(request: Request, conn=Depends(get_db)):
    from web.app import templates
    today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    since = today - timedelta(days=ADMIN_DAYS - 1)
    rows = await q.spend_by_role_and_model(conn, since)
    return templates.TemplateResponse(request, "admin_usage.html", {
        "request": request, "days_shown": ADMIN_DAYS, "rows": rows,
        "total": sum(float(r["usd"]) for r in rows),
        "days": await q.spend_by_day(conn, since),
        "accounts": await q.list_accounts(conn),
        "role_labels": ROLE_LABELS, "budget_max": MONTHLY_BUDGET_MAX_USD,
        "msg": _MESSAGES.get(request.query_params.get("msg") or ""),
        "error": _ERRORS.get(request.query_params.get("error") or ""),
    })


def _parse_budget(text: str) -> float | None:
    """Dollars to the cent; None for blank. ValueError for anything else."""
    text = text.strip().removeprefix("$")
    if not text:
        return None
    value = float(text)
    if not math.isfinite(value) or not 0 <= value <= MONTHLY_BUDGET_MAX_USD:
        raise ValueError(text)
    return round(value, 2)


@admin_router.post("/{account_id}/budget", response_class=HTMLResponse)
@limiter.limit("30/minute")
async def set_budget(
    account_id: int,
    request: Request,
    budget_usd: Annotated[str, Form(max_length=20)] = "",
    conn=Depends(get_db),
):
    try:
        budget = _parse_budget(budget_usd)
    except ValueError:
        return RedirectResponse("/admin/usage?error=bad_budget", status_code=303)
    if not await q.set_budget(conn, account_id, budget):
        return RedirectResponse("/admin/usage?error=no_account", status_code=303)
    logger.info(f"Monthly budget of account {account_id} set to {budget}")
    return RedirectResponse("/admin/usage?msg=budget_saved", status_code=303)
