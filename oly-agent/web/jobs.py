# web/jobs.py
"""ARQ-backed job queue for program generation."""

import json
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path

from starlette.exceptions import HTTPException

sys.path.insert(0, str(Path(__file__).parent.parent))

logger = logging.getLogger(__name__)

_arq_pool = None

_DEFAULT_REDIS_URL = "redis://127.0.0.1:6379"

# In-flight guard TTLs (BUG-39). The guard is held for as long as the job is
# queued or running: the worker re-stamps it when the job starts, refreshes it
# while it runs and releases it when it ends (`web.worker._holding_guard`), so
# a TTL is only the safety net for a process that died without releasing.
#
# Queued: the worker runs one job at a time for ALL athletes, so a job can wait
# behind other people's 10-minute runs (or a stopped worker) far longer than
# one job lasts — the old 660 s from enqueue expired under a job still waiting.
# This matches arq's own queued-job lifetime (`expires_extra_ms`, one day):
# past it arq has dropped the job, so the guard cannot outlive a queued job
# nor a queued job its guard.
INFLIGHT_TTL_SECONDS = 86_400
# Running: a bit above the worker's job_timeout, refreshed every
# INFLIGHT_REFRESH_SECONDS, so a crashed worker can never wedge the guard for
# longer than a job could actually run.
INFLIGHT_RUNNING_TTL_SECONDS = 660
INFLIGHT_REFRESH_SECONDS = 60


class GenerationInFlightError(RuntimeError):
    """The athlete already has a queued/running generation job (WEB-L2)."""


class BudgetReached(HTTPException):
    """409: the account has spent its monthly budget (FEAT-40). `message` is the
    plain text; the response wraps it with `code` for a caller to match on."""

    code = "budget_reached"
    message = ("You have used this month's AI budget, so nothing was started. "
               "It resets next month; the Usage page shows where it went.")

    def __init__(self) -> None:
        super().__init__(status_code=409, detail=f'<div class="text-amber-700 text-sm" data-code="{self.code}">'
                                                 f"{self.message}</div>")


async def require_budget(conn, account_id: int) -> None:
    """Raise BudgetReached when the login has spent its `monthly_budget_usd` in
    its own calendar month. Call it before every paid submit, with the account
    that pressed the button (`get_account_id`), never the coached athlete.

    No budget (NULL) is no check; 0 starts nothing. It looks at finished jobs
    only: a queued or running one isn't counted and is never stopped by this
    (its own cap is the per-program SpendGuard), so a month can end over budget
    by what was in flight."""
    from web.queries import usage
    account = await usage.get_budget(conn, account_id) or {}
    budget = account.get("monthly_budget_usd")
    if budget is None:
        return
    spent = await usage.spent_since(conn, account_id, usage.month_start(account.get("timezone")))
    if spent >= float(budget):
        logger.info(f"Paid job refused: account {account_id} spent ${spent:.4f} of its ${float(budget):.2f} month")
        raise BudgetReached()


def _inflight_key(athlete_id: int) -> str:
    return f"gen_inflight:{athlete_id}"


def _decode(value) -> str | None:
    return value.decode() if isinstance(value, bytes) else value


async def _claim_guard(athlete_id: int) -> None:
    """Take the athlete's in-flight guard or raise GenerationInFlightError.

    SET NX + TTL: atomic. When the guard is already held it is checked against
    the job it names (BUG-39): with a day-long queued TTL, a guard whose job
    arq no longer knows as queued or running (a release that failed, a job
    arq expired) must not lock the athlete out, so it is dropped and the NX
    claim retried once — two racing submits still yield one winner. Anything
    uncertain (an unstamped "1" = another submit mid-enqueue, a failed status
    lookup) counts as in flight: a paid job is never doubled on a guess."""
    assert _arq_pool is not None
    key = _inflight_key(athlete_id)
    if await _arq_pool.set(key, "1", nx=True, ex=INFLIGHT_TTL_SECONDS):
        return
    in_flight = GenerationInFlightError(f"Athlete {athlete_id} already has a generation in flight")
    try:
        held = _decode(await _arq_pool.get(key))
        if not isinstance(held, str) or held == "1":
            raise in_flight
        from arq.jobs import Job, JobStatus
        status = await Job(held, _arq_pool).status()
    except GenerationInFlightError:
        raise
    except Exception as e:
        logger.warning(f"In-flight guard check failed for athlete {athlete_id} (treated as in flight): {e}")
        raise in_flight from e
    if status in (JobStatus.queued, JobStatus.deferred, JobStatus.in_progress):
        raise in_flight
    logger.warning(f"Athlete {athlete_id}: in-flight guard names job {held}, which is {status} — releasing it")
    # only drop the guard we judged stale; a racing submit may have re-claimed it
    if _decode(await _arq_pool.get(key)) == held:
        await _arq_pool.delete(key)
    if not await _arq_pool.set(key, "1", nx=True, ex=INFLIGHT_TTL_SECONDS):
        raise in_flight


