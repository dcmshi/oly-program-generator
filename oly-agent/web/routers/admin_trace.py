# web/routers/admin_trace.py
"""The generation trace of one program (FEAT-36). Admins only: the prompts hold
athlete data."""

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from web.auth import require_admin
from web.deps import get_db
from web.queries import trace as qtrace

router = APIRouter(prefix="/admin/trace", tags=["admin"], dependencies=[Depends(require_admin)])


@router.get("/{program_id}", response_class=HTMLResponse)
async def trace_page(request: Request, program_id: int, conn=Depends(get_db)):
    from web.app import templates
    program = await qtrace.get_trace_program(conn, program_id)
    if program is None:
        raise HTTPException(status_code=404, detail=f"Program #{program_id} doesn't exist.")
    attempts = await qtrace.get_trace_attempts(conn, program_id)
    return templates.TemplateResponse(request, "admin_trace.html", {
        "request": request, "program": program,
        "runs": qtrace.build_runs(program["trace"], attempts),
        "sessions": qtrace.group_sessions(attempts),
        "totals": qtrace.totals(program["trace"], attempts),
    })


@router.get("/{program_id}/attempt/{attempt_id}", response_class=HTMLResponse)
async def attempt_detail(request: Request, program_id: int, attempt_id: int, conn=Depends(get_db)):
    """HTMX: one attempt's prompt, retrieval set and reply, loaded when asked for."""
    from web.app import templates
    detail = await qtrace.get_attempt_detail(conn, program_id, attempt_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="That attempt doesn't exist.")
    return templates.TemplateResponse(request, "admin_trace_attempt.html", {"request": request, "attempt": detail})
