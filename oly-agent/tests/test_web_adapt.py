# tests/test_web_adapt.py
"""
TEST-10: the write path of a re-dose (web/queries/adapt.py) — which rows it may
touch, what the route writes, and that a used set of logs isn't offered twice.
No DB: `FakeConn` answers the reads. The SQL itself runs in test_web_sql.py.
"""

import asyncio
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from redose import RowChange
from tests.factories import FakeConn, web_client
from web.queries import adapt


def _run(coro):
    return asyncio.run(coro)


def _change(rid, week=2, day=1, **kw):
    return RowChange(**{"id": rid, "week_number": week, "day_number": day, "exercise_name": "Snatch",
                        "old_pct": 80.0, "new_pct": 77.0, "old_sets": 5, "new_sets": 4,
                        "old_kg": 80.0, "new_kg": 77.0, **kw})


def _row(rid, week, name="Snatch", ref="snatch", pct=80, sets=5, reps="2", kg=80, complex_id=None):
    return {"id": rid, "exercise_name": name, "sets": sets, "reps": reps, "intensity_pct": Decimal(pct),
            "intensity_reference": ref, "absolute_weight_kg": Decimal(kg), "complex_id": complex_id,
            "week_number": week, "day_number": 1}


_PROGRAM = {"id": 5, "athlete_id": 1, "status": "active", "phase": "accumulation", "generation_params": {}}


# ── apply_changes ────────────────────────────────────────────────────────────

def _answer_ids(writable):
    """What `UPDATE … RETURNING se.id` gives back, one id or a batch per call."""
    def rows(*args):
        ids = [i for a in args for i in (a if isinstance(a, (list, tuple)) else [a]) if isinstance(i, int)]
        return [{"id": i} for i in writable if i in ids]
    return rows


def test_apply_counts_only_the_rows_the_guard_let_through():
    """Row 903 was logged between the preview and the write."""
    conn = FakeConn((r"UPDATE session_exercises", _answer_ids([901, 902])))
    assert _run(adapt.apply_changes(conn, 5, [_change(901), _change(902), _change(903)])) == 2


def test_every_write_is_guarded_by_the_program_and_the_log():
    conn = FakeConn()
    _run(adapt.apply_changes(conn, 5, [_change(901), _change(902)]))
    writes = conn.sent(r"\bUPDATE\b")
    assert writes
    for sql, args in writes:
        assert "session_exercises" in sql and "status = 'active'" in sql
        assert "NOT EXISTS" in sql and "training_logs" in sql       # an unlogged session only
        assert 5 in args                                            # this program only


def test_applying_nothing_writes_nothing():
    conn = FakeConn()
    assert _run(adapt.apply_changes(conn, 5, [])) == 0
    assert not conn.sent(r"UPDATE session_exercises")


# ── preview ──────────────────────────────────────────────────────────────────

def _hot_logs(first_id, n=4):
    """`n` logged sessions two RPE points over target, with misses."""
    return [{"log_id": first_id + i, "session_id": 100 + i, "deviation": Decimal("2.0"),
             "make_rate": Decimal("0.60")} for i in range(n)]


def _preview(program, *, logs, rows=None, snatch=100.0):
    asked = {}

    def answer_logs(*args):
        asked["after"] = args[1]
        return [r for r in logs if r["log_id"] > args[1]]

    # the rows' own query names training_logs too (NOT EXISTS), so it goes first
    conn = FakeConn((r"FROM session_exercises", rows if rows is not None else [_row(901, 3), _row(902, 4)]),
                    (r"FROM training_logs", answer_logs))
    with patch("web.queries.adapt.effective_maxes", new=AsyncMock(return_value={"snatch": snatch})):
        return _run(adapt.preview(conn, program)), conn, asked


def test_only_an_active_program_with_unlogged_sessions_is_previewed():
    for status in ("draft", "completed", "abandoned", "superseded"):
        found, conn, _ = _preview({**_PROGRAM, "status": status}, logs=_hot_logs(10))
        assert found == {"maxes": None, "adapt": None} and not conn.calls, status
    found, _, _ = _preview(_PROGRAM, logs=_hot_logs(10), rows=[])
    assert found == {"maxes": None, "adapt": None}


def test_hot_logs_offer_a_cut_that_names_the_last_log_it_used():
    found, _, asked = _preview(_PROGRAM, logs=_hot_logs(10))
    assert found["maxes"] is None                                   # the loads match the maxes
    assert found["adapt"]["through_log_id"] == 13 and asked["after"] == 0
    assert {c.id for c in found["adapt"]["changes"]} == {901, 902} and found["adapt"]["sessions"] == 2
    for c in found["adapt"]["changes"]:                             # cuts only
        assert c.new_pct <= c.old_pct and c.new_sets <= c.old_sets
        assert (c.new_pct, c.new_sets) != (c.old_pct, c.old_sets)