def resolve_redis_dsn(redis_url: str = "") -> str:
    """Normalize a Redis DSN for ARQ, forcing an IPv4 loopback.

    On Windows, `localhost` resolves to IPv6 `::1` first, which Docker's default
    port mapping (`127.0.0.1:6379`) doesn't bind; arq's 1s connect timeout
    expires before the IPv4 fallback, so background jobs never start. A blank
    URL (dev default) and any DSN whose host is `localhost` are rewritten to
    `127.0.0.1`, preserving scheme, userinfo, port, and path. Production sets an
    explicit non-localhost REDIS_URL, which passes through unchanged.
    """
    from urllib.parse import urlsplit, urlunsplit

    url = redis_url or _DEFAULT_REDIS_URL
    parts = urlsplit(url)
    if parts.hostname != "localhost":
        return url
    userinfo = ""
    if parts.username is not None:
        userinfo = parts.username
        if parts.password is not None:
            userinfo += f":{parts.password}"
        userinfo += "@"
    port = f":{parts.port}" if parts.port else ""
    netloc = f"{userinfo}127.0.0.1{port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


async def init_arq_pool(redis_url: str = "") -> None:
    global _arq_pool
    from arq import create_pool
    from arq.connections import RedisSettings

    settings = RedisSettings.from_dsn(resolve_redis_dsn(redis_url))
    _arq_pool = await create_pool(settings)
    logger.info("ARQ Redis pool initialised")


async def close_arq_pool() -> None:
    global _arq_pool
    if _arq_pool:
        await _arq_pool.aclose()
        _arq_pool = None


async def submit_generation(athlete_id: int, dry_run: bool = False, request_id: str = "-",
                            duration_weeks: int | None = None, macrocycle: dict | None = None,
                            coach: dict | None = None, resume_program_id: int | None = None,
                            account_id: int | None = None) -> str:
    """Enqueue one generation. `macrocycle` (PLAN-3e): {"new": True, "weeks": N | None}
    plans a macrocycle and generates its first block; {"id": M} its next block.
    `coach` (COACH-1): `CoachConstraints.to_json()`, JSON-safe for the ARQ payload.
    `resume_program_id` (RESUME-1): continue that draft instead of starting one.
    `account_id` (FEAT-40): the login the spend is charged to; callers run
    `require_budget` for it first."""
    if _arq_pool is None:
        raise RuntimeError("ARQ pool not initialised — is Redis running?")
    # One in-flight generation per athlete — double-clicks otherwise queue N
    # serial paid jobs producing duplicate drafts while the UI polls only the
    # newest (WEB-L2). SET NX + TTL: atomic, and self-releasing if a worker dies.
    await _claim_guard(athlete_id)
    # athlete_id is the job's first positional arg, so ownership travels with the
    # job payload itself — no separate owner key that could race the enqueue or
    # outlive/under-live the job (W-L4).
    try:
        job = await _arq_pool.enqueue_job("run_generation", athlete_id, dry_run=dry_run, request_id=request_id,
                                          duration_weeks=duration_weeks, macrocycle=macrocycle, coach=coach,
                                          resume_program_id=resume_program_id, account_id=account_id)
        if job is None:   # arq returns None only for a duplicate _job_id, which this never passes
            raise RuntimeError("ARQ did not enqueue the generation job")
    except BaseException:
        # No job exists to release the guard via the status poll — without this
        # the athlete is locked out for the full TTL (audit2-L5). BaseException:
        # a cancelled request (CancelledError) leaked it too (audit3-L3). The
        # delete itself is guarded so a Redis outage doesn't mask the original
        # error; the TTL remains the backstop.
        try:
            await _arq_pool.delete(_inflight_key(athlete_id))
        except Exception as cleanup_err:
            logger.warning(f"In-flight guard cleanup failed (TTL will expire it): {cleanup_err}")
        raise
    # Stamp the guard with THIS job's id (refreshing the TTL) so a terminal
    # status poll of an OLD job can't release the guard a NEW job holds
    # (audit5 web-L3).
    try:
        await _arq_pool.set(_inflight_key(athlete_id), job.job_id, ex=INFLIGHT_TTL_SECONDS)
    except Exception as e:
        logger.warning(f"Could not stamp in-flight guard with job id (TTL still applies): {e}")
    logger.info(f"Job {job.job_id}: submitted for athlete {athlete_id} (dry_run={dry_run})")
    return job.job_id


