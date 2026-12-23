# web/app.py
"""FastAPI application factory."""

import hashlib
import logging
import sys
import uuid
from contextlib import asynccontextmanager
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote_plus

# Make shared/ and oly-agent/ importable
sys.path.insert(0, str(Path(__file__).parent.parent))

from complexes import prescription_label
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from program_import import IMPORT_MAX_BYTES
from rationale_markers import draft_notice
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import Response as StarletteResponse
from web.async_db import close_async_pool, init_async_pool
from web.auth import SessionEnded, WrongAthlete
from web.deps import get_settings, limiter
from web.jobs import close_arq_pool, init_arq_pool
from web.logging_config import configure_logging, request_id_var
from web.queries.program import is_resumable
from web.queries.share import exercise_why
from web.routers import account as account_router
from web.routers import admin as admin_router
from web.routers import admin_eval as admin_eval_router
from web.routers import admin_trace as admin_trace_router
from web.routers import auth as auth_router
from web.routers import calendar as calendar_router
from web.routers import coach as coach_router
from web.routers import competition as competition_router
from web.routers import dashboard, generate, log_session, program
from web.routers import export as export_router
from web.routers import health as health_router
from web.routers import history as history_router
from web.routers import import_program as import_router
from web.routers import labels as labels_router
from web.routers import plan_compare as plan_compare_router
from web.routers import profile as profile_router
from web.routers import report as report_router
from web.routers import session_edit as session_edit_router
from web.routers import setup as setup_router
from web.routers import usage as usage_router
from web.units import fmt_plates, fmt_weight, fmt_weight_delta

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()
    try:
        await init_async_pool(s.database_url, s.db_pool_min, s.db_pool_max)
    except Exception as e:
        logger.warning(f"DB pool init failed ({e}) — running without async pool")
    try:
        await init_arq_pool(s.redis_url)
    except Exception as e:
        logger.warning(f"ARQ Redis pool init failed ({e}) — background jobs unavailable")
    yield
    await close_async_pool()
    await close_arq_pool()


def _docs_urls(enabled: bool) -> dict[str, Any]:
    """FastAPI's interactive docs and schema, off unless API_DOCS=true: they
    list every route, and the CSP stops the docs' CDN scripts anyway."""
    if enabled:
        return {}                              # FastAPI's own paths
    return {"docs_url": None, "redoc_url": None, "openapi_url": None}


app = FastAPI(title="Oly Agent", lifespan=lifespan, **_docs_urls(get_settings().api_docs))

# ── Compression (PERF-16) ──────────────────────────────────────
# Added first, so it runs innermost: it sees the finished body of a page or a
# static file, and every middleware below still wraps it in the documented order.
# Level 6: within ~1 % of level 9's size for a fraction of the event-loop time.
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)

# ── Rate limiting ──────────────────────────────────────────────
app.state.limiter = limiter
# slowapi types its handler for RateLimitExceeded only; Starlette dispatches by class, so it gets nothing else
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)  # ty: ignore[invalid-argument-type]
app.add_middleware(SlowAPIMiddleware)


