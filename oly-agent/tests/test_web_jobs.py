# tests/test_web_jobs.py
"""
TEST-11: the job queue's edges, on a fake Redis — the GEN-4 continuation (what
counts as stopped by the time limit, the chain it passes on, the guard), and
submitting / running a session regenerate. The guard's lifetime (BUG-39) is
covered in test_web_queries.py.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from tests.factories import FakeRedis
from web import jobs, worker

from shared.constants import GENERATION_MAX_AUTO_RESUMES

GUARD = "gen_inflight:1"


def _continue(redis, state, *, chain=0, progress=0):
    with patch("web.worker._continuation_state", return_value=state) as lookup:
        out = asyncio.run(worker._continue_if_time_limited({"redis": redis}, 1, 42, "r1", chain, progress))
    lookup.assert_called_once_with(42)
    return out


# ── GEN-4: continuing a time-limited run ─────────────────────────────────────

def _state(row):
    conn = MagicMock()
    with patch("shared.db.get_connection", return_value=conn), \
         patch("shared.db.fetch_all", return_value=[row] if row else []):
        out = worker._continuation_state(42)
    conn.close.assert_called_once()
    return out


@pytest.mark.parametrize(("status", "rationale", "stopped"), [
    ("draft", "# Generation Aborted — Time Limit\n\n9 of 24 sessions saved.", True),
    ("draft", "# Rationale Skipped — Time Limit\n", True),
    ("draft", "# Generation Aborted — Cost Limit\n", False),     # it would hit the same limit again
    ("draft", "# Block goals\nMentions a Time Limit", False),
    ("draft", None, False),
    ("active", "# Generation Aborted — Time Limit", False),       # activated meanwhile
])
def test_only_a_time_limited_draft_counts_as_stopped(status, rationale, stopped):
    assert _state({"status": status, "rationale": rationale, "saved": 9}) == (stopped, 9)


def test_a_deleted_draft_is_not_continued():
    assert _state(None) == (False, 0)


def test_the_continuation_counts_the_chain_and_takes_the_guard():
    redis = FakeRedis(**{GUARD: "j1"})
    assert _continue(redis, (True, 12), chain=1, progress=9) == "j2"
    [(args, kwargs)] = redis.enqueued
    assert args == ("run_generation", 1)
    assert kwargs == {"request_id": "r1", "resume_program_id": 42, "chain": 2, "progress": 12,
                      "account_id": None}
    assert redis.store[GUARD] == "j2" and redis.ttl[GUARD] == jobs.INFLIGHT_TTL_SECONDS


def test_the_last_allowed_continuation_runs_and_the_next_does_not():
    last = FakeRedis()
    assert _continue(last, (True, 12), chain=GENERATION_MAX_AUTO_RESUMES - 1, progress=9) == "j2"
    done = FakeRedis(**{GUARD: "j1"})
    assert _continue(done, (True, 15), chain=GENERATION_MAX_AUTO_RESUMES, progress=12) is None
    assert not done.enqueued and done.store[GUARD] == "j1"


def test_a_run_that_saved_nothing_new_is_not_continued():
    for saved, progress in ((9, 9), (8, 9), (0, 0)):
        redis = FakeRedis()
        assert _continue(redis, (True, saved), progress=progress) is None and not redis.enqueued


def test_a_refused_enqueue_or_a_failed_stamp_is_survived():
    refused = FakeRedis(**{GUARD: "j1"})
    refused.next_job_id = None
    assert _continue(refused, (True, 9)) is None and refused.store[GUARD] == "j1"
    unstamped = FakeRedis()
    unstamped.stamp_error = ConnectionError("down")
    assert _continue(unstamped, (True, 9)) == "j2"                 # the job exists: report it


def test_a_continuation_error_never_fails_the_finished_run():
    redis = FakeRedis()
    redis.enqueue_error = ConnectionError("down")
    with patch("orchestrator.run", return_value=42), \
         patch("web.worker._continuation_state", return_value=(True, 9)):
        result = asyncio.run(worker.run_generation({"redis": redis, "job_id": "j1"}, 1))
    assert result["program_id"] == 42 and "continued_job_id" not in result
    assert GUARD not in redis.store                                # and the athlete isn't locked out


# ── FEAT-1: submitting a session regenerate ──────────────────────────────────

def _submit(redis, **kw):
    with patch.object(jobs, "_arq_pool", redis):
        return asyncio.run(jobs.submit_session_regeneration(1, 5, 2, 3, **kw))


def test_a_regenerate_carries_its_slot_and_the_owner_first():
    redis = FakeRedis()
    assert _submit(redis, note="fewer pulls", request_id="r9", account_id=7) == "j2"
    [(args, kwargs)] = redis.enqueued
    assert args == ("run_session_regeneration", 1, 5, 2, 3)        # args[0] is the ownership check
    assert kwargs == {"note": "fewer pulls", "request_id": "r9", "account_id": 7}      # 7: whose budget (FEAT-40)
    assert redis.store[GUARD] == "j2" and redis.ttl[GUARD] == jobs.INFLIGHT_TTL_SECONDS


def test_a_regenerate_without_redis_says_so():
    with pytest.raises(RuntimeError, match="Redis"):
        _submit(None)


@pytest.mark.parametrize("failure", [ConnectionError("down"), asyncio.CancelledError(), None],
                         ids=["redis-error", "cancelled", "not-enqueued"])
def test_a_failed_submit_releases_the_guard(failure):
    redis = FakeRedis()
    redis.enqueue_error = failure
    redis.next_job_id = None
    with pytest.raises(RuntimeError if failure is None else type(failure)):
        _submit(redis)
    assert GUARD not in redis.store


def test_an_unstamped_guard_still_returns_the_job():
    redis = FakeRedis()
    redis.stamp_error = ConnectionError("down")
    assert _submit(redis) == "j2" and redis.store[GUARD] == "1"    # held on the TTL, never by a second job


# ── FEAT-1: running one ──────────────────────────────────────────────────────

def _regenerate(outcome, redis=None):
    seen = {}

    def fake(athlete_id, settings, program_id, week, day, note=None, deadline=None):
        seen.update(slot=(athlete_id, program_id, week, day), note=note, deadline=deadline)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome
    ctx = {"redis": redis, "job_id": "j5"} if redis is not None else {}
    with patch("session_regen.regenerate_session", side_effect=fake):
        return asyncio.run(worker.run_session_regeneration(ctx, 1, 5, 2, 3, note="fewer pulls")), seen


def test_the_worker_passes_the_slot_and_a_deadline_inside_the_job_timeout():
    import time
    before = time.monotonic()
    result, seen = _regenerate({"ok": False, "status": "failed", "error": "no storable session"})
    assert seen["slot"] == (1, 5, 2, 3) and seen["note"] == "fewer pulls"
    assert before < seen["deadline"] < before + worker.JOB_TIMEOUT_SECONDS
    assert result["program_id"] == 5 and result["athlete_id"] == 1 and result["duration_seconds"] >= 0
    assert result["regen"] == {"ok": False, "status": "failed", "error": "no storable session"}


def test_a_crashed_regenerate_releases_the_guard():
    redis = FakeRedis()
    with pytest.raises(ValueError, match="boom"):
        _regenerate(ValueError("boom"), redis)
    assert GUARD not in redis.store


# ── What the page polls ──────────────────────────────────────────────────────

def _status(result, *, held="jid", args=(1,), function="run_generation", kwargs=None, job_status=None):
    from arq.jobs import JobStatus
    info = MagicMock(args=args, kwargs=kwargs or {}, function=function)
    job = MagicMock(info=AsyncMock(return_value=info), result=AsyncMock(return_value=result),
                    status=AsyncMock(return_value=job_status or JobStatus.complete))
    redis = FakeRedis(**({GUARD: held} if held else {}))
    with patch.object(jobs, "_arq_pool", redis), patch("arq.jobs.Job", return_value=job):
        return asyncio.run(jobs.get_job_status("jid", 1)), redis


def test_a_continued_job_hands_the_page_the_new_id():
    out, redis = _status({"program_id": 42, "duration_seconds": 570.0, "continued_job_id": "j2"}, held="j2")
    assert (out["status"], out["job_id"], out["continued"], out["program_id"]) == ("running", "j2", True, 42)
    assert redis.store[GUARD] == "j2"                              # the old job's poll must not free it


def test_a_failed_regenerate_reports_its_own_error_and_frees_the_guard():
    out, redis = _status({"program_id": 5, "duration_seconds": 3.0, "regen": {"ok": False, "error": "no luck"}},
                         args=(1, 5, 2, 3), function="run_session_regeneration")
    assert out["status"] == "failed" and out["error"] == "no luck"
    assert out["regen"]["week"] == 2 and out["regen"]["day"] == 3 and GUARD not in redis.store


def test_an_expired_job_is_not_found_and_frees_the_guard():
    from arq.jobs import JobStatus
    out, redis = _status(None, job_status=JobStatus.not_found)
    assert out["status"] == "failed" and out["error"] == "Job not found" and GUARD not in redis.store
    with patch.object(jobs, "_arq_pool", None):
        assert asyncio.run(jobs.get_job_status("jid", 1))["status"] == "failed"


# ── UX-50: a job no worker will pick up ──────────────────────────────────────

HEALTH = "arq:queue:health-check"


def _queued_status(redis, *, waited=60, status=None, function="run_generation"):
    from datetime import UTC, datetime, timedelta

    from arq.jobs import JobStatus
    args = (1, 5, 2, 3) if function == "run_session_regeneration" else (1,)
    job = MagicMock()
    job.info = AsyncMock(return_value=MagicMock(args=args, function=function,
                                                enqueue_time=datetime.now(UTC) - timedelta(seconds=waited)))
    job.status = AsyncMock(return_value=status or JobStatus.queued)
    with patch.object(jobs, "_arq_pool", redis), patch("arq.jobs.Job", return_value=job):
        return asyncio.run(jobs.get_job_status("j1", 1))


def test_a_queued_job_without_a_worker_says_so():
    from arq.jobs import JobStatus
    assert _queued_status(FakeRedis())["no_worker"] is True
    regen = _queued_status(FakeRedis(), function="run_session_regeneration")
    assert regen["no_worker"] is True and regen["regen"] == {"program_id": 5, "week": 2, "day": 3}
    for fine in (_queued_status(FakeRedis(**{HEALTH: "ok"})),              # a worker is up, busy with another run
                 _queued_status(FakeRedis(), waited=2),                    # only just queued
                 _queued_status(FakeRedis(), status=JobStatus.in_progress)):
        assert fine["status"] == "running" and "no_worker" not in fine


def test_a_failed_health_lookup_is_not_a_missing_worker():
    redis = FakeRedis()
    redis.get = AsyncMock(side_effect=ConnectionError("down"))
    assert "no_worker" not in _queued_status(redis)


def test_the_worker_writes_the_key_the_web_app_reads():
    """The key name and its lifetime are arq's: a changed queue name or default would go unnoticed."""
    from arq.worker import create_worker

    async def build():
        return create_worker(worker.WorkerSettings, redis_pool=MagicMock(), handle_signals=False)
    built = asyncio.run(build())
    assert built.health_check_key == HEALTH and built.health_check_interval == 30


@pytest.mark.parametrize("regen", [None, {"program_id": 5, "week": 2, "day": 3}])
def test_the_pages_say_no_worker_is_running(regen):
    from web.app import templates
    job = {"status": "running", "no_worker": True, **({"regen": regen} if regen else {})}
    context = {"job": job, "job_id": "j1", "program_id": 5, "week": 2, "day": 3}
    result = templates.env.get_template("partials/generate_result.html").render(context)
    assert "The background worker isn't running" in result and "takes a few minutes" not in result
    assert 'hx-trigger="every 3s"' in result                               # it starts as soon as a worker is back
    assert "Waiting to start" in templates.env.get_template("partials/job_pill.html").render(context)
    assert "The background worker isn't running" in \
        templates.env.get_template("partials/session_regen_status.html").render(context)
