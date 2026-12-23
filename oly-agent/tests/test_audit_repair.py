"""GEN-2: audit-driven repair — target selection, acceptance, and the orchestrator round."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from audit_repair import accept, repair_targets
from program_audit import SessionPlan

from shared.config import Settings


def _plan(week, day, target):
    return SessionPlan(week=week, day=day, ceiling=85.0, floor=70.0, is_deload=False, rep_target=target)


def _snatch(sets, reps=2, pct=80):
    return {"exercise_name": "Snatch", "sets": sets, "reps": reps, "intensity_pct": pct,
            "intensity_reference": "snatch"}


def _err(check, week=None, day=None, message="x", exercise=None):
    return {"severity": "error", "check": check, "week": week, "day": day, "message": message,
            "exercise": exercise}


def test_slots_first_then_the_week_session_furthest_from_its_target():
    plans = [_plan(1, 1, 10), _plan(1, 2, 10), _plan(2, 1, 10), _plan(2, 2, 10)]
    sessions = [{"week": 2, "day": 1, "exercises": [_snatch(6)]},      # 12 reps: +20 %
                {"week": 2, "day": 2, "exercises": [_snatch(15)]}]     # 30 reps: +200 %
    report = {"findings": [_err("weekly_volume", 2, message="42 vs 20"), _err("slots", 1, 2),
                           _err("citations", 1, 1), {"severity": "warning", "check": "slots", "week": 1, "day": 1}]}
    targets = repair_targets(report, sessions, plans)
    assert [(w, d) for w, d, _ in targets] == [(1, 2), (2, 2)]
    assert "stored empty" in targets[0][2]
    assert "fewer competition-lift reps" in targets[1][2] and "42 vs 20" in targets[1][2]


def test_targets_are_capped_and_deduplicated():
    report = {"findings": [_err("slots", 1, d) for d in (1, 1, 2, 3)]}
    assert [(w, d) for w, d, _ in repair_targets(report, [], [], max_sessions=2)] == [(1, 1), (1, 2)]


def test_accept_only_fewer_errors_and_none_new():
    before = {"findings": [_err("slots", 1, 2), _err("weekly_volume", 2)]}
    assert accept(before, {"findings": [_err("weekly_volume", 2)]})
    assert not accept(before, before)
    assert not accept(before, {"findings": [_err("intensity", 1, 2, exercise="Snatch")]})
    assert not accept(before, None)


# ── the orchestrator round ───────────────────────────────────────────────────

def _g():
    from week_scheduler import GenerationRun, SpendGuard
    template = SimpleNamespace(day_number=2, label="Clean day", primary_movement="clean")
    return GenerationRun(
        settings=Settings(), program_id=50, athlete_context=SimpleNamespace(level="intermediate", athlete={}),
        program_plan=SimpleNamespace(session_templates=[template]),
        retrieval_context=SimpleNamespace(available_exercises=[], fault_exercises={}),
        effective_maxes={}, exercise_lookup={}, llm_client=None, vector_loader=None, deadline=None,
        cost_limit=1.0, spend=SpendGuard(1.0))


def _repair(after_reports, candidate_exercises):
    import orchestrator as o
    import week_scheduler as ws
    report = {"findings": [_err("slots", 1, 2)]}
    outcome = SimpleNamespace(sessions=[{"week": 1, "day": 2, "session_id": None, "exercises": candidate_exercises}],
                              flagged=[])
    conn = MagicMock()

    def fetch(conn_, sql, params=None):
        return [{"id": 400}] if "MAX(id)" in sql else []
    with patch.object(o, "AUDIT_REPAIR_ENABLED", True), \
         patch.object(o, "session_plans_from_plan", return_value=[_plan(1, 2, 10)]), \
         patch.object(o, "fetch_all", side_effect=fetch), patch.object(ws, "fetch_all", side_effect=fetch), \
         patch.object(o, "load_saved_sessions", return_value=({}, None, [])), \
         patch.object(ws, "schedule_weeks", return_value=[ws.ScheduledWeek(SimpleNamespace(week_number=1), 2)]), \
         patch.object(ws, "run_weeks", return_value=[outcome]) as run_weeks, \
         patch.object(ws.program_store, "insert_session", return_value=(1, [])) as insert, \
         patch.object(o, "_audit_report", side_effect=after_reports), \
         patch.object(o, "execute") as execute, patch.object(ws, "execute", execute):
        current, repaired = o._repair_from_audit(_g(), conn, report, [])
    assert all(slot.exercises == candidate_exercises for slot in repaired.values())
    return current, set(repaired), conn, execute, insert, run_weeks


def test_round_keeps_a_candidate_that_clears_the_error():
    current, repaired, conn, execute, insert, run_weeks = _repair([{"findings": []}], [_snatch(5)])
    assert repaired == {(1, 2)} and current == {"findings": []}
    rg = run_weeks.call_args.args[0]
    assert rg.generate_only == {(1, 2)} and rg.defer_save and "stored empty" in rg.session_notes[(1, 2)]
    assert insert.called and not conn.rollback.called
    supersede = [c for c in execute.call_args_list if "_superseded" in c.args[1]]
    assert supersede[0].args[2] == (50, 1, 2, 0, 400)          # the old attempts, up to before the round


def test_round_rolls_back_a_candidate_that_adds_an_error():
    worse = {"findings": [_err("intensity", 1, 2, exercise="Snatch")]}
    current, repaired, conn, execute, insert, _ = _repair([worse], [_snatch(5, pct=99)])
    assert repaired == set() and current["findings"][0]["check"] == "slots"
    assert conn.rollback.called
    supersede = [c for c in execute.call_args_list if "_superseded" in c.args[1]]
    assert supersede[-1].args[2][:4] == (50, 1, 2, 400)        # the rejected candidate's attempts


def test_round_with_an_empty_candidate_changes_nothing():
    current, repaired, conn, execute, insert, _ = _repair([], [])
    assert repaired == set() and not insert.called


def _repair_two(run_weeks, reports, stored):
    """The round over two empty slots, W1D1 and W1D2; `run_weeks(rg)` stands in for
    generation and `stored` is the program as `conn` holds it."""
    import orchestrator as o
    import week_scheduler as ws
    report = {"findings": [_err("slots", 1, 2), _err("slots", 1, 1)]}     # unordered on purpose
    g = _g()
    g.program_plan.session_templates.insert(0, SimpleNamespace(day_number=1, label="Snatch day",
                                                               primary_movement="snatch"))
    conn = MagicMock()

    def fetch(conn_, sql, params=None):
        return [{"id": 400}] if "MAX(id)" in sql else []

    def insert(conn_, program_id, w, d, **kw):
        stored[(w, d)] = {"exercises": kw["exercises"]}
        return 1, []

    def rollback():
        stored.clear()
        stored.update(committed)
    committed = dict(stored)
    conn.commit.side_effect = lambda: (committed.clear(), committed.update(stored))
    conn.rollback.side_effect = rollback
    with patch.object(o, "AUDIT_REPAIR_ENABLED", True), \
         patch.object(o, "session_plans_from_plan", return_value=[_plan(1, 1, 10), _plan(1, 2, 10)]), \
         patch.object(o, "fetch_all", side_effect=fetch), patch.object(ws, "fetch_all", side_effect=fetch), \
         patch.object(o, "load_saved_sessions", side_effect=lambda *_: (dict(stored), None, [])), \
         patch.object(ws, "schedule_weeks", return_value=[ws.ScheduledWeek(SimpleNamespace(week_number=1), 2)]), \
         patch.object(ws, "run_weeks", side_effect=lambda rg, *_: run_weeks(rg)), \
         patch.object(ws.program_store, "insert_session", side_effect=insert), \
         patch.object(o, "_audit_report", side_effect=reports), \
         patch.object(o, "execute") as execute, patch.object(ws, "execute", execute):
        current, repaired = o._repair_from_audit(g, conn, report, [])
    assert set(repaired) == set(stored)                 # what the caller is told is what is stored
    superseded = [c.args[2] for c in execute.call_args_list if "_superseded" in c.args[1]]
    return current, set(repaired), superseded


def _outcomes_for(slot):
    return [SimpleNamespace(sessions=[{"week": slot[0], "day": slot[1], "session_id": None,
                                       "exercises": [_snatch(5)]}], flagged=[])]


def test_each_repair_is_generated_against_what_is_stored():
    """BUG-34: D2 was generated beside the new D1 and kept after D1 was rejected."""
    seen = []

    def run_weeks(rg):
        (slot,) = rg.generate_only
        seen.append((slot, sorted(rg.saved_sessions), list(rg.session_notes)))
        return _outcomes_for(slot)
    worse = {"findings": [_err("slots", 1, 2), _err("intensity", 1, 1, exercise="Snatch")]}
    better = {"findings": [_err("slots", 1, 1)]}
    current, repaired, _ = _repair_two(run_weeks, [worse, better], {})
    assert seen == [((1, 1), [], [(1, 1)]), ((1, 2), [], [(1, 2)])]       # the rejected D1 is not shown to D2
    assert repaired == {(1, 2)} and current == better

    seen.clear()
    _, repaired, _ = _repair_two(run_weeks, [{"findings": [_err("slots", 1, 2)]}, {"findings": []}], {})
    assert seen[1] == ((1, 2), [(1, 1)], [(1, 2)]) and repaired == {(1, 1), (1, 2)}     # the kept D1 is


def test_repair_stops_paying_once_no_error_is_left():
    calls = []

    def run_weeks(rg):
        calls.append(rg.generate_only)
        return _outcomes_for(next(iter(rg.generate_only)))
    current, repaired, _ = _repair_two(run_weeks, [{"findings": []}], {})
    assert calls == [{(1, 1)}] and repaired == {(1, 1)} and current == {"findings": []}


def test_an_interrupted_repair_supersedes_its_attempts_and_keeps_the_accepted_one():
    """BUG-32: the attempts are logged as they run; when the round fails after
    one, the slot still holds the old session, so they must not read as final."""
    from shared.llm import LLMRunStop

    for error in (RuntimeError("db"), LLMRunStop("no credit")):
        def run_weeks(rg, error=error):
            (slot,) = rg.generate_only
            if slot == (1, 2):
                raise error
            return _outcomes_for(slot)
        left = {"findings": [_err("slots", 1, 2)]}
        current, repaired, superseded = _repair_two(run_weeks, [left], {})
        assert repaired == {(1, 1)} and current == left                   # committed: the caller must know
        assert superseded[-1][:4] == (50, 1, 2, 400)
        assert superseded[0] == (50, 1, 1, 0, 400) and len(superseded) == 2
