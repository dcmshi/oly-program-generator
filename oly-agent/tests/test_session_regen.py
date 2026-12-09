"""FEAT-1: regenerate one session (session_regen.py) and its prompt section."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import session_regen as sr
from max_test import MAX_TEST_LABEL

from shared.config import Settings

_PROGRAM = {"athlete_id": 1, "status": "active",
            "generation_params": {"resume": {"coach": None, "plan": {"anchor_scheme": "waves"}}}}


def _fetch_all(program=_PROGRAM, session=None):
    session = session or {"id": 77, "session_label": "Snatch day", "logged": False}

    def fake(conn, sql, params=None):
        if "FROM generated_programs" in sql:
            return [program] if program else []
        if "FROM program_sessions ps WHERE" in sql:
            return [session] if session else []
        return []
    return fake


def _run(outcome_sessions, flagged=(), **kw):
    """regenerate_session with every collaborator stubbed; returns (result, execute mock)."""
    template = SimpleNamespace(day_number=2, label="Clean day", primary_movement="clean")
    plan = SimpleNamespace(phase="accumulation", session_templates=[template])
    outcome = SimpleNamespace(sessions=outcome_sessions, flagged=list(flagged))
    ctx = SimpleNamespace(athlete={"cost_limit_usd": None}, maxes={"snatch": 100.0}, active_goal=None)
    old = {"exercises": [{"exercise_name": "Snatch", "sets": 3, "reps": 2, "intensity_pct": 80}]}
    with patch.object(sr, "get_connection", return_value=MagicMock()), \
         patch.object(sr, "fetch_all", side_effect=_fetch_all(**kw)), \
         patch.object(sr, "_make_vector_loader", return_value=None), \
         patch.object(sr.program_store, "exercise_lookup", return_value={}), \
         patch.object(sr.program_store, "insert_session", return_value=(901, [])) as insert, \
         patch.object(sr, "assess", return_value=ctx), \
         patch.object(sr, "apply_constraints", side_effect=lambda c, _k: c), \
         patch.object(sr, "_plan_or_resume", return_value=(plan, None)), \
         patch.object(sr, "load_saved_sessions", return_value=({(3, 2): old}, None, [])), \
         patch.object(sr, "retrieve", return_value=MagicMock(available_exercises=[], fault_exercises={})), \
         patch.object(sr, "create_llm_client", return_value=None), \
         patch.object(sr, "_schedule_weeks", return_value=[(SimpleNamespace(week_number=1), 1),
                                                           (SimpleNamespace(week_number=3), 1),
                                                           (SimpleNamespace(week_number=4), 1)]), \
         patch.object(sr, "_run_weeks", return_value=[outcome]) as run_weeks, \
         patch.object(sr, "_audit_program", return_value=None) as audit, \
         patch.object(sr, "execute") as execute:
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
