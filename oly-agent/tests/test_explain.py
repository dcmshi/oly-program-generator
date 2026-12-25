# oly-agent/tests/test_explain.py
"""
Tests for the EXPLAIN step (explain.py).

_build_explain_prompt is pure — tested directly.
explain() tested with a mocked LLM client to verify error handling.

Run: PYTHONUTF8=1 uv run pytest tests/test_explain.py
"""

import sys
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).parent.parent))

from explain import _build_explain_prompt, explain
from models import AthleteContext, ProgramPlan, SessionTemplate, WeekTarget

from shared.config import Settings

# ── Fixtures ────────────────────────────────────────────────────────────────

def _settings(**overrides):
    return Settings(**{"explanation_model": "claude-sonnet-4-6", "explanation_temperature": 0.7,
                       "max_generation_retries": 2, "retry_delay_seconds": 0.0, **overrides})

def _ctx(level="intermediate", faults=None, weeks_to_comp=None, goal="general_strength",
         sessions_per_week=4):
    return AthleteContext(
        athlete={"name": "Test"},
        level=level,
        maxes={"snatch": 100.0, "clean_and_jerk": 120.0},
        active_goal={"goal": goal},
        previous_program=None,
        recent_logs=[],
        technical_faults=faults or [],
        injuries=[],
        sessions_per_week=sessions_per_week,
        weeks_to_competition=weeks_to_comp,
    )

def _plan(phase="accumulation", duration_weeks=4, deload_week=4):
    weekly_targets = [
        WeekTarget(week_number=w, volume_modifier=1.0 if w < 4 else 0.6,
                   intensity_floor=70, intensity_ceiling=80,
                   total_competition_lift_reps=20, reps_per_set_range=[3, 5],
                   is_deload=(w == deload_week))
        for w in range(1, duration_weeks + 1)
    ]
    session_templates = [
        SessionTemplate(day_number=1, label="Snatch + Squat", primary_movement="snatch",
                        secondary_movements=["squat"], session_volume_share=0.30)
    ]
    return ProgramPlan(
        phase=phase, duration_weeks=duration_weeks, sessions_per_week=4,
        deload_week=deload_week, weekly_targets=weekly_targets,
        session_templates=session_templates, active_principles=[],
    )

def _sessions():
    return [{
        "week": 1, "day": 1, "label": "Snatch + Squat",
        "exercises": [
            {"exercise_name": "Snatch", "sets": 5, "reps": 3,
             "intensity_pct": 75, "intensity_reference": "snatch"},
            {"exercise_name": "Back Squat", "sets": 4, "reps": 4,
             "intensity_pct": 80, "intensity_reference": "back_squat"},
        ],
    }]


# ── _build_explain_prompt — pure ─────────────────────────────────────────────

def test_prompt_contains_athlete_level():
    prompt = _build_explain_prompt(_ctx(level="advanced"), _plan(), _sessions())
    assert "advanced" in prompt

def test_prompt_contains_phase():
    prompt = _build_explain_prompt(_ctx(), _plan(phase="intensification"), _sessions())
    assert "intensification" in prompt

def test_prompt_contains_duration():
    prompt = _build_explain_prompt(_ctx(), _plan(duration_weeks=4), _sessions())
    assert "4" in prompt

def test_prompt_contains_sample_exercises():
    prompt = _build_explain_prompt(_ctx(), _plan(), _sessions())
    assert "Snatch" in prompt
    assert "Back Squat" in prompt

def test_prompt_shows_competition_weeks_when_set():
    prompt = _build_explain_prompt(_ctx(weeks_to_comp=8), _plan(), _sessions())
    assert "8 weeks out" in prompt

def test_prompt_shows_no_competition_date_when_none():
    prompt = _build_explain_prompt(_ctx(weeks_to_comp=None), _plan(), _sessions())
    assert "no competition date" in prompt

def test_prompt_shows_competition_this_week_when_zero():
    # Regression (A-M8): weeks_to_comp == 0 (meet within a week) is the most
    # time-critical case and must NOT be misreported as "no competition date".
    prompt = _build_explain_prompt(_ctx(weeks_to_comp=0), _plan(), _sessions())
    assert "competition this week" in prompt
    assert "no competition date" not in prompt

