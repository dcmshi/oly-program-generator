# shared/doctor.py
"""Is this environment ready for a paid run? (UTIL-8)

    cd oly-agent       # or oly-ingestion: each venv is checked from inside itself
    PYTHONUTF8=1 uv run python -m shared.doctor

Several setup faults don't stop a run, they quietly make it worse: a worker
venv without `openai` / `tiktoken` generates programs with no citations, a
missing TYPESAFE_API_KEY skips the junk-chunk pass, pgvector before 0.8 starves
filtered searches. This prints one line per check and exits 1 on any FAIL.

Every check is free and read-only: no model is called, and key values are never
printed. A service that is down is a FAIL line, never a traceback.
"""

from __future__ import annotations

import importlib.util
import logging
import os
import re
import socket
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

OK, WARN, FAIL = "OK", "WARN", "FAIL"
REPO = Path(__file__).resolve().parent.parent
VERSIONS_DIR = REPO / "oly-agent" / "migrations" / "versions"
DB_URL_HELPER = REPO / "oly-agent" / "migrations" / "db_url.py"
CONNECT_TIMEOUT_S = 3
MIN_PGVECTOR = (0, 8)                                 # hnsw.iterative_scan (RAG-H5)
DEFAULT_REDIS_URL = "redis://127.0.0.1:6379"          # web/jobs.py's default
ARQ_HEALTH_KEY = "arq:queue:health-check"             # arq's default queue; set hourly, deleted on a clean stop
START_SERVICES = "start Docker, then `make up` or `python tasks.py up`"


@dataclass(frozen=True)
class Check:
    status: str
    name: str
    detail: str = ""


def is_placeholder(value: str) -> bool:
    """A value copied unedited from .env.example (`sk-...`, `change_me_…`)."""
    return "..." in value or "change_me" in value


def brief(exc: BaseException) -> str:
    """An exception on one line, with any password in a URL or DSN masked."""
    text = " ".join(str(exc).split()) or type(exc).__name__
    text = re.sub(r"://([^:/@\s]*):\S+@", r"://\1:***@", text)
    return re.sub(r"password=\S+", "password=***", text)[:200]


# ── Settings and keys ─────────────────────────────────────────────────────

def load_settings():
    """(settings | None, check). Settings logs its own warnings; the checks say
    the same things, so they are silenced here."""
    from shared.config import Settings
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        s = Settings()
    except ValueError as e:
        return None, Check(FAIL, "settings", brief(e))
    finally:
        logging.disable(previous)
    return s, Check(OK, "settings", f"LLM_PROVIDER={s.llm_provider}, EMBEDDING_PROVIDER={s.embedding_provider}")


def _key(name: str, value: str, missing: str, why: str) -> Check:
    if not value:
        return Check(missing, name, f"not set: {why}")
    if is_placeholder(value):
        return Check(missing, name, f"still the .env.example placeholder: {why}")
    return Check(OK, name, "set")


def check_keys(settings) -> list[Check]:
    if settings.llm_provider == "openrouter":
        checks = [_key("OPENROUTER_API_KEY", settings.openrouter_api_key, FAIL, "every LLM call will fail")]
    else:
        checks = [_key("ANTHROPIC_API_KEY", settings.anthropic_api_key, FAIL, "every LLM call will fail")]
    if settings.embedding_provider == "openai":
        checks.append(_key("OPENAI_API_KEY", settings.openai_api_key, FAIL,
                           "embeddings and vector search will fail"))
    elif settings.embedding_provider == "openai_compat":
        checks.append(_key("EMBEDDING_API_KEY", settings.embedding_api_key, WARN,
                           "fine only if the embedding server needs none"))
    checks.append(_key("TYPESAFE_API_KEY", os.environ.get("TYPESAFE_API_KEY", ""), WARN,
                       "ingests skip the junk-chunk (quarantine) pass"))
    # Settings blanks a placeholder SECRET_KEY, so the raw variable tells the two apart
    if os.environ.get("SECRET_KEY", "") and not settings.secret_key:
        checks.append(Check(FAIL, "SECRET_KEY", "the .env.example placeholder: a public signing key, so it is ignored"))
    else:
        checks.append(_key("SECRET_KEY", settings.secret_key, WARN, "the web app has no stable key to sign sessions"))
    return checks