# ── Request body size cap (64 KB; the import routes get their own) ──
class ContentSizeLimitMiddleware:
    """64 KB request-body cap (pure ASGI); the two import POSTs get
    `_IMPORT_MAX_BODY` (BUG-40).

    Checks Content-Length up front AND pre-reads streamed chunks up to the cap
    — a chunked request carries no Content-Length, and the old header-only
    check let it buffer unbounded in request.form() (WEB-L6). The body is
    buffered here (bounded by the cap) and replayed to the app, so downstream
    parsing is untouched; oversized requests are answered 413 before the app
    ever sees them.

    BUG-40: `/import` advertises `IMPORT_MAX_BYTES` (512 KB) but sat under the
    64 KB cap, so a 105 KB sheet got a bare 413. The import POSTs are capped at
    2 × the file limit + 64 KB instead: the confirm step posts the previewed
    text back as a multipart field, where a browser rewrites every LF as CRLF
    (at worst doubling it), plus the framing and the other fields. That also
    leaves room for a file somewhat over the limit to reach the router, whose
    own size check answers with the styled import page; past the cap the
    request is redirected to that page with the same message.
    """

    _MAX_BODY = 64 * 1024  # enough for any session log form
    _IMPORT_MAX_BODY = 2 * IMPORT_MAX_BYTES + 64 * 1024
    _IMPORT_PATHS = frozenset({"/import", "/import/preview"})

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") not in ("POST", "PUT", "PATCH"):
            return await self.app(scope, receive, send)

        is_import = scope.get("method") == "POST" and scope.get("path", "").rstrip("/") in self._IMPORT_PATHS
        max_body = self._IMPORT_MAX_BODY if is_import else self._MAX_BODY
        reject = self._reject_import if is_import else self._reject

        content_length = next(
            (v for k, v in scope.get("headers", []) if k == b"content-length"), None
        )
        if content_length is not None:
            try:
                if int(content_length) > max_body:
                    return await reject(send)
            except ValueError:
                pass

        buffered: list[dict] = []
        received = 0
        while True:
            message = await receive()
            buffered.append(message)
            if message["type"] != "http.request":
                break
            received += len(message.get("body", b""))
            if received > max_body:
                return await reject(send)
            if not message.get("more_body"):
                break

        async def replay():
            if buffered:
                return buffered.pop(0)
            return await receive()

        await self.app(scope, replay, send)

    @staticmethod
    async def _reject(send):
        body = b"Request body too large (max 64 KB)"
        await send({
            "type": "http.response.start",
            "status": 413,
            "headers": [(b"content-type", b"text/html; charset=utf-8"),
                        (b"content-length", str(len(body)).encode())],
        })
        await send({"type": "http.response.body", "body": body})

    @staticmethod
    async def _reject_import(send):
        """An over-cap import goes back to the import page, which shows the
        importer's own "file is over N KB" error instead of a bare 413."""
        await send({
            "type": "http.response.start",
            "status": 303,
            "headers": [(b"location", b"/import?too_large=1"), (b"content-length", b"0")],
        })
        await send({"type": "http.response.body", "body": b""})


app.add_middleware(ContentSizeLimitMiddleware)


# ── Same-origin enforcement on state-changing requests (WEB-L5) ─
class OriginCheckMiddleware(BaseHTTPMiddleware):
    """Reject cross-origin POST/PUT/PATCH/DELETE.

    Browsers attach an Origin header to cross-site requests; a mismatch with
    Host means CSRF (or a broken proxy). Requests without an Origin header
    (curl, tests) pass — this is defense-in-depth on top of SameSite=Lax
    cookies, not the only line.
    """

    async def dispatch(self, request: Request, call_next):
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            origin = request.headers.get("origin")
            if origin:
                from urllib.parse import urlsplit
                host = request.headers.get("host", "")
                if origin == "null" or urlsplit(origin).netloc != host:
                    logger.warning(f"Cross-origin {request.method} {request.url.path} rejected: origin={origin}")
                    return HTMLResponse("Cross-origin request rejected", status_code=403)
        return await call_next(request)


app.add_middleware(OriginCheckMiddleware)


# ── Security headers ───────────────────────────────────────────
# SEC-5. Every asset is self-hosted, so only same-origin loads are allowed.
# 'unsafe-inline' stays for scripts and styles: the templates use inline
# <script> blocks, onclick / onsubmit handlers and style attributes, and htmx
# injects a <style>. No 'unsafe-eval': htmx needs it only for hx-on, js: values
# and hx-trigger filters ("click[...]"), none of which the templates use.
_CONTENT_SECURITY_POLICY = "; ".join((
    "default-src 'self'",
    "script-src 'self' 'unsafe-inline'",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data:",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
))


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = _CONTENT_SECURITY_POLICY
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        if get_settings().https_only:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return response


app.add_middleware(SecurityHeadersMiddleware)


