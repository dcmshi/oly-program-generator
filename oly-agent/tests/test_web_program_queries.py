# tests/test_web_program_queries.py
"""
TEST-20 / TEST-21: web/queries/program.py and queries/share.build_share_data on
a fake connection — weekly tonnage, completing a program when the macrocycle
re-flow fails, recording a max, and what the shared page may contain.
"""

import asyncio
import json
import re
from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from tests.factories import FakeConn, web_client
from web.queries import program as pq
from web.queries import share as qs


def _run(coro):
    return asyncio.run(coro)


# ── Weekly volume ────────────────────────────────────────────────────────────

def _volume(prescribed, logged):
    conn = FakeConn((r"training_log_exercises", logged), (r"session_exercises", prescribed))
    return _run(pq.get_program_volume_by_week(conn, 5))


def _p(week, sets, reps, kg):
    return {"week_number": week, "sets": sets, "reps": reps, "absolute_weight_kg": Decimal(kg)}


def _l(week, sets, reps, kg):
    return {"week_number": week, "sets_completed": sets, "reps_per_set": reps, "weight_kg": Decimal(kg)}


def test_volume_sums_each_week_on_the_same_per_set_basis():
    out = _volume([_p(2, 4, "3", 100), _p(1, 3, "3,2,1", 100), _p(1, 2, "8-10", 50)],
                  [_l(1, 3, [3, 2, 1], 100), _l(1, 2, [9, 9], 50)])
    assert out == [{"week": 1, "prescribed": 1500, "actual": 1500},     # 3×2×100 + 2×9×50, both sides
                   {"week": 2, "prescribed": 1200, "actual": None}]     # nothing logged: a gap, not 0


def test_volume_skips_what_it_cannot_read():
    assert _volume([], []) == []
    out = _volume([_p(1, 3, "AMRAP", 100), _p(1, 1, "5", 100)],
                  [_l(1, 3, [], 100), _l(1, 3, None, 100), _l(3, 1, [5], 20)])
    # a logged week with nothing prescribed still shows
    assert out == [{"week": 1, "prescribed": 500, "actual": None}, {"week": 3, "prescribed": 0, "actual": 100}]


# ── Completing a program ─────────────────────────────────────────────────────

def _sync_conn():
    conn = MagicMock()
    return conn, patch("shared.db.get_connection", return_value=conn)


def test_a_failed_outcome_commits_nothing_and_closes_the_connection():
    conn, connected = _sync_conn()
    with connected, patch("feedback.compute_outcome", side_effect=ValueError("no logs")), \
         patch("feedback.save_outcome") as save, pytest.raises(ValueError, match="no logs"):
        _run(pq.complete_program(MagicMock(), 5, 1))
    assert not save.called and not conn.commit.called and conn.close.call_count == 1


def test_a_failed_reflow_commits_nothing_and_closes_the_connection():
    conn, connected = _sync_conn()
    with connected, patch("macrocycle.reflow_after_completion", side_effect=RuntimeError("deadlock")), \
         pytest.raises(RuntimeError, match="deadlock"):
        _run(pq.advance_macrocycle(5, "outcome"))
    assert not conn.commit.called and conn.close.call_count == 1


@pytest.fixture
def client():
    from web.deps import limiter
    was, limiter.enabled = limiter.enabled, False
    yield web_client({"athlete_id": 1, "athlete_name": "T"})
    limiter.enabled = was


def _outcome():
    from tests.test_web_routers import _outcome
    return _outcome()


def _complete(client, *, reflow, submit=None):
    program = {"id": 5, "athlete_id": 1, "name": "Block 1", "status": "active", "phase": "accumulation",
               "duration_weeks": 4, "sessions_per_week": 4, "start_date": date(2026, 1, 5), "rationale": None,
               "outcome_summary": None, "macrocycle_id": 3, "macrocycle_block_index": 0, "generation_params": {}}
    with patch("web.queries.program.get_program", new=AsyncMock(return_value=program)), \
         patch("web.queries.program.complete_program", new=AsyncMock(return_value=_outcome())) as completed, \
         patch("web.queries.program.advance_macrocycle", new=AsyncMock(**reflow)), \
         patch("web.jobs.submit_generation", new=AsyncMock(**(submit or {"return_value": "j2"}))) as submitted:
        r = client.post("/program/5/complete")
    completed.assert_awaited_once()
    return r, submitted


def test_completion_survives_a_reflow_failure(client):
    r, submitted = _complete(client, reflow={"side_effect": RuntimeError("deadlock detected")})
    assert r.status_code == 200 and "could not be updated" in r.text
    assert "deadlock" not in r.text and not submitted.called       # no next block on a plan that may be stale