# ── Python packages ───────────────────────────────────────────────────────

def _installed(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def check_imports(settings=None, venv: str | None = None) -> list[Check]:
    """What this interpreter's venv lacks. `venv` is the subsystem directory name."""
    venv = venv or Path(sys.prefix).parent.name
    uncited = "generation runs without knowledge context (uncited programs)"
    needed = {"openai": (FAIL, uncited), "tiktoken": (FAIL, uncited)}
    if venv == "oly-agent":
        for module in ("fastapi", "asyncpg", "arq", "redis"):
            needed[module] = (WARN, "the web app or its worker won't start (the `web` extra)")
    elif venv == "oly-ingestion":
        needed["typesafe_sdk"] = (WARN, "the Jev passes (quarantine, dedupe) can't run")
    if settings is not None and settings.embedding_provider == "local":
        needed["sentence_transformers"] = (FAIL, "EMBEDDING_PROVIDER=local needs it (the `local-embed` extra)")
    missing = [Check(status, f"import {module}", f"not installed in {venv}: {why}")
               for module, (status, why) in needed.items() if not _installed(module)]
    return missing or [Check(OK, "imports", f"{', '.join(needed)} ({venv})")]


# ── Postgres ──────────────────────────────────────────────────────────────

def migration_heads(versions_dir: Path = VERSIONS_DIR) -> list[str]:
    """The revision(s) no other migration builds on, read from the files so the
    ingestion venv (no alembic) can check too."""
    revisions: set[str] = set()
    parents: set[str] = set()
    for f in versions_dir.glob("*.py"):
        text = f.read_text(encoding="utf-8")
        if m := re.search(r"^revision\b[^=\n]*=\s*[\"']([^\"']+)[\"']", text, re.M):
            revisions.add(m.group(1))
        if m := re.search(r"^down_revision\b[^=\n]*=\s*(.+)$", text, re.M):
            parents.update(re.findall(r"[\"']([^\"']+)[\"']", m.group(1)))
    return sorted(revisions - parents)


def direct_database_url() -> str:
    """The URL Alembic uses (Postgres itself, past PgBouncer), from its own resolver."""
    spec = importlib.util.spec_from_file_location("_doctor_db_url", DB_URL_HELPER)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {DB_URL_HELPER}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)                 # it builds a Settings of its own
    try:
        return module.resolve_migration_url()
    finally:
        logging.disable(previous)


def _where(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.hostname}:{parts.port or 5432}"


def _connect(url: str):
    import psycopg2
    return psycopg2.connect(url, connect_timeout=CONNECT_TIMEOUT_S)


def check_app_database(url: str) -> Check:
    """The connection every app query takes (PgBouncer on the compose stack)."""
    conn = _connect(url)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
    finally:
        conn.close()
    return Check(OK, "database (app)", _where(url))


def check_schema(url: str, versions_dir: Path = VERSIONS_DIR) -> list[Check]:
    """Direct Postgres: reachable, at the alembic head, on a recent pgvector."""
    checks = []
    conn = _connect(url)
    try:
        conn.set_session(readonly=True)
        with conn.cursor() as cur:
            checks.append(Check(OK, "database (direct)", _where(url)))
            cur.execute("SELECT to_regclass('alembic_version') IS NOT NULL")
            current: list[str] = []
            if cur.fetchone()[0]:
                cur.execute("SELECT version_num FROM alembic_version")
                current = sorted(r[0] for r in cur.fetchall())
            cur.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
            row = cur.fetchone()
    finally:
        conn.close()
    heads = migration_heads(versions_dir)
    if current == heads:
        checks.append(Check(OK, "migrations", f"at head ({', '.join(heads)})"))
    else:
        checks.append(Check(FAIL, "migrations", f"at {', '.join(current) or 'nothing'}, head is {', '.join(heads)}: "
                                                "run `make migrate` or `python tasks.py migrate`"))
    if row is None:
        checks.append(Check(FAIL, "pgvector", "extension not installed in this database"))
    elif tuple(int(n) for n in re.findall(r"\d+", row[0])[:2]) < MIN_PGVECTOR:
        checks.append(Check(WARN, "pgvector", f"{row[0]}: before 0.8, filtered searches can come back short"))
    else:
        checks.append(Check(OK, "pgvector", row[0]))
    return checks


