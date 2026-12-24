# oly-agent/tests/test_orchestrator.py
"""
Tests for the orchestrator's run() pipeline.

All steps (assess, plan, retrieve, generate, validate, explain) are mocked.
No live DB, LLM, or API keys required.

Run: PYTHONUTF8=1 uv run pytest tests/test_orchestrator.py
"""

import json
import os
import sys
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent.parent))

_INTEGRATION = os.getenv("INTEGRATION_TESTS", "").lower() in ("1", "true")


class _Skip(Exception):
    pass


def _integration_only():
    if not _INTEGRATION:
        raise _Skip("set INTEGRATION_TESTS=1 to enable")


# ── Fixtures ──────────────────────────────────────────────────────────────────

import pytest
from models import (
    AthleteContext,
    GenerationResult,
    ProgramPlan,
    RetrievalContext,
    SessionTemplate,
    WeekTarget,
)

from shared.config import Settings


@pytest.fixture(autouse=True)
def _no_audit_repair():
    """GEN-2's repair round re-generates the sessions behind audit errors; the
    mocked DB here reads back no sessions, so every run would look broken.
    Repair is tested on its own (test_audit_repair.py); a test that wants it
    patches it back on."""
    with patch("orchestrator.AUDIT_REPAIR_ENABLED", False):
        yield


def _settings():
    return Settings(cost_limit_per_program=1.00)


def _athlete_context():
    return AthleteContext(
        athlete={"id": 1, "name": "Test", "level": "intermediate", "sessions_per_week": 4,
                 "lift_emphasis": "balanced", "strength_limiters": [], "competition_experience": "none"},
        level="intermediate",
        maxes={"snatch": 100.0, "clean_and_jerk": 125.0},
        active_goal=None,
        previous_program=None,
        recent_logs=[],
        technical_faults=[],
        injuries=[],
        sessions_per_week=4,
        weeks_to_competition=None,
    )


def _week_target(week_number=1):
    return WeekTarget(
        week_number=week_number,
        volume_modifier=1.0,
        intensity_floor=70.0,
        intensity_ceiling=80.0,
        total_competition_lift_reps=20,
        reps_per_set_range=[3, 5],
        is_deload=False,
    )


def _session_template(day=1):
    return SessionTemplate(
        day_number=day,
        label="Snatch + Squat",
        primary_movement="snatch",
        secondary_movements=["squat"],
        session_volume_share=0.5,
        notes="",
    )


def _program_plan():
    return ProgramPlan(
        phase="accumulation",
        duration_weeks=1,
        sessions_per_week=1,
        deload_week=None,
        weekly_targets=[_week_target(1)],
        session_templates=[_session_template(1)],
        active_principles=[],
    )


def _retrieval_context():
    return RetrievalContext(
        fault_exercises={},
        template_references=[],
        fault_correction_chunks=[],
        available_substitutions={},
        active_principles=[],
        available_exercises=[{"name": "Snatch", "id": 1}],
    )


def _generation_result(exercises=None):
    return GenerationResult(
        exercises=exercises or [{
            "exercise_order": 1, "exercise_name": "Snatch",
            "sets": 4, "reps": 3, "intensity_pct": 75.0,
            "intensity_reference": "snatch", "absolute_weight_kg": None,
            "rpe_target": 7.5, "rest_seconds": 180,
            "is_max_attempt": False, "selection_rationale": "Main lift",
            "source_principle_ids": [], "source_chunk_ids": [],
        }],
        raw_response='{"exercises": [...]}',
        input_tokens=500,
        output_tokens=200,
        status="success",
        error_message=None,
        attempt_number=1,
        cost_usd=0.01,
    )


# ── Common patch targets ──────────────────────────────────────────────────────

_PATCHES = {
    "get_connection":               "orchestrator.get_connection",
    "make_vector_loader":           "orchestrator.make_vector_loader",
    "fetch_all":                    "orchestrator.fetch_all",
    "execute_returning":            "program_store.execute_returning",   # the writer (CLEAN-2)
    "execute":                      "orchestrator.execute",
    "assess":                       "orchestrator.assess",
    "plan":                         "orchestrator.plan",
    "retrieve":                     "orchestrator.retrieve",
    "generate":                     "week_scheduler.generate_session_with_retries",   # the sessions (REFAC-30)
    "explain":                      "orchestrator.explain",
    "create_llm_client":            "orchestrator.create_llm_client",
    "resolve_exercise_ids":         "week_scheduler.resolve_exercise_ids",
    "resolve_weights":              "week_scheduler.resolve_weights",
    "attach_source_chunk_ids":      "week_scheduler.attach_source_chunk_ids",
    "apply_projected_maxes":        "orchestrator.apply_projected_maxes",
    "compute_session_rep_target":   "shared.prilepin.compute_session_rep_target",
    "build_session_prompt":         "week_scheduler.build_session_prompt",
}


def _full_mock_stack(stack: ExitStack, overrides: dict | None = None) -> dict:
    """Enter all standard patches and return a dict of mock objects."""
    overrides = overrides or {}
    mocks = {}
    mock_conn = MagicMock()
    mock_conn.commit = MagicMock()
    mock_conn.rollback = MagicMock()
    mock_conn.close = MagicMock()

    defaults = {
        "get_connection": mock_conn,
        # None = no retriever: keeps these tests off OpenAI + Postgres even when
        # openai is installed and .env has real keys (retrieve_session_context → [])
        "make_vector_loader": None,
        "fetch_all": [],
        "execute_returning": 42,  # program_id
        "execute": None,
        "assess": _athlete_context(),
        "plan": _program_plan(),
        "retrieve": _retrieval_context(),
        "generate": _generation_result(),
        # explain returns (rationale, input_tokens, output_tokens, cost_usd) — AGT-L7
        "explain": ("# Program rationale\nTest rationale text.", 100, 50, 0.001),
        "create_llm_client": MagicMock(),
        "resolve_exercise_ids": lambda exs, lu: exs,
        "resolve_weights": lambda exs, mx: exs,
        "attach_source_chunk_ids": lambda exs, ctx: exs,
        "apply_projected_maxes": lambda mx, goal, phase, today=None: mx,
        "compute_session_rep_target": 15,
        "build_session_prompt": "prompt text",
    }

    for key, target in _PATCHES.items():
        rv = overrides.get(key, defaults[key])
        # Functions used as pass-throughs need side_effect, not return_value
        if callable(rv) and key in ("resolve_exercise_ids", "resolve_weights",
                                    "attach_source_chunk_ids", "apply_projected_maxes"):
            m = stack.enter_context(patch(target, side_effect=rv))
        else:
            m = stack.enter_context(patch(target, return_value=rv))
        mocks[key] = m

    # CLEAN-2: program_store reads the exercise catalogue with its own fetch_all;
    # share the mock so the call order and routing stay as before
    stack.enter_context(patch("program_store.fetch_all", mocks["fetch_all"]))
    # REFAC-1: the resume helpers moved to program_resume; same shared mocks
    stack.enter_context(patch("program_resume.fetch_all", mocks["fetch_all"]))
    stack.enter_context(patch("program_resume.execute", mocks["execute"]))
    # the week workers open their own connections (REFAC-30): same mock
    stack.enter_context(patch("week_scheduler.get_connection", mocks["get_connection"]))
    # get_connection returns the conn object directly
    mocks["get_connection"].return_value = mock_conn
    mocks["conn"] = mock_conn
    return mocks


def _anchor_view(call) -> tuple:
    """(the day's block template, anchor week, new wave) a build_session_prompt
    call received through its BlockAnchor (CLEAN-4)."""
    anchor = call.kwargs.get("block_anchor")
    day = call.kwargs["session_template"].day_number
    return (anchor.templates.get(day), anchor.week, anchor.new_wave) if anchor else (None, 1, False)


def _row_inserts(mocks) -> int:
    """generated_programs + program_sessions INSERTs (program_store also returns
    each session_exercises id, CLEAN-2 — those aren't counted here)."""
    return sum("session_exercises" not in c.args[1] for c in mocks["execute_returning"].call_args_list)


# ── Tests ─────────────────────────────────────────────────────────────────────

from models import BlockAnchor
from orchestrator import run


def test_dry_run_returns_none():
    with ExitStack() as stack:
        mocks = _full_mock_stack(stack)
        result = run(1, _settings(), dry_run=True)
    assert result is None
    mocks["generate"].assert_not_called()
    mocks["explain"].assert_not_called()
    mocks["execute_returning"].assert_not_called()


def test_dry_run_calls_assess_and_plan():
    with ExitStack() as stack:
        mocks = _full_mock_stack(stack)
        run(1, _settings(), dry_run=True)
    mocks["assess"].assert_called_once_with(1, mocks["conn"])
    mocks["plan"].assert_called_once()


def test_full_generation_returns_program_id():
    with ExitStack() as stack:
        _full_mock_stack(stack)
        result = run(1, _settings())
    assert result == 42


def test_full_generation_calls_all_steps():
    with ExitStack() as stack:
        mocks = _full_mock_stack(stack)
        run(1, _settings())
    mocks["assess"].assert_called_once()
    mocks["plan"].assert_called_once()
    mocks["retrieve"].assert_called_once()
    mocks["generate"].assert_called_once()
    mocks["explain"].assert_called_once()


def test_generation_failure_exercises_stores_empty_session():
    """When generation returns None exercises, an empty session is stored."""
    failed_result = _generation_result(exercises=None)
    failed_result.exercises = None

    with ExitStack() as stack:
        _full_mock_stack(stack, overrides={"generate": failed_result})
        result = run(1, _settings())
    # Program should still be created (not None)
    assert result == 42