def test_prompt_shows_faults():
    prompt = _build_explain_prompt(_ctx(faults=["forward_miss"]), _plan(), _sessions())
    assert "forward_miss" in prompt

def test_prompt_no_faults_says_none():
    prompt = _build_explain_prompt(_ctx(faults=[]), _plan(), _sessions())
    assert "none identified" in prompt

def test_prompt_marks_deload_week():
    prompt = _build_explain_prompt(_ctx(), _plan(deload_week=4), _sessions())
    assert "DELOAD" in prompt

def test_prompt_handles_empty_sessions():
    # Should not raise even with no sessions
    prompt = _build_explain_prompt(_ctx(), _plan(), [])
    assert len(prompt) > 0


# ── explain() — mocked LLM client ───────────────────────────────────────────

def test_explain_returns_rationale_text():
    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.content = [MagicMock(text="This is the rationale.")]
    mock_response.usage = MagicMock(input_tokens=100, output_tokens=50)
    mock_client.messages.create.return_value = mock_response

    # explain returns (rationale, input_tokens, output_tokens) so the
    # orchestrator can count its spend (AGT-L7)
    rationale, in_tok, out_tok, _cost = explain(_ctx(), _plan(), _sessions(), mock_client, _settings())
    assert rationale == "This is the rationale."
    assert (in_tok, out_tok) == (100, 50)

def test_explain_calls_llm_with_correct_model():
    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.content = [MagicMock(text="Rationale.")]
    mock_response.usage = MagicMock(input_tokens=50, output_tokens=30)
    mock_client.messages.create.return_value = mock_response

    explain(_ctx(), _plan(), _sessions(), mock_client, _settings())
    call_kwargs = mock_client.messages.create.call_args[1]
    assert call_kwargs["model"] == "claude-sonnet-4-6"

def test_explain_makes_no_call_past_the_deadline_and_bounds_one_near_it():
    """BUG-7: EXPLAIN ran past the job timeout. Past the deadline it sends
    nothing and returns the failure note (a stopped-run marker); near it the
    call is sent once with the time left as its timeout."""
    import time as _time

    mock_client = MagicMock()
    rationale, in_tok, out_tok, cost = explain(_ctx(), _plan(), _sessions(), mock_client, _settings(),
                                               deadline=_time.monotonic() - 1)
    assert rationale.startswith("[Rationale generation failed") and "deadline" in rationale
    assert (in_tok, out_tok, cost) == (0, 0, 0.0)
    mock_client.messages.create.assert_not_called()

    mock_response = MagicMock(stop_reason="end_turn")
    mock_response.content = [MagicMock(text="Rationale.")]
    mock_response.usage = MagicMock(input_tokens=50, output_tokens=30)
    mock_client.messages.create.return_value = mock_response
    rationale, *_ = explain(_ctx(), _plan(), _sessions(), mock_client, _settings(),
                            deadline=_time.monotonic() + 20)
    assert rationale == "Rationale."
    assert 0 < mock_client.messages.create.call_args.kwargs["timeout"] <= 20


def test_explain_returns_error_string_on_llm_failure():
    mock_client = MagicMock()
    mock_client.messages.create.side_effect = RuntimeError("API down")

    rationale, in_tok, out_tok, _cost = explain(_ctx(), _plan(), _sessions(), mock_client, _settings())
    assert "failed" in rationale.lower() or "error" in rationale.lower()
    assert (in_tok, out_tok) == (0, 0)


# ── Runner ───────────────────────────────────────────────────────────────────

# ── Claude 5 request shape ───────────────────────────────────────────────────

def test_explain_drops_temperature_and_reads_text_blocks_on_opus_5():
    from types import SimpleNamespace

    v5 = _settings(explanation_model="claude-opus-5", explanation_thinking="adaptive", explanation_effort="medium",
                   explanation_max_tokens=2048)

    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.content = [SimpleNamespace(type="thinking", thinking="…"),
                             SimpleNamespace(type="text", text="Rationale from v5.")]
    mock_response.usage = MagicMock(input_tokens=10, output_tokens=5)
    mock_response.stop_reason = "end_turn"
    mock_client.messages.create.return_value = mock_response

    rationale, _, _, _ = explain(_ctx(), _plan(), _sessions(), mock_client, v5)
    assert rationale == "Rationale from v5."
    kwargs = mock_client.messages.create.call_args[1]
    assert "temperature" not in kwargs
    assert kwargs["thinking"] == {"type": "adaptive"}
    assert kwargs["output_config"] == {"effort": "medium"}
    assert kwargs["max_tokens"] == 2048