def test_completion_survives_a_failed_or_refused_next_block(client):
    from web.jobs import GenerationInFlightError
    info = {"macrocycle_id": 3, "next_index": 1, "message": "Phase repeated.", "finished": False}
    for error, shown in ((ConnectionError("redis down"), "could not be queued"),
                         (GenerationInFlightError("busy"), "Another generation is running")):
        r, submitted = _complete(client, reflow={"return_value": info}, submit={"side_effect": error})
        assert r.status_code == 200 and shown in r.text and "redis down" not in r.text
        assert submitted.await_args.kwargs["macrocycle"] == {"id": 3}


def test_a_finished_macrocycle_queues_nothing(client):
    info = {"macrocycle_id": 3, "next_index": 4, "message": "", "finished": True}
    r, submitted = _complete(client, reflow={"return_value": info})
    assert r.status_code == 200 and not submitted.called


# ── Recording a max ──────────────────────────────────────────────────────────

@pytest.fixture
def no_exercise_cache():
    with patch.dict(pq._exercise_id_cache, clear=True):
        yield


def _upsert(name, kg, stored=None):
    conn = FakeConn((r"SELECT weight_kg FROM athlete_maxes", [{"weight_kg": Decimal(stored)}] if stored else []),
                    (r"FROM exercises", [{"id": 11, "name": "Snatch"}, {"id": 12, "name": "Clean & Jerk"}]))
    return conn, pq.upsert_athlete_max(conn, 1, name, kg, date(2026, 3, 1))


@pytest.mark.parametrize(("kg", "stored", "expected"), [
    (100.0, None, (True, None)),                 # the first record is a PR
    (102.5, "100.0", (True, 100.0)),
    (100.0, "100.0", (False, 100.0)),            # equalling it isn't
    (95.0, "100.0", (False, 100.0)),
])
def test_upsert_returns_the_pr_flag_and_the_previous_max(no_exercise_cache, kg, stored, expected):
    conn, call = _upsert("snatch", kg, stored)
    assert _run(call) == expected
    [(sql, args)] = conn.sent(r"INSERT INTO athlete_maxes")       # a lower max is still the current one
    assert args[:4] == (1, 11, kg, date(2026, 3, 1))
    assert "ON CONFLICT" in sql and "COALESCE(EXCLUDED.notes" in sql


def test_an_unknown_exercise_is_a_value_error_and_writes_nothing(no_exercise_cache):
    conn = FakeConn()
    with pytest.raises(ValueError, match="not found"):
        _run(pq.upsert_athlete_max(conn, 1, "Sntach", 100.0, date(2026, 3, 1)))
    assert not conn.sent(r"INSERT")


# ── TEST-21: the shared page's data ──────────────────────────────────────────

SOURCES = {7: {"id": 7, "title": "A Book", "author": "An Author", "source_type": "book"},
           8: {"id": 8, "title": "An Article", "author": None, "source_type": "article"}}


def _stored_program(pid, **kw):
    return {"id": pid, "name": f"Block {pid}", "phase": "accumulation", "status": "draft", "duration_weeks": 4,
            "sessions_per_week": 1, "start_date": date(2026, 3, 2), "rationale": "**Why**",
            "generation_params": {"model": "m/x", "coach": {"note": "easy"}, "resume": {"plan": "internal"}},
            "macrocycle_id": None, "macrocycle_block_index": None, **kw}


def _share_conn(programs, *, completed=()):
    """Answers by table, whether build_share_data asks per program or in one batch."""
    def wanted(args):
        return {i for a in args for i in (a if isinstance(a, (list, tuple)) else [a])}

    def sessions(*args):
        return [{"id": p["id"] * 10, "program_id": p["id"], "week_number": 1, "day_number": 1,
                 "session_label": "Snatch", "estimated_duration_minutes": 60, "focus_area": "snatch", "log_id": None}
                for p in programs if p["id"] in wanted(args)]

    def exercises(*args):
        return [{"id": p["id"] * 100, "session_id": p["id"] * 10, "program_id": p["id"], "exercise_order": 1,
                 "exercise_name": "Snatch", "sets": 5, "reps": "2", "intensity_pct": Decimal("75.0"),
                 "intensity_reference": "snatch", "absolute_weight_kg": Decimal("75.0"), "rest_seconds": 120,
                 "rpe_target": Decimal("7.5"), "selection_rationale": "Main lift [C1].", "complex_id": None,
                 "notes": None} for p in programs if p["id"] * 10 in wanted(args) or p["id"] in wanted(args)]

    def attempts(*args):
        return [{"program_id": p["id"], "week_number": 1, "day_number": 1, "outcome": "success",
                 "retrieval_set": [{"label": "C1", "source_id": 7 if p["id"] == 40 else 8},
                                   {"label": "C2", "source_id": 99}]}          # a source deleted since
                for p in programs if p["id"] in wanted(args)]

    def costs(*args):
        rows = [{"cost": Decimal("0.25") if p["id"] == 40 else None, "program_id": p["id"]}
                for p in programs if p["id"] in wanted(args)]
        return rows or [{"cost": None}]

    return FakeConn(
        (r"SUM\(\s*(?:gl\.)?estimated_cost_usd", costs),
        (r"FROM generation_log", attempts),
        (r"FROM sources", lambda ids: [SOURCES[i] for i in ids if i in SOURCES]),
        (r"FROM athlete_maxes", [{"name": "Snatch", "weight_kg": Decimal("100.0")}]),
        (r"FROM macrocycles", [{"id": 3, "blocks": [{"phase": "accumulation", "weeks": 4}]}]),
        (r"FROM generated_programs.*status = 'completed'", list(completed)),
        (r"FROM generated_programs", lambda athlete, ids: [p for p in programs if p["id"] in ids]),
        (r"FROM session_exercises", exercises),
        (r"FROM program_sessions", sessions),
        (r"FROM athletes", [{"id": 1, "session_version": 0, "is_admin": False,"name": "Sam", "level": "advanced", "bodyweight_kg": Decimal("81.0"),
                             "weight_class": "81", "training_age_years": Decimal("3.5"), "sessions_per_week": 4,
                             "technical_faults": ["early_arm_bend"], "email": "sam@example.com",
                             "date_of_birth": date(1990, 2, 3), "injuries": "left knee", "username": "sam"}]),
    )