def test_cost_limit_exceeded_returns_program_id():
    """When cost exceeds the limit mid-program, pipeline aborts but returns program_id.

    The guard checks cumulative_cost > limit *before* each session.
    With limit=0.005 and one session costing 0.01, the first session runs
    but a second session would be blocked.
    """
    settings = _settings()
    settings.cost_limit_per_program = 0.005  # first session runs, subsequent ones blocked

    # 2-session plan so the second session hits the limit
    two_session_plan = ProgramPlan(
        phase="accumulation", duration_weeks=1, sessions_per_week=2, deload_week=None,
        weekly_targets=[_week_target(1)],
        session_templates=[_session_template(1), _session_template(2)],
        active_principles=[],
    )

    with ExitStack() as stack:
        mocks = _full_mock_stack(stack, overrides={"plan": two_session_plan})
        result = run(1, settings)

    # Program is created and returned even on cost-limit abort
    assert result is not None
    # First session runs; second is blocked by the cost guard
    assert mocks["generate"].call_count == 1


def _athlete_context_with(**athlete_overrides):
    ctx = _athlete_context()
    ctx.athlete.update(athlete_overrides)
    return ctx


def _two_session_plan():
    return ProgramPlan(
        phase="accumulation", duration_weeks=1, sessions_per_week=2, deload_week=None,
        weekly_targets=[_week_target(1)],
        session_templates=[_session_template(1), _session_template(2)],
        active_principles=[],
    )


def test_retrieve_called_with_settings():
    """A-L2: retrieve() must receive settings so vector_search_top_k is honored
    (it was omitted, silently forcing the default top_k)."""
    settings = _settings()
    with ExitStack() as stack:
        mocks = _full_mock_stack(stack)
        run(1, settings)
    assert mocks["retrieve"].call_args.kwargs.get("settings") is settings


def test_cost_limit_usd_zero_is_honored():
    """A-L8: an explicit athlete cost_limit_usd=0 must be respected, not treated
    as unset and replaced by the global default."""
    with ExitStack() as stack:
        mocks = _full_mock_stack(stack, overrides={
            "plan": _two_session_plan(),
            "assess": _athlete_context_with(cost_limit_usd=0),
        })
        result = run(1, _settings())  # global limit is 1.00
    assert result is not None
    # 0 = no spend: not even the first session (BUG-33 — `0 > 0` let one through)
    mocks["generate"].assert_not_called()
    mocks["explain"].assert_not_called()


def test_cost_limit_abort_writes_rationale():
    """A-L1: a cost-truncated program stores an explanatory rationale so it isn't
    silently mistaken for a finished program."""
    def _call_writes_cost_rationale(call):
        if len(call.args) < 3:
            return False
        sql, params = call.args[1], call.args[2]
        return "rationale" in sql and any(
            isinstance(p, str) and "Cost Limit" in p for p in (params or ())
        )
    with ExitStack() as stack:
        mocks = _full_mock_stack(stack, overrides={
            "plan": _two_session_plan(),
            "assess": _athlete_context_with(cost_limit_usd=0),
        })
        run(1, _settings())
    assert any(_call_writes_cost_rationale(c) for c in mocks["execute"].call_args_list)


def test_max_test_session_uses_current_maxes():
    """A-L6: the max-test build-up references CURRENT maxes (attempt a new PR),
    not projected/effective targets."""
    from max_test import build_max_test_session
    ctx = _athlete_context()  # snatch=100, clean_and_jerk=125
    exercises = build_max_test_session(ctx, {"snatch": 1, "clean & jerk": 2})
    snatch_attempt = next(e for e in exercises
                          if e["exercise_name"] == "Snatch" and e["is_max_attempt"])
    cj_attempt = next(e for e in exercises
                      if e["exercise_name"] == "Clean & Jerk" and e["is_max_attempt"])
    assert snatch_attempt["absolute_weight_kg"] == 100.0  # 100% of current snatch max
    assert cj_attempt["absolute_weight_kg"] == 125.0       # 100% of current C&J max


def test_exception_in_assess_returns_none():
    """Any exception in the pipeline rolls back and returns None."""
    with ExitStack() as stack:
        mocks = _full_mock_stack(stack)
        mocks["assess"].side_effect = ValueError("Athlete not found")
        result = run(1, _settings())
    assert result is None
    mocks["conn"].rollback.assert_called()


def test_exception_in_generate_returns_none():
    with ExitStack() as stack:
        mocks = _full_mock_stack(stack)
        mocks["generate"].side_effect = RuntimeError("LLM timeout")
        result = run(1, _settings())
    assert result is None


def test_flex_abort_in_generate_fails_the_program_cleanly():
    """FlexUnavailable is a BaseException (standard pricing not approved): the
    run stops, rolls back and returns None like any failure — it must not
    escape to the worker or be retried per session."""
    from shared.llm import FlexUnavailable
    with ExitStack() as stack:
        mocks = _full_mock_stack(stack)
        mocks["generate"].side_effect = FlexUnavailable("flex down, standard not approved")
        result = run(1, _settings())
    assert result is None
    mocks["conn"].rollback.assert_called()


def test_conn_always_closed():
    """DB connection is closed even when an exception is raised."""
    with ExitStack() as stack:
        mocks = _full_mock_stack(stack)
        mocks["assess"].side_effect = RuntimeError("crash")
        run(1, _settings())
    mocks["conn"].close.assert_called()


def test_full_generation_commits_twice():
    """Program record commit + rationale commit = at least 2 commits."""
    with ExitStack() as stack:
        mocks = _full_mock_stack(stack)
        run(1, _settings())
    assert mocks["conn"].commit.call_count >= 2


def test_no_max_test_for_accumulation():
    """Accumulation phase should not generate a max test session."""
    plan = _program_plan()
    assert plan.phase == "accumulation"

    with ExitStack() as stack:
        mocks = _full_mock_stack(stack)
        run(1, _settings())
    # execute_returning called once for the program INSERT, once for the session INSERT
    # (no extra max_test session)
    assert _row_inserts(mocks) == 2  # program + 1 session


def test_multi_week_program_generates_correct_session_count():
    """A 2-week, 2-session-per-week program should generate 4 sessions."""
    plan = ProgramPlan(
        phase="accumulation",
        duration_weeks=2,
        sessions_per_week=2,
        deload_week=None,
        weekly_targets=[_week_target(1), _week_target(2)],
        session_templates=[_session_template(1), _session_template(2)],
        active_principles=[],
    )
    with ExitStack() as stack:
        mocks = _full_mock_stack(stack, overrides={"plan": plan})
        run(1, _settings())
    # generate called once per session: 2 weeks × 2 sessions = 4 times
    assert mocks["generate"].call_count == 4


# ── Runner ────────────────────────────────────────────────────────────────────

# ── audit5 agent-M1: athlete_snapshot must not persist credentials ────────────

def test_athlete_snapshot_excludes_credentials():
    from program_store import athlete_snapshot as _build_athlete_snapshot
    athlete = {
        "id": 1, "name": "Test", "level": "intermediate",
        "password_hash": "$2b$12$secret", "username": "test",
        "is_admin": True, "created_at": "x", "updated_at": "y",
        "sessions_per_week": 4,
    }
    snap = _build_athlete_snapshot(athlete)
    for leaked in ("password_hash", "username", "is_admin", "created_at", "updated_at"):
        assert leaked not in snap, f"{leaked} must not be snapshotted (audit5-M1)"
    assert snap["name"] == "Test" and snap["level"] == "intermediate"


# ── audit5 agent-L5: 1-week (all-deload) realization must skip the max-test ────

def test_max_test_day_none_for_all_deload_realization():
    from types import SimpleNamespace

    from max_test import compute_peak_week
    # every week is deload (1-week realization taper) → no peak week to test on
    deload_weeks = [SimpleNamespace(week_number=1, is_deload=True)]
    assert compute_peak_week(deload_weeks) is None
    mixed = [SimpleNamespace(week_number=1, is_deload=False),
             SimpleNamespace(week_number=2, is_deload=True)]
    assert compute_peak_week(mixed) == 1


# ── AGT-L7: explain respects the cost guard and its spend is counted ──────────

def test_explain_skipped_when_cost_limit_reached():
    """Generation landing at the limit must not still fire the explain call."""
    settings = _settings()
    settings.cost_limit_per_program = 0.005  # first session runs, then over limit

    with ExitStack() as stack:
        mocks = _full_mock_stack(stack)
        result = run(1, settings)
    assert result == 42
    mocks["explain"].assert_not_called()


# ── WEB-M8: an expired deadline aborts before spending on LLM calls ───────────

def test_deadline_exceeded_aborts_and_marks_draft():
    """A monotonic deadline in the past must abort before any generation call,
    leaving a draft with a self-explanatory rationale, and return program_id."""
    import time as _time

    with ExitStack() as stack:
        mocks = _full_mock_stack(stack)
        result = run(1, _settings(), deadline=_time.monotonic() - 1)
    assert result == 42
    mocks["generate"].assert_not_called()


# ── AGT-H1: max-test day must clear the template fallback's day numbers ───────

def test_max_test_day_clears_template_fallback_days():
    """sessions_per_week=2 falls back to the 3-day template distribution, so
    day 3 is already taken — spw+1=3 would collide with
    UNIQUE(program_id, week_number, day_number) and kill a fully-paid run."""
    from types import SimpleNamespace

    from max_test import compute_max_test_day

    three_day_templates = [SimpleNamespace(day_number=d) for d in (1, 2, 3)]
    assert compute_max_test_day(three_day_templates, sessions_per_week=2) == 4