def test_logs_already_used_are_not_offered_again():
    used = {"adaptations": [{"through_log_id": 7}, {"through_log_id": 13}, {}]}
    found, _, asked = _preview({**_PROGRAM, "generation_params": used}, logs=_hot_logs(10))
    assert asked["after"] == 13 and found["adapt"] is None
    # new hot sessions after it are
    found, _, _ = _preview({**_PROGRAM, "generation_params": used}, logs=_hot_logs(14))
    assert found["adapt"]["through_log_id"] == 17


def test_a_new_max_is_offered_apart_from_the_logs():
    found, _, _ = _preview(_PROGRAM, logs=[], snatch=110.0)
    assert found["adapt"] is None
    assert [(c.id, c.old_kg, c.new_kg, c.new_pct) for c in found["maxes"]["changes"]] == [
        (901, 80.0, 88.0, 80.0), (902, 80.0, 88.0, 80.0)]


def test_a_complex_row_carries_its_definition():
    """BUG-27: without it "Snatch + Overhead Squat" is judged by its name."""
    definition = {"id": 7, "name": "Snatch + Overhead Squat", "intensity_reference": "snatch",
                  "exercises_ordered": [{"name": "Snatch", "reps": 1}, {"name": "Overhead Squat", "reps": 2}]}
    conn = FakeConn((r"FROM exercise_complexes", [definition]),
                    (r"FROM session_exercises", [_row(901, 3), _row(902, 3, definition["name"], complex_id=7)]))
    plain, complex_row = _run(adapt.remaining_rows(conn, 5))
    assert complex_row["complex"] == definition and not plain.get("complex")


# ── record ───────────────────────────────────────────────────────────────────

def test_record_appends_the_log_mark_to_the_right_list():
    from redose import Adaptation
    conn = FakeConn()
    cut = Adaptation(intensity_delta=-3.0, volume_delta=-0.1, labels=["RPE high"], logged_sessions=4,
                     avg_rpe_deviation=2.0, avg_make_rate=0.6)
    _run(adapt.record(conn, 5, [_change(901), _change(902, week=3)], adaptation=cut, through_log_id=13))
    _run(adapt.record(conn, 5, [_change(901)]))
    (cut_sql, cut_args), (max_sql, max_args) = conn.sent(r"UPDATE generated_programs")
    [entry] = cut_args[1]                                           # a list: `||` appends it whole
    assert "adaptations" in cut_sql and "maxes_updates" not in cut_sql
    assert (entry["through_log_id"], entry["rows"], entry["sessions"]) == (13, 2, 2)
    assert (entry["intensity_delta"], entry["volume_delta"]) == (-3.0, -0.1)
    # what is recorded is what the next preview reads
    assert adapt._last_adapted_log_id({"generation_params": {"adaptations": [entry]}}) == 13
    assert "maxes_updates" in max_sql and "through_log_id" not in max_args[1][0]


# ── the route ────────────────────────────────────────────────────────────────

@pytest.fixture
def client():
    from web.deps import limiter
    was, limiter.enabled = limiter.enabled, False
    yield web_client({"athlete_id": 1, "athlete_name": "T"})
    limiter.enabled = was


def test_the_route_writes_a_fresh_preview_never_the_posted_one(client):
    from redose import Adaptation
    fresh, cut = _change(901), Adaptation(-3.0, -0.1)
    found = {"maxes": None, "adapt": {"changes": [fresh], "lines": [], "sessions": 1, "adaptation": cut,
                                      "through_log_id": 13}}
    with patch("web.queries.program.get_program", new=AsyncMock(return_value=dict(_PROGRAM))), \
         patch("web.queries.adapt.preview", new=AsyncMock(return_value=found)) as preview, \
         patch("web.queries.adapt.apply_changes", new=AsyncMock(return_value=1)) as apply, \
         patch("web.queries.adapt.record", new=AsyncMock()) as record:
        r = client.post("/program/5/adapt", data={"id": "999", "new_kg": "300", "through_log_id": "1"})
    assert r.status_code == 200 and preview.await_count == 1
    assert apply.await_args.args[1:] == (5, [fresh])
    assert record.await_args.kwargs == {"adaptation": cut, "through_log_id": 13}


def test_another_athletes_program_is_neither_read_nor_written(client):
    with patch("web.queries.program.get_program", new=AsyncMock(return_value={**_PROGRAM, "athlete_id": 2})), \
         patch("web.queries.adapt.preview", new=AsyncMock()) as preview, \
         patch("web.queries.adapt.apply_changes", new=AsyncMock()) as apply:
        for path in ("adapt", "redose-maxes"):
            assert client.post(f"/program/5/{path}").status_code == 404
    assert not preview.called and not apply.called