def test_explain_sends_temperature_to_an_open_model():
    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.content = [MagicMock(text="Rationale.")]
    mock_response.usage = MagicMock(input_tokens=50, output_tokens=30)
    mock_client.messages.create.return_value = mock_response

    explain(_ctx(), _plan(), _sessions(), mock_client, _settings(explanation_model="moonshotai/kimi-k3"))
    assert mock_client.messages.create.call_args[1]["extra_body"]["temperature"] == 0.7   # config default (CLEAN-8)


def test_explain_omits_temperature_and_thinking_on_sonnet_4_6():
    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.content = [MagicMock(text="Rationale.")]
    mock_response.usage = MagicMock(input_tokens=50, output_tokens=30)
    mock_client.messages.create.return_value = mock_response

    explain(_ctx(), _plan(), _sessions(), mock_client, _settings())
    kwargs = mock_client.messages.create.call_args[1]
    assert "temperature" not in kwargs and kwargs["max_tokens"] == 2048
    assert "thinking" not in kwargs and "output_config" not in kwargs


def test_explain_surfaces_a_refusal_as_the_error_string():
    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.content = []
    mock_response.stop_reason = "refusal"
    mock_response.usage = MagicMock(input_tokens=12, output_tokens=3)
    mock_client.messages.create.return_value = mock_response

    rationale, in_tok, out_tok, cost = explain(_ctx(), _plan(), _sessions(), mock_client, _settings())
    assert rationale.startswith("[Rationale generation failed:") and "refusal" in rationale
    assert (in_tok, out_tok) == (12, 3) and cost > 0    # a refusal is still billed (FIX-4)


# ── MODEL-1: a rationale truncated at max_tokens is retried with a bigger budget

def test_explain_retries_with_a_bigger_budget_when_truncated():
    from types import SimpleNamespace

    truncated = MagicMock()
    truncated.content = []
    truncated.usage = MagicMock(input_tokens=10, output_tokens=1024)
    truncated.stop_reason = "max_tokens"
    ok = MagicMock()
    ok.content = [SimpleNamespace(type="text", text="Full rationale.")]
    ok.usage = MagicMock(input_tokens=10, output_tokens=400)
    ok.stop_reason = "end_turn"

    mock_client = MagicMock()
    mock_client.messages.create.side_effect = [truncated, ok]
    rationale, in_tok, out_tok, _cost = explain(_ctx(), _plan(), _sessions(), mock_client, _settings())
    assert rationale == "Full rationale."
    assert (in_tok, out_tok) == (20, 1424)               # the truncated attempt was paid too (FIX-4)
    assert [c.kwargs["max_tokens"] for c in mock_client.messages.create.call_args_list] == [2048, 4096]


def test_explain_gives_up_growing_at_the_ceiling():
    from shared.constants import LLM_MAX_TOKENS_CEILING

    truncated = MagicMock()
    truncated.content = [MagicMock(text="partial…")]
    truncated.usage = MagicMock(input_tokens=10, output_tokens=LLM_MAX_TOKENS_CEILING)
    truncated.stop_reason = "max_tokens"
    mock_client = MagicMock()
    mock_client.messages.create.return_value = truncated
    rationale, _, _, _ = explain(_ctx(), _plan(), _sessions(), mock_client, _settings(explanation_max_tokens=LLM_MAX_TOKENS_CEILING))
    assert rationale == "partial…" and mock_client.messages.create.call_count == 1

# ── DOG-1e: the rationale prompt names the previous block ────────────────────