def test_max_test_day_normal_and_empty_cases():
    from types import SimpleNamespace

    from max_test import compute_max_test_day

    templates = [SimpleNamespace(day_number=d) for d in (1, 2, 3, 4)]
    assert compute_max_test_day(templates, sessions_per_week=4) == 5
    assert compute_max_test_day([], sessions_per_week=4) == 5

# ── max_sessions: the model-baseline slice of the real pipeline ──────────────

def test_max_sessions_caps_generation_and_labels_the_partial_draft():
    """`eval.model_baseline` runs a slice of a program: generation stops at
    the cap, the max-test session is skipped, EXPLAIN still runs, and the
    stored rationale says the program is partial."""
    plan = ProgramPlan(
        phase="realization",          # includes_max_test — must be skipped when capped
        duration_weeks=1,
        sessions_per_week=4,
        deload_week=None,
        weekly_targets=[_week_target(1)],
        session_templates=[_session_template(d) for d in (1, 2, 3, 4)],
        active_principles=[],
    )
    with ExitStack() as stack:
        mocks = _full_mock_stack(stack, overrides={"plan": plan})
        program_id = run(1, _settings(), max_sessions=2)

    assert program_id == 42
    assert mocks["generate"].call_count == 2
    assert mocks["explain"].call_count == 1
    # program row + 2 sessions, no max-test session
    assert _row_inserts(mocks) == 3
    rationale_writes = [
        c for c in mocks["execute"].call_args_list
        if len(c.args) >= 3 and "rationale" in c.args[1]
    ]
    assert rationale_writes, "rationale never written"
    stored = rationale_writes[-1].args[2][0]
    assert stored.startswith("# Partial Program — Session Cap")
    assert "2 of 4 planned sessions" in stored
    assert "Test rationale text." in stored     # EXPLAIN output kept below the banner

    params = next(c for c in mocks["execute_returning"].call_args_list if "generated_programs" in c.args[1]).args[2]
    generation_params = json.loads(params[10])   # program_store.insert_program order
    assert generation_params["max_sessions"] == 2
    assert generation_params["thinking"] == "disabled" and generation_params["effort"] is None   # production default


def test_generation_params_record_thinking_and_effort():
    with ExitStack() as stack:
        mocks = _full_mock_stack(stack)
        run(1, Settings(cost_limit_per_program=1.0, generation_model="claude-sonnet-5",
                        generation_thinking="disabled", generation_effort="low"))
    params = next(c for c in mocks["execute_returning"].call_args_list if "generated_programs" in c.args[1]).args[2]
    generation_params = json.loads(params[10])   # program_store.insert_program order
    assert generation_params["model"] == "claude-sonnet-5"
    assert (generation_params["thinking"], generation_params["effort"]) == ("disabled", "low")
    assert "max_sessions" not in generation_params


# ── RAG-H3: principles are selected per session ──────────────────────────────

def test_principles_selected_per_session_by_movement_family():
    """A snatch-only rule reaches the snatch day's generate + validate calls and
    NOT the clean day's; an unconditional rule reaches both. The plan's list is
    a superset that the orchestrator narrows per session."""
    snatch_rule = {"id": 1, "principle_name": "snatch only", "priority": 9,
                   "condition": {"movement_family": "snatch"}, "recommendation": {}}
    any_rule = {"id": 2, "principle_name": "always", "priority": 5, "condition": None, "recommendation": {}}
    clean_day = SessionTemplate(day_number=2, label="C&J", primary_movement="clean",
                                secondary_movements=["jerk"], session_volume_share=0.5, notes="")
    two_day_plan = ProgramPlan(
        phase="accumulation", duration_weeks=1, sessions_per_week=2, deload_week=None,
        weekly_targets=[_week_target(1)], session_templates=[_session_template(1), clean_day],
        active_principles=[snatch_rule, any_rule],
    )
    retrieval = _retrieval_context()
    retrieval.active_principles = [snatch_rule, any_rule]

    with ExitStack() as stack:
        mocks = _full_mock_stack(stack, overrides={"plan": two_day_plan, "retrieve": retrieval})
        run(1, _settings())

    gen_calls = mocks["generate"].call_args_list
    assert len(gen_calls) == 2
    assert [p["id"] for p in gen_calls[0].kwargs["active_principles"]] == [1, 2]   # snatch day
    assert [p["id"] for p in gen_calls[1].kwargs["active_principles"]] == [2]      # clean day
    prompt_calls = mocks["build_session_prompt"].call_args_list
    assert [p["id"] for p in prompt_calls[1].kwargs["active_principles"]] == [2]


# ── RAG-H4: knowledge context is retrieved per session ───────────────────────

def test_session_context_retrieved_per_session_with_shared_cache():
    """retrieve_session_context runs once per session with the program-level
    cache, and the composed chunks reach build_session_prompt as context_chunks."""
    clean_day = SessionTemplate(day_number=2, label="C&J", primary_movement="clean",
                                secondary_movements=["jerk"], session_volume_share=0.5, notes="")
    two_day_plan = ProgramPlan(
        phase="accumulation", duration_weeks=1, sessions_per_week=2, deload_week=None,
        weekly_targets=[_week_target(1)], session_templates=[_session_template(1), clean_day],
        active_principles=[],
    )
    fake_chunks = [{"id": 5, "chunk_type": "periodization", "raw_content": "ctx", "source_id": 1}]

    with ExitStack() as stack:
        mocks = _full_mock_stack(stack, overrides={"plan": two_day_plan})
        rsc = stack.enter_context(patch("week_scheduler.retrieve_session_context", return_value=fake_chunks))
        run(1, _settings())

    assert rsc.call_count == 2
    caches = {id(c.kwargs["cache"]) for c in rsc.call_args_list}
    assert len(caches) == 1, "all sessions must share one query cache"
    templates = [c.args[3] for c in rsc.call_args_list]
    assert [t.primary_movement for t in templates] == ["snatch", "clean"]
    prompt_calls = mocks["build_session_prompt"].call_args_list
    assert all(c.kwargs["context_chunks"] == fake_chunks for c in prompt_calls)
    attach_calls = mocks["attach_source_chunk_ids"].call_args_list
    assert all(c.args[1] == {"context_chunks": fake_chunks} for c in attach_calls)


# ── RAG-M5: orchestrator passes the labelled retrieval set + context_chunks ───

def test_orchestrator_builds_labelled_retrieval_set_for_generate_and_trace():
    chunks = [
        {"id": 5, "chunk_type": "periodization", "source_id": 1, "similarity": 0.6, "score": 0.65,
         "raw_content": "a", "session_query": "q"},
        {"id": 9, "chunk_type": "fault_correction", "source_id": 2, "similarity": 0.55, "score": 0.6,
         "raw_content": "b", "session_query": "q"},
        {"id": 12, "chunk_type": "concept", "source_id": 3, "similarity": 0.5, "score": 0.5,
         "raw_content": "c", "session_query": "q", "population": "masters"},
    ]
    with ExitStack() as stack:
        mocks = _full_mock_stack(stack)
        stack.enter_context(patch("week_scheduler.retrieve_session_context", return_value=chunks))
        run(1, _settings())

    gen_kwargs = mocks["generate"].call_args.kwargs
    assert gen_kwargs["retrieval_set"] == [
        {"label": "C1", "id": 5, "chunk_type": "periodization", "source_id": 1, "similarity": 0.6, "score": 0.65, "session_query": "q"},
        {"label": "C2", "id": 9, "chunk_type": "fault_correction", "source_id": 2, "similarity": 0.55, "score": 0.6, "session_query": "q"},
        {"label": "C3", "id": 12, "chunk_type": "concept", "source_id": 3, "similarity": 0.5, "score": 0.5, "session_query": "q",
         "population": "masters"},
    ]
    attach_ctx = mocks["attach_source_chunk_ids"].call_args.args[1]
    assert attach_ctx["context_chunks"] == chunks


# ── AUD-4: concurrent weeks + the week-1 block template ──────────────────────

import threading  # noqa: E402


def _multi_week_plan(weeks=3, days=2):
    return ProgramPlan(
        phase="accumulation", duration_weeks=weeks, sessions_per_week=days, deload_week=None,
        weekly_targets=[_week_target(w) for w in range(1, weeks + 1)],
        session_templates=[_session_template(d) for d in range(1, days + 1)],
        active_principles=[],
    )


def _gen_side_effect(record=None, barrier_weeks=(), barrier=None):
    """generate_session_with_retries stand-in: a fresh result per call, the call
    recorded as (week, day, conn, thread); weeks in `barrier_weeks` wait on
    `barrier` in their first session, which only passes when they overlap."""
    lock = threading.Lock()

    def _fake(**kw):
        with lock:
            if record is not None:
                record.append((kw["week_number"], kw["day_number"], kw["conn"], threading.get_ident()))
        if barrier is not None and kw["week_number"] in barrier_weeks and kw["day_number"] == 1:
            barrier.wait()
        return _generation_result()
    return _fake


def _session_insert_slots(mocks):
    """(week, day) of every program_sessions INSERT, in execution order."""
    return [
        (c.args[2][1], c.args[2][2]) for c in mocks["execute_returning"].call_args_list
        if "program_sessions" in c.args[1]
    ]


def test_week_concurrency_1_reproduces_sequential_order():
    """concurrency=1: every session on the main thread and the main connection,
    in (week, day) order, one connection opened in total."""
    calls = []
    with ExitStack() as stack:
        mocks = _full_mock_stack(stack, overrides={"plan": _multi_week_plan(3, 2)})
        mocks["generate"].side_effect = _gen_side_effect(calls)
        assert run(1, _settings(), week_concurrency=1) == 42
    slots = [(w, d) for w in (1, 2, 3) for d in (1, 2)]
    assert [(w, d) for w, d, _, _ in calls] == slots
    assert all(conn is mocks["conn"] for _, _, conn, _ in calls)
    assert {t for _, _, _, t in calls} == {threading.get_ident()}
    assert mocks["get_connection"].call_count == 1
    assert _session_insert_slots(mocks) == slots


