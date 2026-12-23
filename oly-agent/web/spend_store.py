# web/spend_store.py
"""Persist what a worker job paid to `llm_spend` (FEAT-40).

Sync psycopg2, on the job's own thread and its own connection: the ledger
(`shared/spend.py`) stays free of the web layer, and the pipeline never learns
that its spend is being stored.
"""

import contextlib
import logging
import time
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Each id is looked up, not inserted as given: a program or athlete deleted while
# the job ran must cost the row its reference, not the whole record.
_INSERT = """
    INSERT INTO llm_spend (account_id, athlete_id, program_id, job_id, role, model, provider, calls,
                           input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens, usd, billed)
    VALUES ((SELECT id FROM athletes WHERE id = %(account_id)s), (SELECT id FROM athletes WHERE id = %(athlete_id)s),
            (SELECT id FROM generated_programs WHERE id = %(program_id)s), %(job_id)s, %(role)s, %(model)s,
            %(provider)s, %(calls)s, %(input_tokens)s, %(output_tokens)s, %(cache_read_tokens)s,
            %(cache_creation_tokens)s, %(usd)s, %(billed)s)
"""

# A failed run returns no id but leaves its draft. Generated programs carry the
# resume record (RESUME-1), imported ones don't.
_DRAFT_OF_THIS_JOB = """
    SELECT id FROM generated_programs
     WHERE athlete_id = %s AND generation_params ? 'resume'
       AND created_at >= now()::timestamp - make_interval(secs => %s)
     ORDER BY id DESC LIMIT 1
"""


@dataclass
class PaidJob:
    """Who a job is for. `account_id` is the login that started it — whose budget
    it counts against; a job without one (queued before FEAT-40) is charged to
    the athlete. Set `program_id` once it is known."""
    athlete_id: int
    account_id: int | None = None
    job_id: str | None = None
    program_id: int | None = None


def save(rows: list[dict], job: PaidJob, *, started: float) -> None:
    """Store `SpendLedger.rows()`. `started` is the job's start on
    `time.monotonic()`, to find the draft of a run that failed; it is read after
    connecting, which can take seconds. Raises on a database error."""
    from shared.config import Settings
    from shared.db import fetch_one, get_connection
    settings = Settings()
    conn = get_connection(settings.database_url)
    try:
        program_id = job.program_id
        if program_id is None:
            draft = fetch_one(conn, _DRAFT_OF_THIS_JOB, (job.athlete_id, time.monotonic() - started + 1))
            program_id = draft["id"] if draft else None
        with conn.cursor() as cur:
            for row in rows:
                cur.execute(_INSERT, {
                    **row, "account_id": job.account_id or job.athlete_id, "athlete_id": job.athlete_id,
                    "program_id": program_id, "job_id": job.job_id,
                    "provider": settings.embedding_provider if row["kind"] == "embedding" else settings.llm_provider,
                    "billed": not (row["estimated_calls"] or row["unpriced_calls"])})
        conn.commit()
    finally:
        conn.close()


@contextlib.contextmanager
def recording(job: PaidJob):
    """Keep a ledger open around a job and store it however the job ends:
    success, failure, time limit or run-stop (a BaseException). Enter it on the
    job's own thread, so a job ARQ has already cancelled still records what its
    thread went on to spend. Failing to store it is logged, never raised."""
    from shared import spend
    start = time.monotonic()
    with spend.track() as ledger:
        try:
            yield job
        finally:
            rows = ledger.rows()
            if rows:
                try:
                    save(rows, job, started=start)
                except Exception as e:
                    logger.error(f"Could not store the spend of job {job.job_id} (athlete {job.athlete_id}, "
                                 f"${ledger.totals()['usd']:.4f}): {e}")