# ── Auth guard — redirects unauthenticated requests to /login ──
_PUBLIC_PATHS = {"/login", "/setup", "/health"}

class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if path in _PUBLIC_PATHS or path.startswith("/static"):
            return await call_next(request)
        if not request.session.get("athlete_id"):
            if request.headers.get("HX-Request"):
                # Tell HTMX to do a full-page redirect instead of swapping content
                return StarletteResponse("", status_code=200, headers={"HX-Redirect": "/login"})
            return RedirectResponse("/login")
        # UX-5: the viewer's display unit / bar for the weight filters
        from web.units import bar_kg_var, display_unit_var, unit_prefs
        unit, bar = unit_prefs({"display_unit": request.session.get("unit"), "bar_kg": request.session.get("bar_kg")})
        unit_token, bar_token = display_unit_var.set(unit), bar_kg_var.set(bar)
        try:
            return await call_next(request)
        finally:
            display_unit_var.reset(unit_token)
            bar_kg_var.reset(bar_token)


app.add_middleware(AuthMiddleware)

# ── Session middleware (must be added after AuthMiddleware so it runs first) ──
_settings = get_settings()
configure_logging(_settings.log_format, _settings.log_level)
app.add_middleware(
    SessionMiddleware,
    secret_key=_settings.secret_key,
    https_only=_settings.https_only,  # set HTTPS_ONLY=true in production
    same_site="lax",
)

# ── Request ID — added last so it runs outermost (before all other middleware) ──
class RequestIDMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        req_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:12]
        request.state.request_id = req_id
        token = request_id_var.set(req_id)
        try:
            response = await call_next(request)
        finally:
            request_id_var.reset(token)
        response.headers["X-Request-ID"] = req_id
        return response


app.add_middleware(RequestIDMiddleware)

# ── Static files ──────────────────────────────────────────────
_STATIC_DIR = Path(__file__).parent / "static"


@lru_cache(maxsize=256)
def _content_hash(path: str, mtime_ns: int) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:12]


def _static_version(path: Path) -> str:
    return _content_hash(str(path), path.stat().st_mtime_ns)   # an edited file is hashed again


def static_url(name: str) -> str:
    """`/static/<name>?v=<content hash>` — the template global. The URL changes
    with the file, so browsers may keep it for good (PERF-16)."""
    return f"/static/{name}?v={_static_version(_STATIC_DIR / name)}"


class VersionedStaticFiles(StaticFiles):
    """Marks a file immutable when it is asked for by its current version. A
    request with an outdated version (a page from before a deploy) must not
    pin the new content to the old URL; one without a version is left alone."""

    def file_response(self, full_path, stat_result, scope, status_code=200):
        response = super().file_response(full_path, stat_result, scope, status_code)
        asked = parse_qs(scope.get("query_string", b"").decode("latin-1")).get("v")
        if asked:
            current = asked[0] == _static_version(Path(full_path))
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable" if current else "no-cache"
        return response


app.mount("/static", VersionedStaticFiles(directory=_STATIC_DIR), name="static")

# ── Templates ─────────────────────────────────────────────────
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")



def _fmt_rpe(rpe) -> str:
    if rpe is None:
        return "—"
    return f"RPE {float(rpe):.1f}"

def _fmt_pct(v) -> str:
    if v is None:
        return "—"
    return f"{float(v):g}%"

def _fmt_usd(v) -> str:
    """Money: "$12.40", and four decimals under a dollar ("$0.0312"), where a call's cost lives (FEAT-40)."""
    v = float(v or 0)
    return f"${v:,.4f}" if 0 < v < 1 else f"${v:,.2f}"

def _fmt_date(v) -> str:
    """The UI's one date format, "5 Jan 2026", from a date, datetime or ISO string (UX-64)."""
    if not v:
        return "—"
    if isinstance(v, str):
        try:
            v = date.fromisoformat(v[:10])
        except ValueError:
            return v
    return f"{v.day} {v:%b %Y}"