def test_concurrent_weeks_use_per_thread_connections_and_keep_db_order():
    """concurrency>1: week 1 first on the main connection, weeks 2..4 overlap on
    worker threads with their own connections (committed + closed), every
    session is generated, and session rows are still inserted by (week, day)."""
    calls = []
    opened = []

    with ExitStack() as stack:
        mocks = _full_mock_stack(stack, overrides={"plan": _multi_week_plan(4, 2)})
        main_conn = mocks["conn"]

        def _connect(_url):
            c = main_conn if not opened else MagicMock(name=f"worker_conn_{len(opened)}")
            opened.append(c)
            return c
        mocks["get_connection"].side_effect = _connect
        barrier = threading.Barrier(3, timeout=10)   # weeks 2, 3, 4 must be in flight together
        mocks["generate"].side_effect = _gen_side_effect(calls, barrier_weeks=(2, 3, 4), barrier=barrier)
        assert run(1, _settings(), week_concurrency=4) == 42

    slots = [(w, d) for w in (1, 2, 3, 4) for d in (1, 2)]
    assert sorted((w, d) for w, d, _, _ in calls) == slots
    assert [(w, d) for w, d, _, _ in calls[:2]] == [(1, 1), (1, 2)]      # week 1 first, alone
    assert all(conn is main_conn for w, _, conn, _ in calls if w == 1)
    by_week = {w: {id(conn) for ww, _, conn, _ in calls if ww == w} for w in (2, 3, 4)}
    assert all(len(v) == 1 for v in by_week.values()), "one connection per week"
    worker_conns = opened[1:]
    assert len(worker_conns) == 3
    assert set().union(*by_week.values()) == {id(c) for c in worker_conns}
    assert threading.get_ident() not in {t for w, _, _, t in calls if w > 1}
    for c in worker_conns:
        c.commit.assert_called()
        c.close.assert_called_once()
    assert _session_insert_slots(mocks) == slots                         # main conn, (week, day) order
    mocks["explain"].assert_called_once()
    sessions = mocks["explain"].call_args.kwargs["program_sessions"]
    assert [(s["week"], s["day"]) for s in sessions] == slots
    assert all(s["session_id"] == 42 for s in sessions)


def test_concurrent_weeks_never_exceed_the_cost_limit():
    """Each session costs 0.01 and the limit is 0.035: the sequential guard
    admits exactly 4 sessions (it stops once spent > limit). Concurrent weeks
    must admit no more — in-flight sessions count against the limit."""
    for concurrency in (1, 4):
        settings = _settings()
        settings.cost_limit_per_program = 0.035
        with ExitStack() as stack:
            mocks = _full_mock_stack(stack, overrides={"plan": _multi_week_plan(4, 2)})
            mocks["generate"].side_effect = _gen_side_effect()
            assert run(1, settings, week_concurrency=concurrency) == 42
        assert mocks["generate"].call_count == 4, (concurrency, mocks["generate"].call_count)
        mocks["explain"].assert_not_called()
        rationale = [c.args[2][0] for c in mocks["execute"].call_args_list
                     if len(c.args) >= 3 and "rationale" in c.args[1]]
        assert rationale and rationale[-1].startswith("# Generation Aborted — Cost Limit")
        assert "4 of 8 sessions" in rationale[-1]


def test_concurrent_weeks_worker_error_fails_the_run():
    """An exception in a worker week propagates like the sequential path: the
    run returns None and the main connection is rolled back."""
    def _fake(**kw):
        if kw["week_number"] == 3:
            raise RuntimeError("LLM down")
        return _generation_result()
    with ExitStack() as stack:
        mocks = _full_mock_stack(stack, overrides={"plan": _multi_week_plan(4, 2)})
        mocks["generate"].side_effect = _fake
        assert run(1, _settings(), week_concurrency=4) is None
    mocks["conn"].rollback.assert_called()


def test_week1_block_template_reaches_later_weeks_only():
    """Weeks 2..N get week 1's same-day session as block_template; week 1 gets none."""
    for concurrency in (1, 4):
        with ExitStack() as stack:
            mocks = _full_mock_stack(stack, overrides={"plan": _multi_week_plan(3, 2)})
            mocks["generate"].side_effect = _gen_side_effect()
            run(1, _settings(), week_concurrency=concurrency)
        by_slot = {
            (c.kwargs["week_target"].week_number, c.kwargs["session_template"].day_number): _anchor_view(c)[0]
            for c in mocks["build_session_prompt"].call_args_list
        }
        assert by_slot[(1, 1)] is None and by_slot[(1, 2)] is None
        for w in (2, 3):
            for d in (1, 2):
                assert by_slot[(w, d)] == "Snatch 4x3 @ 75%"


def test_summarize_block_template_merges_and_caps():
    from week_scheduler import summarize_block_template
    exs = [
        {"exercise_order": 1, "exercise_name": "Snatch", "sets": 2, "reps": 3, "intensity_pct": 55.0},
        {"exercise_order": 2, "exercise_name": "Snatch", "sets": 5, "reps": 2, "intensity_pct": 75.5},
        {"exercise_order": 3, "exercise_name": "Plank", "sets": 3, "reps": 1, "intensity_pct": None},
    ]
    assert summarize_block_template(exs) == "Snatch 2x3 @ 55%, 5x2 @ 75.5%; Plank 3x1"
    assert summarize_block_template([]) is None
    long = [{"exercise_order": i, "exercise_name": f"Exercise number {i}", "sets": 3, "reps": 5,
             "intensity_pct": 70} for i in range(40)]
    text = summarize_block_template(long)
    assert len(text) <= 400 and text.endswith(" …") and "Exercise number 0 3x5 @ 70%" in text


def test_block_template_section_renders_below_the_static_marker():
    from session_prompt import build_session_prompt

    from shared.constants import PROMPT_STATIC_DYNAMIC_MARKER
    retrieval = _retrieval_context()
    retrieval.available_exercises = [{"name": "Snatch", "id": 1, "movement_family": "snatch"}]
    kwargs = dict(
        athlete_context=_athlete_context(), week_target=_week_target(2),
        session_template=_session_template(1), retrieval_context=retrieval,
        plan=_multi_week_plan(4, 1), already_prescribed=[], session_rep_target=15,
        cumulative_comp_reps=0, context_chunks=[],
    )
    with_anchor = build_session_prompt(**kwargs, block_anchor=BlockAnchor(templates={1: "Snatch 4x3 @ 75%"}))
    without = build_session_prompt(**kwargs)
    marker = with_anchor.index(PROMPT_STATIC_DYNAMIC_MARKER)
    assert with_anchor.index("## Block Template (Week 1, Day 1)") > marker
    assert "Week 1 prescribed this day as: Snatch 4x3 @ 75%" in with_anchor
    assert "Block Template" not in without
    # the static prefix is untouched, so the prompt cache still hits
    assert with_anchor[:marker] == without[:without.index(PROMPT_STATIC_DYNAMIC_MARKER)]


# ── AUD-6: helpers extracted from run() ──────────────────────────────────────

def _generation_run(plan_=None, **overrides):
    from week_scheduler import GenerationRun, SpendGuard
    kwargs = dict(
        settings=_settings(), program_id=42, athlete_context=_athlete_context(),
        program_plan=plan_ or _multi_week_plan(), retrieval_context=_retrieval_context(),
        effective_maxes={"snatch": 100.0}, exercise_lookup={}, llm_client=MagicMock(),
        vector_loader=None, deadline=None, cost_limit=1.0, spend=SpendGuard(1.0),
    )
    kwargs.update(overrides)
    return GenerationRun(**kwargs)


def test_generation_run_derives_exercise_and_fault_names():
    g = _generation_run()
    assert g.available_exercise_names == ["Snatch"] and g.fault_exercise_names is None
    retrieval = _retrieval_context()
    retrieval.fault_exercises = {"snatch": [{"name": "Snatch Pull"}], "clean": [{"name": "Clean Pull"}]}
    assert _generation_run(retrieval_context=retrieval).fault_exercise_names == ["Snatch Pull", "Clean Pull"]


def test_schedule_weeks_keeps_the_first_n_sessions_in_week_day_order():
    from week_scheduler import schedule_weeks
    p = _multi_week_plan(weeks=3, days=2)
    assert [(wt.week_number, n) for wt, n in schedule_weeks(p, None)] == [(1, 2), (2, 2), (3, 2)]
    assert [(wt.week_number, n) for wt, n in schedule_weeks(p, 3)] == [(1, 2), (2, 1)]
    assert schedule_weeks(p, 0) == []


def test_abort_reason_names_the_earliest_stop_point():
    from orchestrator import _abort_reason
    from week_scheduler import WeekOutcome
    done = WeekOutcome(1)
    later = WeekOutcome(3, abort=("cost", 3, 1))
    earlier = WeekOutcome(2, abort=("cost", 2, 2))
    assert _abort_reason([done], 4, 8, 1.0, 0.5) is None
    reason = _abort_reason([done, later, earlier], 5, 8, 1.0, 1.25)
    assert reason.startswith("# Generation Aborted — Cost Limit\nStopped before W2D2")
    assert "$1.00 reached (spent $1.2500). 5 of 8 sessions" in reason
    deadline = _abort_reason([WeekOutcome(2, abort=("deadline", 2, 1))], 2, 8, 1.0, 0.1)
    assert deadline.startswith("# Generation Aborted — Time Limit\nStopped before W2D1")


