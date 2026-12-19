# web/worker.py
"""ARQ worker — executes program generation jobs from the Redis queue.

Run with:
    cd oly-agent
    PYTHONUTF8=1 uv run arq web.worker.WorkerSettings
"""

import asyncio
import contextlib
import logging
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from arq.connections import RedisSettings
from web.logging_config import configure_logging, request_id_var

logger = logging.getLogger(__name__)

# One generation at a time — orchestrator is CPU/IO bound and opens its own DB
# connections (main + one per concurrent week worker, AUD-4)
_executor = ThreadPoolExecutor(max_workers=1)

JOB_TIMEOUT_SECONDS = 600
# The orchestrator's self-imposed deadline sits inside the ARQ timeout so the
# thread stops (and marks the draft) BEFORE ARQ cancels the coroutine — a
# cancelled coroutine cannot stop the thread, which would otherwise keep
# spending on LLM calls and block the single-worker executor (WEB-M8).
_DEADLINE_MARGIN_SECONDS = 30


async def _on_startup(ctx) -> None:
    """Configure logging when the worker process starts."""
    from shared.config import Settings
    s = Settings()
    configure_logging(s.log_format, s.log_level)
    logger.info("ARQ worker started")


async def _refresh_guard(redis, key: str, job_id: str) -> None:
    """Keep the running job's guard alive: re-stamp it every
    INFLIGHT_REFRESH_SECONDS until cancelled (BUG-39)."""
    from web import jobs
    while True:
        await asyncio.sleep(jobs.INFLIGHT_REFRESH_SECONDS)
        try:
            await redis.set(key, job_id, ex=jobs.INFLIGHT_RUNNING_TTL_SECONDS)
        except Exception as e:   # the TTL still has ~10 refreshes of slack
            logger.warning(f"Could not refresh the in-flight guard for job {job_id}: {e}")


@contextlib.asynccontextmanager
async def _holding_guard(ctx, athlete_id: int):
    """Hold the athlete's in-flight guard for exactly as long as the job runs
    (BUG-39). The guard used to live on a TTL counted from enqueue, so a job
    that waited behind other athletes' runs outlived it: a second paid job was
    accepted, `generation_running` went False (the BUG-10 delete guard opened)
    and the status page stopped polling.

    On entry the guard is stamped with this job's id on the short running TTL
    and a task refreshes it; on exit — success, failure, timeout / cancel —
    it is released, but only while it still names this job: GEN-4 hands it to
    the continuation job, which must keep it. A ctx without `redis` / `job_id`
    (unit tests calling the job function directly) holds nothing. Redis errors
    are logged, never raised: the guard must not fail a paid generation."""
    from web import jobs
    redis, job_id = ctx.get("redis"), ctx.get("job_id")
    if redis is None or not job_id:
        yield
        return
    key = jobs._inflight_key(athlete_id)
    try:
        await redis.set(key, job_id, ex=jobs.INFLIGHT_RUNNING_TTL_SECONDS)
    except Exception as e:
        logger.warning(f"Could not stamp the in-flight guard for job {job_id}: {e}")
    refresher = asyncio.create_task(_refresh_guard(redis, key, job_id))
    try:
        yield
    finally:
        refresher.cancel()
        try:
            held = await redis.get(key)
            if (held.decode() if isinstance(held, bytes) else held) == job_id:
                await redis.delete(key)
        except Exception as e:   # the running TTL expires it
            logger.warning(f"Could not release the in-flight guard for job {job_id}: {e}")


# Rationales that mean "stopped by the job's time limit" — the cases GEN-4
# continues automatically. A cost-limit stop is not continued (it would only
# hit the same limit again), nor is any other failure.
_TIME_LIMIT_MARKERS = ("# Generation Aborted — Time Limit", "# Rationale Skipped — Time Limit")