async def submit_session_regeneration(athlete_id: int, program_id: int, week: int, day: int,
                                     note: str | None = None, request_id: str = "-",
                                     account_id: int | None = None) -> str:
    """FEAT-1: enqueue one session's regenerate. It holds the same per-athlete
    in-flight guard as a program generation — one paid job at a time — and
    athlete_id is again the first positional arg (ownership, W-L4). `account_id`
    as in `submit_generation`."""
    if _arq_pool is None:
        raise RuntimeError("ARQ pool not initialised — is Redis running?")
    await _claim_guard(athlete_id)
    try:
        job = await _arq_pool.enqueue_job("run_session_regeneration", athlete_id, program_id, week, day,
                                          note=note, request_id=request_id, account_id=account_id)
        if job is None:
            raise RuntimeError("ARQ did not enqueue the regenerate job")
    except BaseException:
        try:
            await _arq_pool.delete(_inflight_key(athlete_id))
        except Exception as cleanup_err:
            logger.warning(f"In-flight guard cleanup failed (TTL will expire it): {cleanup_err}")
        raise
    try:
        await _arq_pool.set(_inflight_key(athlete_id), job.job_id, ex=INFLIGHT_TTL_SECONDS)
    except Exception as e:
        logger.warning(f"Could not stamp in-flight guard with job id (TTL still applies): {e}")
    logger.info(f"Job {job.job_id}: regenerate W{week}D{day} of program {program_id} (athlete {athlete_id})")
    return job.job_id


async def generation_running(athlete_id: int) -> bool:
    """True while the athlete's in-flight guard names a queued or running ARQ
    job (BUG-10). The guard alone isn't enough: it outlives a finished job until
    the next status poll (or its TTL), and a stale guard must not block deletes.
    Fails open — with Redis unreachable no generation can be running either."""
    job_id = await get_inflight_job_id(athlete_id)
    if not job_id or _arq_pool is None:
        return False
    try:
        from arq.jobs import Job, JobStatus
        status = await Job(job_id, _arq_pool).status()
    except Exception as e:
        logger.warning(f"In-flight job status lookup failed for athlete {athlete_id}: {e}")
        return False
    return status in (JobStatus.queued, JobStatus.deferred, JobStatus.in_progress)


def _regeneration_slot(info) -> dict | None:
    """The {"program_id", "week", "day"} a session-regenerate job works on, from
    the job's own enqueue payload; None for any other job."""
    if info is None or getattr(info, "function", None) != "run_session_regeneration" or len(info.args) < 4:
        return None
    _athlete_id, program_id, week, day = info.args[:4]
    return {"program_id": program_id, "week": week, "day": day}


async def running_regeneration(athlete_id: int) -> dict | None:
    """The session the athlete's queued or running job is regenerating, or None
    when there is no such job or it is a program generation (BUG-42, BUG-48).
    Fails open like `generation_running`."""
    job_id = await get_inflight_job_id(athlete_id)
    if not job_id or _arq_pool is None:
        return None
    try:
        from arq.jobs import Job, JobStatus
        job = Job(job_id, _arq_pool)
        slot = _regeneration_slot(await job.info())
        if slot is None:
            return None
        status = await job.status()
    except Exception as e:
        logger.warning(f"In-flight regenerate lookup failed for athlete {athlete_id}: {e}")
        return None
    return slot if status in (JobStatus.queued, JobStatus.deferred, JobStatus.in_progress) else None


async def get_inflight_job_id(athlete_id: int) -> str | None:
    """Return the athlete's in-flight generation job id, if there is one.

    Lets the generate page resume polling after the athlete navigates away and
    comes back — otherwise a running job is invisible until it finishes.
    """
    if _arq_pool is None:
        return None
    try:
        held = await _arq_pool.get(_inflight_key(athlete_id))
    except Exception as e:
        logger.warning(f"In-flight lookup failed for athlete {athlete_id}: {e}")
        return None
    job_id = held.decode() if isinstance(held, bytes) else held
    # submit_generation claims the guard with "1" and only then stamps the real
    # job id, so a bare "1" means there is nothing pollable yet.
    return job_id if job_id and job_id != "1" else None


# PERF-17: the worker reports a running generation's progress here, so a status
# poll reads one key instead of aggregating the draft's sessions and log rows.
# The TTL outlives a few missed reports; past it the poll asks the database.
PROGRESS_REFRESH_SECONDS = 3
PROGRESS_TTL_SECONDS = 30


def _progress_key(job_id: str) -> str:
    return f"gen_progress:{job_id}"


async def get_progress(job_id: str) -> dict | None:
    """The worker's last report for a running job, in the shape of
    `queries.program.generation_progress`: {} before the draft exists, None when
    there is no report (job still queued, Redis down)."""
    if _arq_pool is None:
        return None
    try:
        report = await _arq_pool.get(_progress_key(job_id))
        return json.loads(report) if report else None
    except Exception as e:
        logger.warning(f"Progress lookup failed for job {job_id}: {e}")
        return None