def test_abort_reason_counts_weeks_that_stopped_on_the_shared_flag():
    """BUG-38: week 3 hit the limit; week 2 stopped on the flag at an earlier
    slot. The reason is week 3's, the stop point week 2's."""
    from orchestrator import _abort_reason
    from week_scheduler import WeekOutcome, generate_week
    g = _generation_run()
    g.spend.stop()
    stopped = generate_week(g, _week_target(2), MagicMock(), 2, BlockAnchor(), prefetched={1: [], 2: []}, save=False)
    assert stopped.abort == ("stopped", 2, 1)
    reason = _abort_reason([WeekOutcome(1), stopped, WeekOutcome(3,abort=("cost", 3, 2))], 3, 6, 1.0, 1.2)
    assert reason.startswith("# Generation Aborted — Cost Limit\nStopped before W2D1")
    assert _abort_reason([stopped], 2, 6, 1.0, 0.1) is None       # a flag alone is no reason


def test_the_spend_guard_uses_the_session_cost_as_logged():
    """BUG-75: the guard re-priced the summed tokens without the service tier."""
    g = _generation_run()
    from week_scheduler import generate_week
    with patch("week_scheduler.generate_session_with_retries",
               return_value=GenerationResult(**{**_generation_result().__dict__, "cost_usd": 0.123})), \
         patch("week_scheduler.build_session_prompt", return_value="p"):
        generate_week(g, _week_target(1), MagicMock(), 1, BlockAnchor(), prefetched={1: []}, save=False)
    assert g.spend.spent == 0.123


def test_default_week_concurrency_runs_every_later_week_of_the_longest_block_at_once():
    """PERF-2: the pool is weeks − 1, bounded by the constant."""
    from shared.constants import BLOCK_WEEKS_MAX_BY_LEVEL, GENERATION_WEEK_CONCURRENCY
    weeks = max(BLOCK_WEEKS_MAX_BY_LEVEL.values())
    assert weeks - 1 <= GENERATION_WEEK_CONCURRENCY
    with ExitStack() as stack:
        mocks = _full_mock_stack(stack, overrides={"plan": _multi_week_plan(weeks, 1)})
        barrier = threading.Barrier(weeks - 1, timeout=10)      # breaks unless they all overlap
        mocks["generate"].side_effect = _gen_side_effect(barrier_weeks=range(2, weeks + 1), barrier=barrier)
        assert run(1, _settings()) == 42
    assert mocks["generate"].call_count == weeks


def test_prefix_rationale_warnings_puts_the_failed_warning_first():
    from orchestrator import _prefix_rationale_warnings
    assert _prefix_rationale_warnings("R", None, 8, 8, []) == "R"
    out = _prefix_rationale_warnings("R", 3, 3, 8, ["W1D2"])
    assert out.startswith("# Generation Warning\n1 session(s) could not be generated and were stored empty: W1D2.")
    assert "# Partial Program — Session Cap\nGeneration was capped at 3 session(s)" in out
    assert out.index("# Generation Warning") < out.index("# Partial Program") and out.endswith("\n\nR")


def test_add_max_test_session_saves_on_the_peak_week_after_the_last_day():
    from orchestrator import _add_max_test_session
    ctx = _athlete_context()
    ctx.athlete["exercise_preferences"] = {"prefs": {"max_test": "always"}}
    sessions: list[dict] = []
    with patch("orchestrator.save_session", return_value=99) as save:
        _add_max_test_session(MagicMock(), 42, ctx, _multi_week_plan(weeks=3, days=2), {"snatch": 1}, sessions)
    assert save.call_args.args[1:4] == (42, 3, 3)
    assert [(s["week"], s["day"], s["session_id"]) for s in sessions] == [(3, 3, 99)]
    assert sessions[0]["exercises"][0]["exercise_id"] == 1
    ctx.athlete["exercise_preferences"] = {"prefs": {"max_test": "never"}}
    with patch("orchestrator.save_session") as save:
        _add_max_test_session(MagicMock(), 42, ctx, _multi_week_plan(), {}, sessions)
    save.assert_not_called()


def test_concurrent_save_failure_stops_every_week():
    """A failed INSERT on the main thread must set the stop flag before the pool
    joins its workers, then propagate."""
    from week_scheduler import WeekOutcome, run_weeks, schedule_weeks
    g = _generation_run()
    out = WeekOutcome(2, sessions=[{"week": 2, "day": 1, "exercises": []}], templates=[_session_template(1)])
    with patch("week_scheduler.retrieve_session_context", return_value=[]), \
         patch("week_scheduler.generate_week", return_value=WeekOutcome(1)), \
         patch("week_scheduler._week_worker", return_value=out), \
         patch("week_scheduler.save_session", side_effect=RuntimeError("insert failed")):
        with pytest.raises(RuntimeError, match="insert failed"):
            run_weeks(g, MagicMock(), schedule_weeks(_multi_week_plan(3, 2), None), 2)
    assert g.spend.stopped()


def _run_weeks_with_loader(vector_loader, **overrides):
    """`run_weeks` over a 2 × 2 plan whose slots all have their own query;
    generation is stubbed. Returns what happened, in order."""
    from week_scheduler import WeekOutcome, run_weeks, schedule_weeks
    events: list = []
    g = _generation_run(_multi_week_plan(2, 2), vector_loader=vector_loader, **overrides)

    def query(_ctx, _plan, template, target):
        events.append("query")
        return f"W{target.week_number}D{template.day_number}"

    def week(_g, target, *_args, **_kw):
        events.append(f"week {target.week_number}")
        return WeekOutcome(target.week_number)
    if vector_loader is not None:
        warm = vector_loader.warm_query_cache.side_effect
        vector_loader.warm_query_cache.side_effect = lambda texts: (events.append(list(texts)), warm and warm(texts))[1]
    with patch("week_scheduler.build_session_query", side_effect=query), \
         patch("week_scheduler.generate_week", side_effect=week):
        run_weeks(g, MagicMock(), schedule_weeks(g.program_plan, None), 1)
    return [e for e in events if e != "query"], events.count("query")


def test_the_queries_of_the_slots_to_generate_are_embedded_before_week_one():
    """PERF-4: one call for the program; a saved or not-requested slot isn't in it."""
    assert _run_weeks_with_loader(MagicMock())[0] == [["W1D1", "W1D2", "W2D1", "W2D2"], "week 1", "week 2"]
    events, _ = _run_weeks_with_loader(MagicMock(), saved_sessions={(1, 1): _saved(1, 1, 7)})
    assert events[0] == ["W1D2", "W2D1", "W2D2"]
    events, _ = _run_weeks_with_loader(MagicMock(), generate_only={(2, 1)})
    assert events[0] == ["W2D1"]


def test_prewarming_never_fails_a_run_and_needs_a_loader():
    broken = MagicMock()
    broken.warm_query_cache.side_effect = RuntimeError("embedding service down")
    assert _run_weeks_with_loader(broken)[0][1:] == ["week 1", "week 2"]
    assert _run_weeks_with_loader(None) == (["week 1", "week 2"], 0)       # nothing embedded, no query built
    with patch("week_scheduler._queries_to_generate", side_effect=lambda *_: (1 / 0 for _ in [0])):
        assert _run_weeks_with_loader(MagicMock())[0] == ["week 1", "week 2"]


def test_the_week_total_counts_a_complex_by_its_components():
    """`_add_to_week` reads volume.session_comp_reps: the dict validate_session returned."""
    from validate import validate_session
    from week_scheduler import _add_to_week, _WeekState
    exercises = [
        *_generation_result().exercises,
        {"exercise_name": "Snatch + Overhead Squat", "exercise_order": 2, "sets": 4, "reps": 3, "intensity_pct": 75.0,
         "intensity_reference": "snatch", "complex_id": 7, "rest_seconds": 120,
         "complex": {"intensity_reference": "snatch", "exercises_ordered": [
             {"exercise_name": "Snatch", "reps": 1}, {"exercise_name": "Overhead Squat", "reps": 2}]}},
        {"exercise_name": "Back Squat", "exercise_order": 3, "sets": 5, "reps": 5, "intensity_pct": 75.0,
         "intensity_reference": "back_squat", "rest_seconds": 120}]
    week = _WeekState()
    _add_to_week(week, 1, exercises)
    assert week.cumulative_reps == {"70-80": 4 * 3 + 4 * 1}
    assert week.cumulative_reps == validate_session(exercises, _week_target(), [], {}).session_comp_reps
    _add_to_week(week, 2, _generation_result().exercises)
    _add_to_week(week, 3, [])                                               # a failed session adds nothing
    assert week.cumulative_reps == {"70-80": 28}
    assert [ex["day_number"] for ex in week.already_prescribed] == [1, 1, 1, 2]


def test_a_repair_saved_with_errors_stays_in_the_review_banner():
    """A repaired slot left the banner even when the new session was itself flagged."""
    from week_scheduler import SlotResult
    flagged = _generation_result()
    flagged.status = "flagged"
    exercises = flagged.exercises

    def rationale(repaired):
        with ExitStack() as stack:
            mocks = _full_mock_stack(stack, overrides={"plan": _multi_week_plan(1, 3), "generate": flagged})
            stack.enter_context(patch("orchestrator._repair_from_audit", return_value=({}, repaired)))
            run(1, _settings())
        return next(c.args[2][0] for c in reversed(mocks["execute"].call_args_list) if "SET rationale" in c.args[1])

    kept = {(1, 1): SlotResult(1, 1, "kept", 5, False, exercises), (1, 2): SlotResult(1, 2, "kept", 6, True, exercises)}
    assert "3 session(s) ran out of retries" in rationale({})
    text = rationale(kept)
    assert text.startswith("# Review Before Activating\n2 session(s)") and "errors (see the generation log): W1D2, W1D3." in text
    all_clean = {(1, d): SlotResult(1, d, "kept", d, False, exercises) for d in (1, 2, 3)}
    assert "Review Before Activating" not in rationale(all_clean)