def _continuation_state(program_id: int) -> tuple[bool, int]:
    """(stopped by the time limit, sessions saved with exercises) for a draft."""
    from shared.config import Settings
    from shared.db import fetch_all, get_connection
    conn = get_connection(Settings().database_url)
    try:
        rows = fetch_all(conn, """
            SELECT gp.status, gp.rationale,
                   (SELECT COUNT(DISTINCT ps.id) FROM program_sessions ps
                      JOIN session_exercises se ON se.session_id = ps.id
                     WHERE ps.program_id = gp.id) AS saved
              FROM generated_programs gp WHERE gp.id = %s""", (program_id,))
    finally:
        conn.close()
    if not rows:
        return False, 0
    row = rows[0]
    stopped = row["status"] == "draft" and (row["rationale"] or "").startswith(_TIME_LIMIT_MARKERS)
    return stopped, int(row["saved"] or 0)


async def _continue_if_time_limited(ctx, athlete_id: int, program_id: int, request_id: str,
                                    chain: int, progress: int) -> str | None:
    """GEN-4: a 12-week, 5-day block can't finish inside one job, and the user
    had to press Resume after every timeout. Enqueue a resume of the same draft
    when the run stopped on the time limit, saved sessions this time, and the
    chain is under GENERATION_MAX_AUTO_RESUMES; hand it the athlete's in-flight
    guard so the old job's terminal poll can't free it. Returns the new job id."""
    from web import jobs

    from shared.constants import GENERATION_MAX_AUTO_RESUMES
    loop = asyncio.get_running_loop()
    stopped, saved = await loop.run_in_executor(_executor, _continuation_state, program_id)
    if not stopped:
        return None
    if chain >= GENERATION_MAX_AUTO_RESUMES or saved <= progress:
        logger.warning(f"Worker: program {program_id} stopped on the time limit; not continuing "
                       f"(continuation {chain}, sessions saved {progress} → {saved}) — Resume is still available")
        return None
    redis = ctx["redis"]
    job = await redis.enqueue_job("run_generation", athlete_id, request_id=request_id,
                                  resume_program_id=program_id, chain=chain + 1, progress=saved)
    if job is None:
        return None
    try:
        # the queued TTL: the continuation waits its turn like any other job (BUG-39)
        await redis.set(jobs._inflight_key(athlete_id), job.job_id, ex=jobs.INFLIGHT_TTL_SECONDS)
    except Exception as e:   # the TTL still bounds the guard
        logger.warning(f"Could not hand the in-flight guard to job {job.job_id}: {e}")
    logger.info(f"Worker: program {program_id} hit the time limit with {saved} session(s) saved — "
                f"continuing as job {job.job_id} (continuation {chain + 1})")
    return job.job_id


async def run_generation(ctx, athlete_id: int, dry_run: bool = False, request_id: str = "-",
                         duration_weeks: int | None = None, macrocycle: dict | None = None,
                         coach: dict | None = None, resume_program_id: int | None = None,
                         chain: int = 0, progress: int = 0) -> dict:
    """Generate a program for the given athlete.

    Runs the synchronous orchestrator in a thread so the event loop stays free.
    Return value is stored in Redis by ARQ for the web server to fetch; when the
    run was continued (GEN-4) it carries `continued_job_id`. `chain` / `progress`
    are set only on a continuation: its number and the sessions saved before it.
    """
    token = request_id_var.set(request_id)
    start = datetime.now(UTC)
    logger.info(
        f"Worker: starting generation for athlete {athlete_id} (dry_run={dry_run})",
        extra={"athlete_id": athlete_id, "dry_run": dry_run},
    )

    deadline = time.monotonic() + JOB_TIMEOUT_SECONDS - _DEADLINE_MARGIN_SECONDS

    def _sync():
        import orchestrator

        from shared.config import Settings
        mc = macrocycle or {}
        return orchestrator.run(athlete_id, Settings(), dry_run=dry_run, deadline=deadline,
                                duration_weeks=duration_weeks,
                                new_macrocycle=bool(mc.get("new")), macrocycle_weeks=mc.get("weeks"),
                                macrocycle_id=mc.get("id"), coach=coach,
                                resume_program_id=resume_program_id)

    try:
        async with _holding_guard(ctx, athlete_id):
            loop = asyncio.get_running_loop()
            program_id = await loop.run_in_executor(_executor, _sync)
            duration = round((datetime.now(UTC) - start).total_seconds(), 1)
            logger.info(
                f"Worker: completed in {duration}s — program_id={program_id}",
                extra={"athlete_id": athlete_id, "program_id": program_id, "duration_seconds": duration},
            )
            result = {"program_id": program_id, "duration_seconds": duration, "athlete_id": athlete_id}
            if program_id is not None and not dry_run:
                try:
                    continued = await _continue_if_time_limited(ctx, athlete_id, program_id, request_id,
                                                                chain, progress)
                except Exception as e:   # never fail a finished job over its continuation
                    logger.error(f"Worker: could not continue program {program_id}: {e}")
                    continued = None
                if continued:
                    result["continued_job_id"] = continued
            return result
    finally:
        request_id_var.reset(token)


