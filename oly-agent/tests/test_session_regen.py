"""FEAT-1: regenerate one session (session_regen.py) and its prompt section."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import session_regen as sr
import week_scheduler as ws
from max_test import MAX_TEST_LABEL

from shared.config import Settings

_PROGRAM = {"athlete_id": 1, "status": "active",
            "generation_params": {"resume": {"coach": None, "plan": {"anchor_scheme": "waves"}}}}


def _fetch_all(program=_PROGRAM, session=None, logged_meanwhile=False):
    session = session or {"id": 77, "session_label": "Snatch day", "logged": False}

    def fake(conn, sql, params=None):
        if "FOR UPDATE" in sql:                    # the re-check just before the swap
            return [{"id": 77, "logged": logged_meanwhile}]
        if "FROM generated_programs" in sql:
            return [program] if program else []
        if "MAX(id)" in sql:
            return [{"id": 400}]
        if "SUM(estimated_cost_usd)" in sql:
            assert params == (50, 3, 2, 400)       # this run's attempts at the slot only
            return [{"spent": 0.0345}]
        if "FROM program_sessions ps WHERE" in sql:
            return [session] if session else []
        return []
    return fake


def _run(outcome_sessions, flagged=(), run_error=None, insert_error=None, **kw):
    """regenerate_session with every collaborator stubbed; returns (result, execute mock)."""
    template = SimpleNamespace(day_number=2, label="Clean day", primary_movement="clean")
    plan = SimpleNamespace(phase="accumulation", session_templates=[template])
    outcome = SimpleNamespace(sessions=outcome_sessions, flagged=list(flagged))
    ctx = SimpleNamespace(athlete={"cost_limit_usd": None}, maxes={"snatch": 100.0}, active_goal=None)
    old = {"exercises": [{"exercise_name": "Snatch", "sets": 3, "reps": 2, "intensity_pct": 80}]}
    fetch = MagicMock(side_effect=_fetch_all(**kw))
    with patch.object(sr, "get_connection", return_value=MagicMock()), \
         patch.object(sr, "fetch_all", fetch), patch.object(ws, "fetch_all", fetch), \
         patch.object(sr, "make_vector_loader", return_value=None), \
         patch.object(sr.program_store, "exercise_lookup", return_value={}), \
         patch.object(sr.program_store, "insert_session", return_value=(901, []), side_effect=insert_error) as insert, \
         patch.object(sr, "assess", return_value=ctx), \
         patch.object(sr, "apply_constraints", side_effect=lambda c, _k: c), \
         patch.object(sr, "plan_or_resume", return_value=(plan, None)), \
         patch.object(sr, "load_saved_sessions", return_value=({(3, 2): old}, None, [])), \
         patch.object(sr, "retrieve", return_value=MagicMock(available_exercises=[], fault_exercises={})), \
         patch.object(sr, "create_llm_client", return_value=None), \
         patch.object(ws, "schedule_weeks", return_value=[ws.ScheduledWeek(SimpleNamespace(week_number=w), 1)
                                                          for w in (1, 3, 4)]), \
         patch.object(ws, "run_weeks", return_value=[outcome], side_effect=run_error) as run_weeks, \
         patch.object(sr, "audit_and_store", return_value=None) as audit, \
         patch.object(sr, "execute") as execute, patch.object(ws, "execute", execute):
        result = sr.regenerate_session(1, Settings(), 50, 3, 2, note="no jerks")
    return result, execute, insert, run_weeks, audit


def test_success_swaps_old_for_new_in_one_transaction():
    new = {"week": 3, "day": 2, "session_id": None, "exercises": [{"exercise_name": "Clean"}]}
    result, execute, insert, run_weeks, audit = _run([new])
    assert result["ok"] and result["status"] == "success" and result["session_id"] == 901
    sqls = [" ".join(c.args[1].split()) for c in execute.call_args_list]
    assert sqls[0].startswith("DELETE FROM program_sessions") and execute.call_args_list[0].args[2] == (77,)
    # the replaced session's older attempts no longer count as its final attempt
    assert "_superseded" in sqls[1] and execute.call_args_list[1].args[2][:4] == (50, 3, 2, 0)
    assert insert.call_args.kwargs["exercises"] == new["exercises"]
    assert "session_regenerations" in sqls[2]
    assert audit.called
    g = run_weeks.call_args.args[0]
    assert g.generate_only == {(3, 2)} and g.defer_save and (3, 2) not in g.saved_sessions
    assert "no jerks" in g.session_notes[(3, 2)] and "Snatch 3x2" in g.session_notes[(3, 2)]
    # weeks after the target are not replayed
    assert [wt.week_number for wt, _ in run_weeks.call_args.args[2]] == [1, 3]


def test_failed_generation_keeps_the_old_session():
    empty = {"week": 3, "day": 2, "session_id": None, "exercises": []}
    result, execute, insert, *_ = _run([empty])
    assert not result["ok"] and result["status"] == "failed"
    assert not insert.called
    # only the failed attempts are marked superseded; nothing is deleted
    (call,) = execute.call_args_list
    assert "_superseded" in call.args[1] and "DELETE" not in call.args[1]


def test_a_session_logged_during_the_run_is_kept():
    """BUG-42: a log saved while the model ran — the swap is refused with a clear
    message instead of failing on the training_logs foreign key."""
    new = {"week": 3, "day": 2, "session_id": None, "exercises": [{"exercise_name": "Clean"}]}
    result, execute, insert, *_ = _run([new], logged_meanwhile=True)
    assert not result["ok"] and result["status"] == "failed"
    assert "logged while it was being regenerated" in result["error"]
    assert not insert.called
    assert not any("DELETE" in c.args[1] for c in execute.call_args_list)
    assert "_superseded" in execute.call_args_list[-1].args[1]      # the new attempts don't become final
    assert result["cost_usd"] == 0.0345


def test_an_error_supersedes_the_new_attempts_and_reports_their_cost():
    """BUG-32 / BUG-76: the attempts are logged (and paid) before the swap; when
    the insert or the model run fails, the old session is still the stored one,
    so its attempts must stay final — and the cost isn't $0."""
    from shared.llm import LLMRunStop

    new = {"week": 3, "day": 2, "session_id": None, "exercises": [{"exercise_name": "Clean"}]}
    for kw, needle in (({"insert_error": RuntimeError("unique violation")}, "old session is kept (RuntimeError)"),
                       ({"run_error": LLMRunStop("no credit")}, "Model unavailable")):
        result, execute, _insert, _run_weeks, audit = _run([new], **kw)
        assert not result["ok"] and result["status"] == "failed" and needle in result["error"]
        assert result["cost_usd"] == 0.0345
        last = execute.call_args_list[-1]
        assert "_superseded" in last.args[1] and last.args[2][:4] == (50, 3, 2, 400)
        assert not audit.called


