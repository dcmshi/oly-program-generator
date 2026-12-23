# web/routers/admin_eval.py
"""The eval dashboard (FEAT-37) — admin accounts only."""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from web.auth import require_admin
from web.deps import get_db
from web.queries import eval_runs

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])


@router.get("/eval", response_class=HTMLResponse)
async def eval_page(request: Request, conn=Depends(get_db)):
    from web.app import templates
    data = await eval_runs.dashboard(conn, eval_runs.load_baseline())
    return templates.TemplateResponse(request, "admin_eval.html", {"request": request, **data})