# ── RESUME-1: resume an aborted draft ─────────────────────────────────────────

import pytest  # noqa: E402


def _saved(week, day, sid):
    return {"week": week, "day": day, "label": "Snatch + Squat", "session_id": sid,
            "exercises": _generation_result().exercises}


def _resume_record(plan_):
    from program_resume import plan_snapshot
    return {"coach": None, "max_sessions": None, "plan": plan_snapshot(plan_),
            "effective_maxes": {"snatch": 100.0, "clean_and_jerk": 125.0}}


def test_plan_snapshot_round_trips_the_generation_shape():
    from program_resume import apply_plan_snapshot, plan_snapshot
    original = _multi_week_plan(3, 2)
    original.deload_week, original.intensity_ceiling_override = 3, 82.5
    rebuilt = apply_plan_snapshot(_program_plan(), plan_snapshot(original))
    assert rebuilt.weekly_targets == original.weekly_targets
    assert rebuilt.session_templates == original.session_templates
    assert (rebuilt.duration_weeks, rebuilt.sessions_per_week, rebuilt.deload_week,
            rebuilt.intensity_ceiling_override) == (3, 2, 3, 82.5)


def test_new_programs_store_the_resume_record():
    with ExitStack() as stack:
        mocks = _full_mock_stack(stack, overrides={"plan": _multi_week_plan(2, 2)})
        assert run(1, _settings(), week_concurrency=1) == 42
    insert = next(c for c in mocks["execute_returning"].call_args_list if "generated_programs" in c.args[1])
    params = json.loads(insert.args[2][10])    # program_store.insert_program order
    assert params["resume"]["plan"]["duration_weeks"] == 2
    assert len(params["resume"]["plan"]["weekly_targets"]) == 2
    assert params["resume"]["effective_maxes"] == {"snatch": 100.0, "clean_and_jerk": 125.0}


def test_resume_generates_only_the_missing_sessions_and_explains_the_whole_program():
    """Saved W1D1, W1D2, W2D1 are replayed (no LLM call, no INSERT); W2D2 and
    week 3 are generated; EXPLAIN sees all six in order; earlier spend is
    preloaded into the guard; the plan comes from the snapshot."""
    plan_ = _multi_week_plan(3, 2)
    saved = {(1, 1): _saved(1, 1, 7), (1, 2): _saved(1, 2, 8), (2, 1): _saved(2, 1, 9)}
    for concurrency in (1, 4):
        calls = []
        with ExitStack() as stack:
            mocks = _full_mock_stack(stack, overrides={"plan": _program_plan()})
            mocks["generate"].side_effect = _gen_side_effect(calls)
            load = stack.enter_context(patch("orchestrator.load_resume", return_value=_resume_record(plan_)))
            stack.enter_context(patch("orchestrator.reopen_draft", return_value=(dict(saved), None, 0.03)))
            assert run(1, _settings(), resume_program_id=55, week_concurrency=concurrency) == 55
        load.assert_called_once()
        assert mocks["plan"].call_args.kwargs["block"] == {"phase": "accumulation", "weeks": 3}
        assert sorted((w, d) for w, d, _, _ in calls) == [(2, 2), (3, 1), (3, 2)], concurrency
        assert _session_insert_slots(mocks) == [(2, 2), (3, 1), (3, 2)]
        assert not any("generated_programs" in c.args[1] and "INSERT" in c.args[1]
                       for c in mocks["execute_returning"].call_args_list)
        sessions = mocks["explain"].call_args.kwargs["program_sessions"]
        assert [(s["week"], s["day"]) for s in sessions] == [(w, d) for w in (1, 2, 3) for d in (1, 2)]
        assert [s["session_id"] for s in sessions[:3]] == [7, 8, 9]
        # week 2's generated session saw the replayed W2D1 in its already-prescribed list
        w2d2 = next(c for c in mocks["generate"].call_args_list if c.kwargs["week_number"] == 2)
        assert any(ex.get("day_number") == 1 for ex in w2d2.kwargs["week_already_prescribed"])


def test_resume_keeps_saved_flagged_sessions_in_the_review_banner():
    """BUG-80: a replayed slot never joined `outcome.flagged`, so the finished
    program no longer asked for the session saved before the stop to be checked."""
    saved = {(1, 1): _saved(1, 1, 7), (1, 2): {**_saved(1, 2, 8), "flagged": True}}
    for concurrency in (1, 4):
        with ExitStack() as stack:
            mocks = _full_mock_stack(stack, overrides={"plan": _program_plan()})
            stack.enter_context(patch("orchestrator.load_resume",
                                      return_value=_resume_record(_multi_week_plan(3, 2))))
            stack.enter_context(patch("orchestrator.reopen_draft", return_value=(dict(saved), None, 0.03)))
            assert run(1, _settings(), resume_program_id=55, week_concurrency=concurrency) == 55
        rationale = next(c.args[2][0] for c in mocks["execute"].call_args_list if "SET rationale" in c.args[1])
        assert rationale.startswith("# Review Before Activating"), concurrency
        assert "1 session(s) ran out of retries" in rationale and "W1D2" in rationale


def test_resume_refuses_another_athletes_or_a_non_draft_program():
    from program_resume import ResumeError, load_resume
    conn = MagicMock()
    with patch("program_resume.fetch_all", return_value=[{"athlete_id": 2, "status": "draft",
                                                       "generation_params": {"resume": {"x": 1}}}]):
        with pytest.raises(ResumeError):
            load_resume(conn, 5, athlete_id=1)
    with patch("program_resume.fetch_all", return_value=[{"athlete_id": 1, "status": "active",
                                                       "generation_params": {"resume": {"x": 1}}}]):
        with pytest.raises(ResumeError):
            load_resume(conn, 5, athlete_id=1)
    with patch("program_resume.fetch_all", return_value=[{"athlete_id": 1, "status": "draft",
                                                       "generation_params": '{"model": "m"}'}]):
        with pytest.raises(ResumeError, match="before resume support"):
            load_resume(conn, 5, athlete_id=1)
    with ExitStack() as stack:
        mocks = _full_mock_stack(stack)
        assert run(1, _settings(), resume_program_id=5) is None      # fetch_all → [] → not found
    mocks["generate"].assert_not_called()


def test_an_aborted_concurrent_run_keeps_every_finished_session():
    """A worker week that aborts (FlexUnavailable) keeps the sessions it did
    finish, and weeks that completed are saved too — a resume then pays only
    for the rest."""
    from shared.llm import FlexUnavailable
    others_done = threading.Event()
    finished = []
    lock = threading.Lock()

    def _fake(**kw):
        w, d = kw["week_number"], kw["day_number"]
        if (w, d) == (3, 2):
            assert others_done.wait(10)
            raise FlexUnavailable("standard not approved")
        with lock:
            finished.append((w, d))
            if {(2, 2), (4, 2)} <= set(finished):
                others_done.set()
        return _generation_result()

    with ExitStack() as stack:
        mocks = _full_mock_stack(stack, overrides={"plan": _multi_week_plan(4, 2)})
        mocks["generate"].side_effect = _fake
        assert run(1, _settings(), week_concurrency=4) is None
    assert sorted(_session_insert_slots(mocks)) == [(1, 1), (1, 2), (2, 1), (2, 2), (3, 1), (4, 1), (4, 2)]


# ── DOG-2e: a mid-block deload starts a new wave ─────────────────────────────

def _deload_plan(weeks=8, days=2, deloads=(4, 8)):
    import dataclasses
    p = _multi_week_plan(weeks, days)
    p.weekly_targets = [dataclasses.replace(wt, is_deload=wt.week_number in deloads) for wt in p.weekly_targets]
    return p


def _named_gen_side_effect(record):
    """generate stand-in whose exercise is named after its week ("Lift W5"),
    so a block template shows which week it was summarised from."""
    lock = threading.Lock()

    def _fake(**kw):
        with lock:
            record.append((kw["week_number"], kw["day_number"]))
        ex = {**_generation_result().exercises[0], "exercise_name": f"Lift W{kw['week_number']}"}
        return _generation_result(exercises=[ex])
    return _fake


def test_wave_anchor_weeks_restart_after_a_mid_block_deload():
    from phase_profiles import wave_anchor_weeks
    wts = _deload_plan(8, 1, deloads=(4, 8)).weekly_targets
    assert wave_anchor_weeks(wts) == {1: 1, 2: 1, 3: 1, 4: 1, 5: 5, 6: 5, 7: 5, 8: 5}
    # no mid-block deload (none, or only the last week): one wave on week 1
    assert set(wave_anchor_weeks(_deload_plan(6, 1, deloads=()).weekly_targets).values()) == {1}
    assert set(wave_anchor_weeks(_deload_plan(4, 1, deloads=(4,)).weekly_targets).values()) == {1}
    # deload every 3 weeks in 9
    every3 = wave_anchor_weeks(_deload_plan(9, 1, deloads=(3, 6, 9)).weekly_targets)
    assert every3 == {1: 1, 2: 1, 3: 1, 4: 4, 5: 4, 6: 4, 7: 7, 8: 7, 9: 7}
    # back-to-back deloads stay in the wave they close
    assert wave_anchor_weeks(_deload_plan(6, 1, deloads=(3, 4)).weekly_targets) == {
        1: 1, 2: 1, 3: 1, 4: 1, 5: 5, 6: 5}
    assert wave_anchor_weeks([]) == {}