def _fmt_day(v) -> str:
    """A session's planned day, "Mon 5 Jan 2026" (UX-25)."""
    return f"{v:%a} {_fmt_date(v)}"

def _phase_label(phase) -> str:
    """"general_prep" → "General prep" (UX-65)."""
    return str(phase or "—").replace("_", " ").capitalize()

def _reps_list(arr) -> str:
    if not arr:
        return "—"
    return ",".join(str(r) for r in arr)

def _status_color(status: str) -> str:
    return {
        "active":     "bg-green-100 text-green-800",
        "draft":      "bg-yellow-100 text-yellow-800",
        "completed":  "bg-blue-100 text-blue-800",
        "superseded": "bg-paper-200 text-ink-muted",
        "abandoned":  "bg-red-100 text-red-700",
    }.get(status, "bg-paper-200 text-ink-sec")

def _phase_color(phase: str) -> str:
    return {
        "accumulation":    "bg-blue-100 text-blue-800",
        "intensification": "bg-orange-100 text-orange-800",
        "realization":     "bg-red-100 text-red-800",
        "general_prep":    "bg-purple-100 text-purple-800",
    }.get(phase, "bg-paper-200 text-ink-700")

def _parse_rationale(text: str) -> list[dict]:
    """Split rationale text into {heading, body} sections on # lines."""
    sections: list[dict] = []
    heading: str | None = None
    lines: list[str] = []
    for line in text.splitlines():
        if line.startswith("#"):
            if heading is not None or lines:
                sections.append({"heading": heading, "body": "\n".join(lines).strip()})
            heading = line.lstrip("#").strip()
            lines = []
        else:
            lines.append(line)
    if heading is not None or lines:
        sections.append({"heading": heading, "body": "\n".join(lines).strip()})
    return sections

templates.env.filters["urlencode"]        = quote_plus
templates.env.filters["fmt_weight"]       = fmt_weight         # UX-5: kg or lb, per viewer
templates.env.filters["fmt_weight_delta"] = fmt_weight_delta
templates.env.filters["plates"]           = fmt_plates         # UX-5: per-side plates once a bar is chosen
templates.env.filters["fmt_rpe"]          = _fmt_rpe
templates.env.filters["fmt_pct"]          = _fmt_pct
templates.env.filters["fmt_date"]         = _fmt_date
templates.env.filters["fmt_usd"]          = _fmt_usd
templates.env.filters["fmt_day"]          = _fmt_day
templates.env.filters["phase_label"]      = _phase_label
templates.env.filters["reps_list"]        = _reps_list
templates.env.filters["status_color"]     = _status_color
templates.env.filters["phase_color"]      = _phase_color
templates.env.filters["parse_rationale"]  = _parse_rationale
templates.env.filters["prescription"]     = prescription_label   # "4×(1+2)" for complexes (PLAN-3a)
templates.env.filters["exercise_why"]     = exercise_why         # FEAT-2: the program page's "Why"

# Canonical option vocabularies as template globals so setup and profile can
# never drift apart again (WEB-M3). Values come from web/options.py.
from web.options import (
    EQUIPMENT_OPTIONS,
    FAULT_OPTIONS,
    FIELD_BOUNDS,
    GOAL_OPTIONS,
    STRENGTH_LIMITER_OPTIONS,
    WEIGHT_CLASSES,
)
from web.set_log import MISS_TYPE_LABELS  # noqa: E402
from web.training_days import WEEKDAYS

_OPTION_LABELS = {value: label for label, value in (*FAULT_OPTIONS, *STRENGTH_LIMITER_OPTIONS)}
_OPTION_LABELS.update({"balanced": "Balanced (snatch = C&J)", "snatch_biased": "Snatch-biased", "cj_biased": "C&J-biased"})


def _option_label(value) -> str:
    """A stored vocabulary value as the form shows it ("cj_biased" → "C&J-biased"); others de-underscored."""
    return _OPTION_LABELS.get(value, str(value).replace("_", " "))