def _share(conn, ids):
    return _run(qs.build_share_data(conn, 1, ids))


def test_share_data_keeps_the_asked_order_and_each_programs_own_sources_and_cost():
    data = _share(_share_conn([_stored_program(40), _stored_program(41)]), [41, 40, 41])
    assert [p["id"] for p in data["programs"]] == [41, 40]          # asked order, duplicates dropped
    by_id = {p["id"]: p for p in data["programs"]}
    assert (by_id[40]["generation_cost_usd"], by_id[41]["generation_cost_usd"]) == (0.25, 0.0)
    # a label whose source is gone is left out, not shown untitled
    assert by_id[40]["sessions"][0]["sources"] == {"C1": {"title": "A Book", "author": "An Author", "type": "book"}}
    assert by_id[41]["sessions"][0]["sources"]["C1"]["title"] == "An Article"
    assert by_id[40]["coach"] == {"note": "easy"} and by_id[40]["model"] == "m/x"
    [ex] = by_id[40]["sessions"][0]["exercises"]
    assert (ex["sets"], ex["reps"], ex["absolute_weight_kg"], ex["is_warmup"]) == (5, "2", 75.0, False)
    json.dumps(data)                                                # no Decimal or date left for tojson


def test_share_data_with_a_macrocycle_and_a_previous_block():
    programs = [_stored_program(40, macrocycle_id=3, macrocycle_block_index=0)]
    done = {"name": "Old block", "duration_weeks": 4, "outcome_summary": {"adherence_pct": 91.7}}
    data = _share(_share_conn(programs, completed=[done]), [40])
    assert data["programs"][0]["macrocycle"] == {"blocks": [{"phase": "accumulation", "weeks": 4}]}
    assert data["previous"] == {"name": "Old block", "duration_weeks": 4, "adherence_pct": 91.7}
    assert _share(_share_conn([_stored_program(40, start_date=None)]), [40])["programs"][0]["start_date"] is None


def test_share_data_holds_nothing_private():
    text = json.dumps(_share(_share_conn([_stored_program(40)]), [40]))
    for private in ("sam@example.com", "1990", "left knee", "username", "internal"):
        assert private not in text, private


def test_one_foreign_id_refuses_the_whole_page(client):
    conn = _share_conn([_stored_program(40)])                       # 99 belongs to someone else
    assert _share(conn, [40, 99]) is None
    mixed = web_client({"athlete_id": 1}, conn=conn)
    try:
        assert mixed.get("/program/share.html", params=[("ids", 40), ("ids", 99)]).status_code == 404
    finally:
        web_client({"athlete_id": 1}, conn=MagicMock())             # hand the override back


def test_the_shared_page_makes_no_requests(client):
    data = _share(_share_conn([_stored_program(40), _stored_program(41)]), [40, 41])
    with patch("web.queries.share.build_share_data", new=AsyncMock(return_value=data)), \
         patch("web.queries.dashboard.get_athlete_timezone", new=AsyncMock(return_value="UTC")):
        r = client.get("/program/share.html", params=[("ids", 40), ("ids", 41)])
        too_many = client.get("/program/share.html", params=[("ids", i) for i in range(qs.MAX_SHARED_PROGRAMS + 1)])
    assert r.status_code == 200 and too_many.status_code == 422
    assert not re.findall(r"""(?:src|href)\s*=\s*["'](?:https?:)?//|url\(['"]?https?:|@import|fetch\(""", r.text)
    assert "A Book" in r.text