def test_waves_split_the_schedule_at_each_anchor():
    from phase_profiles import wave_anchor_weeks
    from week_scheduler import schedule_weeks, split_waves
    p = _deload_plan(8, 2, deloads=(4, 8))
    anchors = wave_anchor_weeks(p.weekly_targets)
    waves = split_waves(schedule_weeks(p, None), anchors)
    assert [[wt.week_number for wt, _ in w] for w in waves] == [[1, 2, 3, 4], [5, 6, 7, 8]]
    # a session cap that stops inside wave 1 leaves one wave
    assert [[wt.week_number for wt, _ in w] for w in split_waves(schedule_weeks(p, 5), anchors)] == [[1, 2, 3]]


def test_block_template_rotation_wording_only_on_a_new_wave():
    from session_prompt import _block_template_section, build_session_prompt
    retrieval = _retrieval_context()
    retrieval.available_exercises = [{"name": "Snatch", "id": 1, "movement_family": "snatch"}]
    kwargs = dict(
        athlete_context=_athlete_context(), week_target=_week_target(5),
        session_template=_session_template(1), retrieval_context=retrieval,
        plan=_multi_week_plan(8, 1), already_prescribed=[], session_rep_target=15,
        cumulative_comp_reps=0, context_chunks=[],
    )
    days = {1: "Snatch 4x3 @ 75%"}
    default = build_session_prompt(**kwargs, block_anchor=BlockAnchor(templates=days))
    # the defaults are the pre-DOG-2e prompt, byte for byte
    assert build_session_prompt(**kwargs, block_anchor=BlockAnchor(1, days, False)) == default
    assert _block_template_section("X", 2) == _block_template_section("X", 2, 1, False)
    assert "rotate variants" not in default

    rotate = build_session_prompt(**kwargs, block_anchor=BlockAnchor(1, days, True))
    assert "## Block Template (Week 1, Day 1) — new wave: rotate variants\n" in rotate
    assert "Week 1 prescribed this day as: Snatch 4x3 @ 75%" in rotate
    assert "rotate variants: swap the competition-lift variants and the accessories" in rotate
    assert "keep the same exercise selection" not in rotate

    later = build_session_prompt(**kwargs, block_anchor=BlockAnchor(5, days))
    assert "## Block Template (Week 5, Day 1)\nWeek 5 prescribed this day as: Snatch 4x3 @ 75%" in later
    assert "keep the same exercise selection and order" in later and "rotate variants" not in later


def test_mid_block_deload_regenerates_the_anchor_after_it():
    """8 weeks, deloads 4 and 8: weeks 1-4 anchored on week 1; week 5 is shown
    week 1 with the rotation instruction, after week 1 (sequentially: after every
    week <= 4); weeks 6-8 anchored on week 5. Retrieval stays on the main thread in
    (week, day) order and rows are inserted in (week, day) order."""
    slots = [(w, d) for w in range(1, 9) for d in (1, 2)]
    for concurrency in (1, 4):
        calls, retrieved = [], []

        def _retrieve(*args, _out=retrieved, **kw):
            _out.append((args[4].week_number, args[3].day_number, threading.get_ident()))
            return []

        with ExitStack() as stack:
            mocks = _full_mock_stack(stack, overrides={"plan": _deload_plan(8, 2, deloads=(4, 8))})
            mocks["generate"].side_effect = _named_gen_side_effect(calls)
            stack.enter_context(patch("week_scheduler.retrieve_session_context", side_effect=_retrieve))
            assert run(1, _settings(), week_concurrency=concurrency) == 42

        assert sorted(calls) == slots
        pos = {slot: i for i, slot in enumerate(calls)}
        before_week_5 = (1,) if concurrency > 1 else (1, 2, 3, 4)          # PERF-1: it only needs week 1
        assert max(pos[(w, d)] for w in before_week_5 for d in (1, 2)) < min(pos[(5, 1)], pos[(5, 2)])
        assert max(pos[(5, 1)], pos[(5, 2)]) < min(pos[(w, d)] for w in range(6, 9) for d in (1, 2))
        assert [(w, d) for w, d, _ in retrieved] == slots, concurrency
        assert {t for _, _, t in retrieved} == {threading.get_ident()}
        assert _session_insert_slots(mocks) == slots

        by_slot = {
            (c.kwargs["week_target"].week_number, c.kwargs["session_template"].day_number):
                _anchor_view(c)
            for c in mocks["build_session_prompt"].call_args_list
        }
        for d in (1, 2):
            assert by_slot[(1, d)] == (None, 1, False)
            for w in (2, 3, 4):                                   # the deload closes wave 1
                assert by_slot[(w, d)] == ("Lift W1 4x3 @ 75%", 1, False)
            assert by_slot[(5, d)] == ("Lift W1 4x3 @ 75%", 1, True)
            for w in (6, 7, 8):
                assert by_slot[(w, d)] == ("Lift W5 4x3 @ 75%", 5, False)


def test_the_next_waves_anchor_week_runs_beside_the_rest_of_the_wave():
    """PERF-1: week 5 needs only week 1, so it overlaps weeks 2-4, and weeks 6-8
    start as soon as it is done — here while week 2 is still generating. Rows
    still go in by (week, day), on the main connection."""
    slots = [(w, d) for w in range(1, 9) for d in (1, 2)]
    together = threading.Barrier(4, timeout=10)            # weeks 2, 3, 4 and 5
    week_6_started = threading.Event()

    def _fake(**kw):
        week, day = kw["week_number"], kw["day_number"]
        if week in (2, 3, 4, 5) and day == 1:
            together.wait()
        if week == 6:
            week_6_started.set()
        if (week, day) == (2, 2):
            assert week_6_started.wait(10), "week 6 waited for the previous wave"
        return _generation_result()

    with ExitStack() as stack:
        mocks = _full_mock_stack(stack, overrides={"plan": _deload_plan(8, 2, deloads=(4, 8))})
        mocks["generate"].side_effect = _fake
        assert run(1, _settings(), week_concurrency=8) == 42
    assert _session_insert_slots(mocks) == slots
    sessions = mocks["explain"].call_args.kwargs["program_sessions"]
    assert [(s["week"], s["day"]) for s in sessions] == slots


def test_every_wave_is_generated_whatever_order_the_weeks_finish_in():
    """Several short waves with random delays: no stage is lost, none runs twice."""
    import random
    import time as _time
    rng = random.Random(3)
    slots = [(w, d) for w in range(1, 11) for d in (1, 2)]
    for _ in range(15):
        delays = {s: rng.choice((0, 0, 0.001, 0.004)) for s in slots}
        calls = []

        def _fake(_calls=calls, _delays=delays, **kw):
            slot = (kw["week_number"], kw["day_number"])
            _calls.append(slot)
            _time.sleep(_delays[slot])
            return _generation_result()

        with ExitStack() as stack:
            mocks = _full_mock_stack(stack, overrides={"plan": _deload_plan(10, 2, deloads=(2, 4, 7))})
            mocks["generate"].side_effect = _fake
            assert run(1, _settings(), week_concurrency=rng.choice((2, 3, 8))) == 42
        assert sorted(calls) == slots
        assert _session_insert_slots(mocks) == slots


def test_a_failed_week_starts_no_later_wave_but_keeps_what_finished():
    """Week 3 fails while week 5 (the next anchor) runs beside it: week 5's
    sessions are saved for the resume, weeks 6-8 never start, the run fails with
    week 3's own error."""
    from week_scheduler import run_weeks, schedule_weeks
    plan_ = _deload_plan(8, 2, deloads=(4, 8))
    g = _generation_run(plan_)
    week_5_on_day_2 = threading.Event()

    def _fake(**kw):
        week, day = kw["week_number"], kw["day_number"]
        if week == 3:
            assert week_5_on_day_2.wait(10)
            raise RuntimeError("LLM down")
        if (week, day) == (5, 2):
            week_5_on_day_2.set()
            assert g.spend._stop.wait(10)               # week 5 finishes after week 3 failed
        return _generation_result()

    with ExitStack() as stack:
        mocks = _full_mock_stack(stack)
        mocks["generate"].side_effect = _fake
        with pytest.raises(RuntimeError, match="LLM down"):
            run_weeks(g, mocks["conn"], schedule_weeks(plan_, None), 8)
    saved = _session_insert_slots(mocks)
    assert {(5, 1), (5, 2)} <= set(saved) and saved == sorted(saved)
    assert not {w for w, _ in saved} & {3, 6, 7, 8}


def test_no_mid_block_deload_keeps_every_week_on_week_1():
    """A deload only in the last week: one wave, today's behaviour."""
    for concurrency in (1, 4):
        calls = []
        with ExitStack() as stack:
            mocks = _full_mock_stack(stack, overrides={"plan": _deload_plan(4, 2, deloads=(4,))})
            mocks["generate"].side_effect = _named_gen_side_effect(calls)
            assert run(1, _settings(), week_concurrency=concurrency) == 42
        later = [c for c in mocks["build_session_prompt"].call_args_list if c.kwargs["week_target"].week_number > 1]
        assert len(later) == 6
        for c in later:
            assert _anchor_view(c) == (
                "Lift W1 4x3 @ 75%", 1, False)