templates.env.filters["resumable"] = is_resumable   # RESUME-1: the "Resume generation" button
templates.env.filters["draft_notice"] = draft_notice   # what to warn about before Activate (REFAC-33)
templates.env.filters["option_label"] = _option_label  # the coach brief on the program page (COACH-1)
# jinja2 leaves Environment.globals unannotated, so its type is inferred from the
# defaults (range, dict, lipsum, ...); widen it rather than fight that inference.
_template_globals: dict[str, Any] = templates.env.globals
_template_globals["static_url"]        = static_url
_template_globals["equipment_options"] = EQUIPMENT_OPTIONS
_template_globals["fault_options"]     = FAULT_OPTIONS
_template_globals["limiter_options"]   = STRENGTH_LIMITER_OPTIONS
_template_globals["goal_options"]      = GOAL_OPTIONS
_template_globals["weight_classes"]    = WEIGHT_CLASSES
_template_globals["bounds"]            = FIELD_BOUNDS
_template_globals["weekday_options"]   = WEEKDAYS
_template_globals["miss_labels"]       = MISS_TYPE_LABELS   # FEAT-9: partials/logged_sets.html

# ── Error pages ───────────────────────────────────────────────
# HTMX requests get a small text fragment (a full page would be swapped into
# the target element); normal navigation gets the styled error page.
from starlette.exceptions import HTTPException as StarletteHTTPException  # noqa: E402

_ERROR_MESSAGES = {
    404: "That page doesn't exist — the bar might have been loaded somewhere else.",
    500: "Something went wrong on our end. The error has been logged.",
}


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    if isinstance(exc, SessionEnded):      # SEC-1: like AuthMiddleware's answer to no session at all
        login = "/login?error=session_expired"
        if request.headers.get("HX-Request"):
            return StarletteResponse("", status_code=200, headers={"HX-Redirect": login})
        return RedirectResponse(login, status_code=303)
    # WrongAthlete can come from a plain form post, so it gets the page too (BUG-41)
    if exc.status_code in _ERROR_MESSAGES or isinstance(exc, WrongAthlete):
        if request.headers.get("HX-Request"):
            return HTMLResponse(exc.detail or "Error", status_code=exc.status_code, headers=exc.headers)
        return templates.TemplateResponse(request, "error.html", {
            "request": request,
            "status_code": exc.status_code,
            "message": exc.detail or _ERROR_MESSAGES[exc.status_code],
        }, status_code=exc.status_code)
    return HTMLResponse(exc.detail or "Error", status_code=exc.status_code)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.exception(f"Unhandled error on {request.method} {request.url.path}: {exc}")
    if request.headers.get("HX-Request"):
        return HTMLResponse("Internal server error", status_code=500)
    return templates.TemplateResponse(request, "error.html", {
        "request": request,
        "status_code": 500,
        "message": _ERROR_MESSAGES[500],
    }, status_code=500)


# ── Favicon redirect (browsers that request /favicon.ico directly) ─────────
@app.get("/favicon.ico", include_in_schema=False)
async def favicon_redirect():
    return RedirectResponse("/static/favicon.svg", status_code=301)


# ── Routers ───────────────────────────────────────────────────
app.include_router(auth_router.router)
app.include_router(setup_router.router)
app.include_router(profile_router.router)
app.include_router(dashboard.router)
app.include_router(program.router)
app.include_router(report_router.router)
app.include_router(session_edit_router.router)
app.include_router(import_router.router)
app.include_router(labels_router.router)
app.include_router(competition_router.router)
app.include_router(log_session.router)
app.include_router(generate.router)
app.include_router(export_router.router)
app.include_router(account_router.router)
app.include_router(calendar_router.router)
app.include_router(plan_compare_router.router)
app.include_router(history_router.router)
app.include_router(health_router.router)
app.include_router(admin_router.router)
app.include_router(admin_trace_router.router)
app.include_router(admin_eval_router.router)
app.include_router(coach_router.router)
app.include_router(usage_router.router)
app.include_router(usage_router.admin_router)