# A live worker with nothing else to do takes a job within a second; the slack also
# covers the moment between a worker's health key expiring and its next write.
WORKER_PICKUP_GRACE_SECONDS = 15


async def _waiting_for_worker(enqueued_at) -> bool:
    """Whether a queued job sits there because no worker is running (UX-50): it has
    waited a while and arq's worker health key is gone. A job behind another
    run is not that. False when unsure."""
    assert _arq_pool is not None
    try:
        if (datetime.now(UTC) - enqueued_at).total_seconds() < WORKER_PICKUP_GRACE_SECONDS:
            return False
        from arq.constants import default_queue_name, health_check_key_suffix
        return await _arq_pool.get(default_queue_name + health_check_key_suffix) is None
    except Exception as e:
        logger.warning(f"Worker health lookup failed: {e}")
        return False


async def get_job_status(job_id: str, athlete_id: int) -> dict:
    """Return a normalised job dict.  Returns a 'failed / not found' sentinel on any error.

    A session regenerate (FEAT-1) carries `regen` in every state — its program,
    week and day, plus the outcome once it finished — so a reader can tell it
    from a program generation, which never has the key (BUG-48)."""
    _not_found = {"status": "failed", "error": "Job not found", "program_id": None, "duration_seconds": None}

    if _arq_pool is None:
        return _not_found

    from arq.jobs import Job, JobStatus
    job = Job(job_id, _arq_pool)

    # Ownership check — read the athlete_id from the job's own embedded args
    # (info().args[0]), which is set atomically at enqueue time.
    info = await job.info()
    if info is None or not info.args or int(info.args[0]) != athlete_id:
        logger.warning(f"Status poll for unknown/unauthorized job {job_id} by athlete {athlete_id}")
        return _not_found

    status = await job.status()
    slot = _regeneration_slot(info)
    regen_key = {"regen": slot} if slot else {}

    if status in (JobStatus.queued, JobStatus.deferred, JobStatus.in_progress):
        waiting = status != JobStatus.in_progress and await _waiting_for_worker(getattr(info, "enqueue_time", None))
        return {"status": "running", "program_id": None, "error": None, "duration_seconds": None, **regen_key,
                **({"no_worker": True} if waiting else {})}

    # Terminal state (complete/expired/not_found) with ownership verified —
    # release the in-flight guard so the athlete can generate again (WEB-L2),
    # but only if THIS job still holds it: an old job's terminal poll must not
    # free the guard a newer in-flight job now owns (audit5 web-L3).
    held = await _arq_pool.get(_inflight_key(athlete_id))
    held_id = held.decode() if isinstance(held, bytes) else held
    if held_id is None or held_id == job_id:
        await _arq_pool.delete(_inflight_key(athlete_id))

    if status == JobStatus.complete:
        try:
            result = await job.result(timeout=None)
            program_id = result.get("program_id")
            regen = result.get("regen")
            if regen is not None:
                # FEAT-1: a single-session regenerate reports its own outcome
                return {
                    "status": "done" if regen.get("ok") else "failed",
                    "program_id": program_id,
                    "error": regen.get("error"),
                    "regen": {**(slot or {}), **regen},
                    "duration_seconds": result.get("duration_seconds"),
                }
            # orchestrator.run returns None on failure and the ARQ job still
            # completes normally, so a failed (fully paid) run reported as
            # "done" with no program_id — which the template paints as the green
            # "✓ Program generated / Dry run complete" banner (WEB-L11). Only a
            # dry run legitimately produces no program; dry_run comes from the
            # job's own enqueue payload, the same source as the ownership check.
            dry_run = bool((getattr(info, "kwargs", None) or {}).get("dry_run"))
            if program_id is None and not dry_run:
                logger.error(f"Job {job_id} completed without a program (generation failed)")
                return {
                    "status": "failed",
                    "program_id": None,
                    "error": "Program generation failed. Check server logs for details.",
                    "duration_seconds": result.get("duration_seconds"),
                }
            if result.get("continued_job_id"):
                # GEN-4: the time limit stopped it and the worker queued a resume
                # — keep the page polling, on the new job
                return {
                    "status": "running",
                    "job_id": result["continued_job_id"],
                    "continued": True,
                    "program_id": program_id,
                    "error": None,
                    "duration_seconds": result.get("duration_seconds"),
                }
            return {
                "status": "done",
                "program_id": program_id,
                "error": None,
                "duration_seconds": result.get("duration_seconds"),
            }
        except Exception as e:
            logger.error(f"Job {job_id} failed: {e}")
            what = "The session regenerate" if slot else "Program generation"
            return {
                "status": "failed",
                "program_id": None,
                "error": f"{what} failed. Check server logs for details.",
                "duration_seconds": None,
                **regen_key,
            }

    # JobStatus.not_found or expired
    return _not_found