# ── Redis and the worker ──────────────────────────────────────────────────

def _redis_command(stream, *args: str) -> str:
    """Send one command (RESP) and return the first line of the reply."""
    parts = [a.encode() for a in args]
    stream.write(b"*%d\r\n" % len(parts) + b"".join(b"$%d\r\n%s\r\n" % (len(p), p) for p in parts))
    stream.flush()
    return stream.readline().decode("utf-8", errors="replace").strip()


def check_redis(url: str) -> list[Check]:
    """PING, then arq's health key. Spoken over a socket, because the ingestion
    venv has no redis client."""
    parts = urlsplit(url or DEFAULT_REDIS_URL)
    # localhost → IPv4, as web/jobs.resolve_redis_dsn does (Docker binds 127.0.0.1 only)
    host = "127.0.0.1" if parts.hostname in (None, "localhost") else parts.hostname
    port = parts.port or 6379
    with socket.create_connection((host, port), timeout=CONNECT_TIMEOUT_S) as raw:
        sock = raw
        if parts.scheme == "rediss":
            import ssl
            sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
        with sock, sock.makefile("rwb") as stream:
            if parts.password:
                user = [unquote(parts.username)] if parts.username else []
                if not _redis_command(stream, "AUTH", *user, unquote(parts.password)).startswith("+OK"):
                    return [Check(FAIL, "redis", f"{host}:{port} rejected the password in REDIS_URL")]
            reply = _redis_command(stream, "PING")
            if reply != "+PONG":
                return [Check(FAIL, "redis", f"{host}:{port} answered {reply[:80]!r} to PING")]
            db = parts.path.strip("/")
            if db.isdigit() and db != "0":
                _redis_command(stream, "SELECT", db)
            alive = _redis_command(stream, "EXISTS", ARQ_HEALTH_KEY) == ":1"
    worker = (Check(OK, "worker", "health key present (refreshed hourly, so a killed worker can still show)") if alive
              else Check(WARN, "worker", "none seen: the web UI can't generate until `make worker` or "
                                         "`python tasks.py worker` runs"))
    return [Check(OK, "redis", f"{host}:{port}"), worker]


# ── Runner ────────────────────────────────────────────────────────────────

def guard(name: str, fn: Callable[[], Check | list[Check]], hint: str = "") -> list[Check]:
    """Run one check; whatever it raises becomes its FAIL line."""
    try:
        result = fn()
    except Exception as e:                            # noqa: BLE001 — a diagnostic reports, never crashes
        return [Check(FAIL, name, brief(e) + (f" ({hint})" if hint else ""))]
    return result if isinstance(result, list) else [result]


def run_checks() -> list[Check]:
    settings, settings_check = load_settings()
    checks = [settings_check, *guard("imports", lambda: check_imports(settings))]
    if settings is None:
        return checks
    checks += guard("keys", lambda: check_keys(settings))
    checks += guard("database (app)", lambda: check_app_database(settings.database_url), START_SERVICES)
    checks += guard("database (direct)", lambda: check_schema(direct_database_url()), START_SERVICES)
    checks += guard("redis", lambda: check_redis(settings.redis_url), START_SERVICES)
    return checks


def render(checks: list[Check]) -> str:
    width = max(len(c.name) for c in checks)
    lines = [f"{c.status:<4}  {c.name:<{width}}  {c.detail}".rstrip() for c in checks]
    failed, warned = (sum(c.status == s for c in checks) for s in (FAIL, WARN))
    return "\n".join([*lines, "", f"{failed} failed, {warned} warning(s)"])


def main() -> int:
    checks = run_checks()
    print(render(checks))
    return 1 if any(c.status == FAIL for c in checks) else 0


if __name__ == "__main__":
    sys.exit(main())