def test_flagged_status_is_reported():
    new = {"week": 3, "day": 2, "session_id": None, "exercises": [{"exercise_name": "Clean"}]}
    result, *_ = _run([new], flagged=["W3D2"])
    assert result["ok"] and result["status"] == "flagged"


def test_refusals():
    for kw, needle in (
        ({"program": None}, "not found"),
        ({"program": {**_PROGRAM, "status": "completed"}}, "only a draft or the active"),
        ({"program": {**_PROGRAM, "generation_params": {}}}, "before RESUME-1"),
        ({"session": {"id": 1, "session_label": MAX_TEST_LABEL, "logged": False}}, "max-test"),
        ({"session": {"id": 1, "session_label": "x", "logged": True}}, "already logged"),
    ):
        with patch.object(sr, "get_connection", return_value=MagicMock()), \
             patch.object(sr, "fetch_all", side_effect=_fetch_all(**kw)), \
             patch.object(sr, "assess") as assess:
            result = sr.regenerate_session(1, Settings(), 50, 3, 2)
        assert result["status"] == "refused" and needle in result["error"], (kw, result)
        assert not assess.called


def test_note_section_renders_below_the_marker_only_when_given():
    from session_prompt import PROMPT_STATIC_DYNAMIC_MARKER, _session_note_section
    assert _session_note_section(None) == "" and _session_note_section("") == ""
    assert _session_note_section("x").startswith("## Regenerate Request (this session only)")
    assert PROMPT_STATIC_DYNAMIC_MARKER.strip() == "## Program Plan"