async def run_session_regeneration(ctx, athlete_id: int, program_id: int, week: int, day: int,
                                   note: str | None = None, request_id: str = "-") -> dict:
    """FEAT-1: regenerate one session (`session_regen.regenerate_session`).
    The result carries `regen` — ok / status / error / cost — for the poll."""
    token = request_id_var.set(request_id)
    start = datetime.now(UTC)
    deadline = time.monotonic() + JOB_TIMEOUT_SECONDS - _DEADLINE_MARGIN_SECONDS

    def _sync():
        import session_regen

        from shared.config import Settings
        return session_regen.regenerate_session(athlete_id, Settings(), program_id, week, day,
                                                note=note, deadline=deadline)

    try:
        async with _holding_guard(ctx, athlete_id):
            loop = asyncio.get_running_loop()
            regen = await loop.run_in_executor(_executor, _sync)
            duration = round((datetime.now(UTC) - start).total_seconds(), 1)
            logger.info(f"Worker: regenerate W{week}D{day} of program {program_id}: {regen.get('status')} "
                        f"in {duration}s", extra={"athlete_id": athlete_id, "program_id": program_id})
            return {"program_id": program_id, "athlete_id": athlete_id, "duration_seconds": duration,
                    "regen": regen}
    finally:
        request_id_var.reset(token)


def _build_redis_settings() -> RedisSettings:
    from web.jobs import resolve_redis_dsn

    from shared.config import Settings
    # resolve_redis_dsn forces IPv4 loopback — see note there (Windows ::1).
    return RedisSettings.from_dsn(resolve_redis_dsn(Settings().redis_url))


class WorkerSettings:
    on_startup = _on_startup
    functions = [run_generation, run_session_regeneration]
    max_jobs = 1          # one generation at a time
    job_timeout = JOB_TIMEOUT_SECONDS  # hard limit; orchestrator deadline sits 30s inside it
    keep_result = 86400   # keep results in Redis for 24 hours
    # Never re-run a generation (BUG-1). arq's defaults (max_tries=5,
    # retry_jobs=True) re-queue a job cancelled by a restart / Ctrl-C, and
    # re-run one whose worker died, with the ORIGINAL arguments: a second paid
    # program, and under macrocycle={"new": True} a second macrocycle that
    # abandons the first. The interrupted draft is already resumable
    # (RESUME-1, "Resume generation"), so a stopped job just fails.
    max_tries = 1
    retry_jobs = False

    # A plain attribute, NOT a classmethod: arq reads WorkerSettings.__dict__
    # verbatim, so a classmethod object reached Worker(redis_settings=...) raw
    # and the worker crashed on startup — generation was dead end-to-end
    # (audit5-H2).
    redis_settings = _build_redis_settings()
