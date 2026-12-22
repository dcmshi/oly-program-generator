# web/routers/import_program.py
"""FEAT-5: import a coach's program file (CSV sheet or Markdown doc) in the app.

Upload → parse-only preview → confirm. Works on the current athlete (a coach
coaching a linked athlete imports for them, COACH-2). The importers are
psycopg2; each call runs in a thread on its own connection — like
`queries.program.complete_program`, a deliberate crossover.
"""

import asyncio
import logging
from typing import Annotated

import program_import as pi
import psycopg2
from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from web.auth import get_current_athlete_id, get_form_athlete_id
from web.deps import get_settings, limiter

from shared.schema_enums import TRAINING_PHASES

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/import")

PHASES = tuple(p for p in TRAINING_PHASES if p not in ("deload", "transition"))


def _with_conn(fn, *args, **kwargs):
    from shared.db import get_connection
    conn = get_connection(get_settings().database_url)
    try:
        return fn(conn, *args, **kwargs)
    except (psycopg2.DataError, psycopg2.IntegrityError) as e:
        # A value `pi._check_storable` doesn't know about: the file's fault, so
        # the import page says so (BUG-43). Anything else (the database is
        # down, a broken query) isn't, and stays a logged 500.
        conn.rollback()
        logger.warning(f"Import refused by the database: {e}")
        raise pi.ImportRefused("The file holds a value the database can't store, so nothing was imported.") from e
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def _page(request: Request, **ctx):
    from web.app import templates
    return templates.TemplateResponse(request, "import.html", {
        "request": request, "phases": PHASES, "max_kb": pi.IMPORT_MAX_BYTES // 1024, **ctx})


def _too_large() -> str:
    return f"The file is over {pi.IMPORT_MAX_BYTES // 1024} KB."


@router.get("", response_class=HTMLResponse)
async def import_page(request: Request, too_large: bool = False,
                      athlete_id: int = Depends(get_current_athlete_id)):
    # too_large: ContentSizeLimitMiddleware sends an over-cap upload back here (BUG-40)
    return _page(request, error=_too_large() if too_large else None)


@router.post("/preview", response_class=HTMLResponse)
@limiter.limit("20/minute")
async def import_preview(
    request: Request,
    file: Annotated[UploadFile, File()],
    athlete_id: int = Depends(get_form_athlete_id),
):
    filename = (file.filename or "").strip()
    kind = pi.detect_kind(filename)
    if kind is None:
        return _page(request, error="Upload a .csv sheet or a .md / .txt document.")
    raw = await file.read(pi.IMPORT_MAX_BYTES + 1)
    if len(raw) > pi.IMPORT_MAX_BYTES:
        return _page(request, error=_too_large())
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return _page(request, error="The file isn't UTF-8 text — export it again as CSV / Markdown.")
    try:
        preview = await asyncio.to_thread(_with_conn, pi.preview, athlete_id, kind, text, filename)
    except pi.ImportRefused as e:
        return _page(request, error=str(e))
    return _page(request, preview=preview, text=text, filename=filename,
                 phase="general_prep" if kind == "csv" else "accumulation")


@router.post("", response_class=HTMLResponse)
@limiter.limit("10/minute")
async def import_confirm(
    request: Request,
    # No max_length here: a browser posts the hidden field with CRLF line ends,
    # so a file that passed preview could fail it with a bare 422 (BUG-40). The
    # body is bounded by ContentSizeLimitMiddleware; the file limit is checked below.
    text: Annotated[str, Form()],
    filename: Annotated[str, Form(min_length=1, max_length=255)],
    name: Annotated[str, Form(min_length=1, max_length=200)],
    phase: Annotated[str, Form()],
    mode: Annotated[str, Form()] = "train",
    replace: Annotated[bool, Form()] = False,
    athlete_id: int = Depends(get_form_athlete_id),
):
    kind = pi.detect_kind(filename)
    if kind is None or phase not in PHASES:
        return _page(request, error="Upload the file again.")
    if len(text.replace("\r\n", "\n").encode()) > pi.IMPORT_MAX_BYTES:
        return _page(request, error=_too_large())
    try:
        program_id = await asyncio.to_thread(
            _with_conn, _import, athlete_id, kind, text, filename,
            name=name.strip(), phase=phase, mode=mode, replace=replace)
    except pi.ImportRefused as e:
        try:
            preview = await asyncio.to_thread(_with_conn, pi.preview, athlete_id, kind, text, filename)
        except pi.ImportRefused:            # the file itself is what was refused
            return _page(request, error=str(e))
        return _page(request, error=str(e), preview=preview, text=text, filename=filename, phase=phase)
    logger.info(f"Imported {filename} as program {program_id} for athlete {athlete_id} ({kind}, {mode})")
    return RedirectResponse(f"/program/{program_id}", status_code=303)


def _import(conn, athlete_id: int, kind: str, text: str, filename: str, **kwargs) -> int:
    """The import, dated in the athlete's timezone (a history import ends a week before their today)."""
    from shared.db import fetch_one
    from shared.timeutil import today_in_tz
    row = fetch_one(conn, "SELECT timezone FROM athletes WHERE id = %s", (athlete_id,))
    return pi.import_program(conn, athlete_id, kind, text, filename,
                             today=today_in_tz((row or {}).get("timezone")), **kwargs)