def test_explain_prompt_mentions_the_previous_block():
    from explain import _build_explain_prompt, _previous_block_summary

    assert _previous_block_summary(None) == "none — first program"
    prev = {"phase": "general_prep", "duration_weeks": 11,
            "structure": {"cycles": [{"label": "Deficit Cycle", "weeks": (1, 3)}, {"label": "General Cycle", "weeks": (8, 11)}],
                          "most_used": [{"exercise_name": "Back Squat", "sessions": 15}, {"exercise_name": "Snatch", "sessions": 10}]},
            "outcome_summary": {"adherence_pct": 100.0}}
    line = _previous_block_summary(prev)
    assert line == "general_prep phase, 11 weeks; Deficit Cycle → General Cycle; built around Back Squat, Snatch; adherence 100.0%"

    ctx = _ctx()
    ctx.previous_program = prev
    prompt = _build_explain_prompt(ctx, _plan(), _sessions())
    assert f"Previous program: {line}" in prompt
    assert "Previous program: none — first program" in _build_explain_prompt(_ctx(), _plan(), _sessions())


# ── AGENT-0b: EXPLAIN sees every session ─────────────────────────────────────

def _ex(name, sets, reps, pct, ref, **kw):
    return {"exercise_name": name, "sets": sets, "reps": reps, "intensity_pct": pct,
            "intensity_reference": ref, **kw}


def test_program_view_has_one_line_per_session_in_order_without_warmups():
    from explain import program_view_lines

    sessions = [
        {"week": 2, "day": 1, "label": "Snatch", "exercises": [_ex("Snatch", 5, 2, 80, "snatch")]},
        {"week": 1, "day": 2, "label": "Clean", "exercises": [
            _ex("Clean", 2, 2, 55, "clean"),                         # warm-up ramp
            _ex("Clean + Front Squat", 4, 3, 75, "clean", complex_id=7, notes="complex 1+2"),
            _ex("Plank", 3, 30, None, None, rpe_target=7)]},
        {"week": 1, "day": 1, "label": "Snatch", "exercises": [_ex("Snatch", 5, 3, 75, "snatch")]},
    ]
    assert program_view_lines(sessions).splitlines() == [
        "W1 D1 Snatch: Snatch 5×3 @75%",
        "W1 D2 Clean: Clean + Front Squat 4×(1+2) @75%; Plank 3×30 RPE 7",
        "W2 D1 Snatch: Snatch 5×2 @80%",
    ]


def test_program_view_shortens_lines_then_cuts_the_tail_past_the_cap():
    from explain import program_view_lines

    from shared.constants import EXPLAIN_EXERCISES_PER_SESSION_WHEN_CAPPED as keep

    exs = [_ex(f"Exercise {i}", 4, 3, 75, "back_squat") for i in range(6)]
    sessions = [{"week": w, "day": 1, "exercises": exs} for w in range(1, 5)]
    full = program_view_lines(sessions)
    capped = program_view_lines(sessions, max_chars=len(full) - 1)
    assert all(f"+{6 - keep} more" in line for line in capped.splitlines())
    first = capped.splitlines()[0]
    cut = program_view_lines(sessions, max_chars=len(first) * 2 + 2)
    assert cut.splitlines()[-1] == "(… 2 more sessions not shown)"
    assert program_view_lines([]) == "(no sessions generated)"


def test_explain_prompt_shows_later_weeks_not_just_a_sample():
    sessions = _sessions() + [{"week": 4, "day": 1, "label": "Deload",
                               "exercises": [_ex("Power Snatch", 3, 2, 70, "snatch")]}]
    prompt = _build_explain_prompt(_ctx(), _plan(), sessions)
    assert "Sample Session" not in prompt
    assert "W4 D1 Deload: Power Snatch 3×2 @70%" in prompt


def test_explain_prompt_carries_the_audit_summary():
    report = {"counts": {"error": 1, "warning": 0, "info": 0},
              "findings": [{"severity": "error", "check": "block_shape", "week": 4, "day": None,
                            "exercise": None, "message": "deload has 60 comp-lift reps, not fewer than week 3's 55"}]}
    prompt = _build_explain_prompt(_ctx(), _plan(), _sessions(), report)
    assert "## Program Audit" in prompt
    assert "error [block_shape] W4 deload has 60 comp-lift reps" in prompt
    assert "## Program Audit" not in _build_explain_prompt(_ctx(), _plan(), _sessions())