def test_resume_anchors_the_new_wave_on_a_saved_week_without_an_llm_call():
    """Weeks 1-5 are saved; week 5 (the post-deload anchor) is replayed and its
    sessions anchor weeks 6-8 — no generate call for week 5."""
    plan_ = _deload_plan(8, 2, deloads=(4, 8))
    saved = {}
    for w in range(1, 6):
        for d in (1, 2):
            row = _saved(w, d, 100 + w * 10 + d)
            row["exercises"] = [{**row["exercises"][0], "exercise_name": f"Saved W{w}"}]
            saved[(w, d)] = row
    for concurrency in (1, 4):
        calls = []
        with ExitStack() as stack:
            mocks = _full_mock_stack(stack, overrides={"plan": _program_plan()})
            mocks["generate"].side_effect = _named_gen_side_effect(calls)
            stack.enter_context(patch("orchestrator.load_resume", return_value=_resume_record(plan_)))
            stack.enter_context(patch("orchestrator.reopen_draft", return_value=(dict(saved), None, 0.1)))
            assert run(1, _settings(), resume_program_id=55, week_concurrency=concurrency) == 55
        assert sorted(calls) == [(w, d) for w in (6, 7, 8) for d in (1, 2)]
        prompts = mocks["build_session_prompt"].call_args_list
        assert len(prompts) == 6
        for c in prompts:
            assert c.kwargs["week_target"].week_number >= 6
            assert _anchor_view(c) == (
                "Saved W5 4x3 @ 75%", 5, False)


def test_resume_of_a_pre_dog2e_draft_keeps_every_week_on_the_first():
    """DOG-2i: a draft made before DOG-2e was generated with every week
    anchored on week 1, mid-block deload or not. Its snapshot has no
    anchor_scheme; resuming it must not start a new wave after the deload —
    weeks 6-8 stay anchored on the saved week 1, like weeks 2-5 were."""
    from program_resume import ANCHOR_SCHEME_WAVES, plan_snapshot
    plan_ = _deload_plan(8, 2, deloads=(4, 8))
    assert plan_snapshot(plan_)["anchor_scheme"] == ANCHOR_SCHEME_WAVES      # new drafts record it
    record = _resume_record(plan_)
    del record["plan"]["anchor_scheme"]
    saved = {}
    for w in range(1, 6):
        for d in (1, 2):
            row = _saved(w, d, 100 + w * 10 + d)
            row["exercises"] = [{**row["exercises"][0], "exercise_name": f"Saved W{w}"}]
            saved[(w, d)] = row
    for concurrency in (1, 4):
        calls = []
        with ExitStack() as stack:
            mocks = _full_mock_stack(stack, overrides={"plan": _program_plan()})
            mocks["generate"].side_effect = _named_gen_side_effect(calls)
            stack.enter_context(patch("orchestrator.load_resume", return_value=record))
            stack.enter_context(patch("orchestrator.reopen_draft", return_value=(dict(saved), None, 0.1)))
            assert run(1, _settings(), resume_program_id=55, week_concurrency=concurrency) == 55
        assert sorted(calls) == [(w, d) for w in (6, 7, 8) for d in (1, 2)]
        prompts = mocks["build_session_prompt"].call_args_list
        assert len(prompts) == 6
        for c in prompts:
            assert _anchor_view(c) == (
                "Saved W1 4x3 @ 75%", 1, False)


def test_reopen_draft_detaches_a_log_from_an_empty_session_and_deletes_it():
    """DOG-2j: an empty session with a training log used to survive the DELETE
    yet be left out of `saved`, so its regeneration hit UNIQUE(program_id,
    week, day) and every resume failed. The log is now detached (kept, as with
    program deletion) and the session deleted, so it is regenerated."""
    from program_resume import reopen_draft
    sessions = [{"id": 1, "week_number": 1, "day_number": 1, "session_label": "Snatch"},
                {"id": 2, "week_number": 1, "day_number": 2, "session_label": "Clean"}]
    exercises = [{"id": 10, "session_id": 1, "created_at": None, "exercise_name": "Snatch", "sets": 4}]

    def _fetch_all(conn, sql, params=None):
        if "FROM program_sessions" in sql:
            return sessions
        if "FROM session_exercises" in sql:
            return exercises
        if "DISTINCT ON" in sql:                             # program_audit.final_attempts_sql
            return [{"week_number": 1, "day_number": 1, "outcome": "flagged"},
                    {"week_number": 1, "day_number": 2, "outcome": "failed"}]
        if "generation_log" in sql:
            return [{"spent": 0.02}]
        raise AssertionError(sql)

    conn = MagicMock()
    with patch("program_resume.fetch_all", side_effect=_fetch_all), patch("program_resume.execute") as execute:
        saved, max_test, spent = reopen_draft(conn, 55)
    assert saved[(1, 1)]["flagged"] is True                  # BUG-80: still to be reviewed after the resume
    assert list(saved) == [(1, 1)] and max_test is None and spent == 0.02
    sqls = [(c.args[1], c.args[2]) for c in execute.call_args_list]
    detach = next(i for i, (sql, _) in enumerate(sqls) if "UPDATE training_logs SET session_id = NULL" in sql)
    delete = next(i for i, (sql, _) in enumerate(sqls) if sql.startswith("DELETE FROM program_sessions"))
    assert detach < delete                                   # detach before the FK would block the delete
    assert sqls[detach][1] == ([2],) and sqls[delete][1] == ([2],)
    assert "NOT EXISTS" not in sqls[delete][0]               # no empty session is left behind
    conn.commit.assert_called_once()


def test_flagged_sessions_head_the_rationale():
    """A session saved with unresolved validation errors is named in the rationale."""
    from orchestrator import _prefix_rationale_warnings
    out = _prefix_rationale_warnings("# Overview\nbody", None, 24, 24, [], ["W3D2"])
    assert out.startswith("# Review Before Activating\n1 session(s) ran out of retries")
    assert "W3D2" in out and out.endswith("# Overview\nbody")
    assert _prefix_rationale_warnings("x", None, 24, 24, []) == "x"


# ── AGENT-0a: the audit runs before EXPLAIN, is stored, and reaches the rationale ──

def test_program_audit_is_stored_and_passed_to_explain():
    with ExitStack() as stack:
        mocks = _full_mock_stack(stack)
        run(1, _settings())
    audit = mocks["explain"].call_args.kwargs["audit"]
    assert set(audit) >= {"counts", "findings", "weeks", "citations"}
    # fetch_all is mocked to [] here, so the stored program reads as empty: every slot is an error
    assert audit["counts"]["error"] >= 1
    stored = [c for c in mocks["execute"].call_args_list if "'audit'" in str(c.args[1])]
    assert len(stored) == 1
    # RAGX-6: the uncited-session count rides beside the report
    assert "'sessions_without_context'" in stored[0].args[1]
    assert stored[0].args[2][1] == audit["sessions_without_context"] == 0


def test_explain_is_skipped_past_the_deadline_and_the_note_heads_the_rationale():
    """BUG-7: EXPLAIN ran after the deadline (checked only before a session),
    so the job timed out while the thread finished the program. Past the
    deadline the resumable "Rationale Skipped" note is stored instead, ahead of
    any flagged-session banner so is_resumable still sees it."""
    import time as _time

    deadline = _time.monotonic() + 0.2

    def _slow_generate(**kwargs):
        assert kwargs["deadline"] == deadline              # the session's own calls are bounded too
        _time.sleep(0.3)
        return GenerationResult(**{**_generation_result().__dict__, "status": "flagged"})

    with ExitStack() as stack:
        mocks = _full_mock_stack(stack)
        mocks["generate"].side_effect = _slow_generate
        result = run(1, _settings(), deadline=deadline)
    assert result == 42
    mocks["explain"].assert_not_called()
    rationale = next(c.args[2][0] for c in mocks["execute"].call_args_list
                     if "SET rationale" in c.args[1])
    assert rationale.startswith("# Rationale Skipped — Time Limit\n")
    assert "# Review Before Activating" in rationale


def test_the_audit_reads_only_chunk_texts_the_run_never_showed():
    """PERF-8: the run holds the text of every chunk it put in a prompt; only a
    resumed draft's earlier chunks are read, and only once."""
    from orchestrator import _audit_report
    g = _generation_run(_multi_week_plan(1, 1))
    g.chunk_texts[5] = "Snatch volume in accumulation"
    chunk_reads = []

    def _fetch(conn, sql, params=None):
        if "FROM generation_log" in sql:
            return [{"week_number": 1, "day_number": 1, "retrieval_set": [{"label": "C1", "id": 5},
                                                                         {"label": "C2", "id": 9}]}]
        if "FROM knowledge_chunks" in sql:
            chunk_reads.append(params[0])
            return [{"id": 9, "raw_content": "Snatch technique"}]
        if "FROM program_sessions" in sql:
            return [{"week_number": 1, "day_number": 1, "session_label": "Snatch", "exercise_name": "Snatch",
                     "sets": 4, "reps": 3, "intensity_pct": 75.0, "intensity_reference": "snatch",
                     "selection_rationale": "Main lift [C1] [C2]", "source_chunk_ids": [5, 9]}]
        return []

    with patch("orchestrator.fetch_all", side_effect=_fetch):
        first, second = _audit_report(g, MagicMock()), _audit_report(g, MagicMock())
    assert chunk_reads == [[9]]
    assert first == second and first["citations"]["checked"] == 2


def test_importing_the_orchestrator_does_not_configure_logging():
    """REFAC-47: the web worker and the eval CLIs import it and set up their own."""
    import ast
    tree = ast.parse((Path(__file__).parent.parent / "orchestrator.py").read_text(encoding="utf-8"))
    at_import = [n for n in tree.body if not isinstance(n, ast.If)]
    assert not any(isinstance(n, ast.Attribute) and n.attr == "basicConfig"
                   for top in at_import for n in ast.walk(top))


def test_a_failing_audit_never_fails_the_program():
    with ExitStack() as stack:
        mocks = _full_mock_stack(stack)
        stack.enter_context(patch("orchestrator.audit_program", side_effect=RuntimeError("boom")))
        result = run(1, _settings())
    assert result == 42
    assert mocks["explain"].call_args.kwargs["audit"] is None
