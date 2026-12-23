# tests/test_prompt_structure.py
"""
TEST-19: the session prompt's structure, independent of its wording (the
golden fixtures pin the bytes). The static prefix is what the prompt cache
keys on, so nothing that changes between two sessions of a program may reach it.
"""

import inspect
import re

import pytest
from models import BlockAnchor, SessionTemplate, WeekTarget
from session_prompt import build_session_prompt, split_prompt_for_caching
from tests.test_generate_utils import _chunk, _make_athlete, _make_plan, _make_retrieval

from shared.constants import PROMPT_STATIC_DYNAMIC_MARKER

_BASE = {
    "plan": _make_plan(duration_weeks=5),
    "week_target": WeekTarget(2, 1.0, 71.3, 81.7, 47, [2, 4], False),
    "session_template": SessionTemplate(1, "Snatch + Squat", "snatch", ["squat"], 0.30),
    "already_prescribed": [], "session_rep_target": 13,
    "cumulative_comp_reps": 0, "active_principles": [], "context_chunks": [],
}
# Program-level: the same for every session, so they may shape the prefix.
_PROGRAM_ARGS = {"athlete_context", "plan", "retrieval_context", "effective_maxes"}
_VARIATIONS = {
    "week_target": WeekTarget(4, 0.6, 58.3, 66.7, 23, [1, 3], True),
    "session_template": SessionTemplate(3, "Clean Variations", "clean", ["pull"], 0.2, notes="light day",
                                        accessory_families=["press"]),
    "already_prescribed": [{"day_number": 1, "exercise_name": "Snatch", "sets": 5, "reps": 2, "intensity_pct": 75}],
    "session_rep_target": 29,
    "cumulative_comp_reps": 17,
    "active_principles": [{"id": 8, "principle_name": "A rule", "recommendation": {"rest_seconds": 180},
                           "rationale": "why", "priority": 9}],
    "context_chunks": [_chunk(5, "periodization", "A passage about training.")],
    "block_anchor": BlockAnchor(templates={1: "Snatch 5x2 @ 75%"}),
    "session_note": "Swap the squat for something easier on the knees.",
}


def _build(athlete=None, retrieval=None, **overrides) -> str:
    return build_session_prompt(athlete or _make_athlete(), retrieval_context=retrieval or _make_retrieval(),
                                **{**_BASE, **overrides})


def _split(**overrides) -> tuple[str, str]:
    return split_prompt_for_caching(_build(**overrides))


def test_every_argument_is_classified():
    """A new build_session_prompt argument goes into _PROGRAM_ARGS (constant for
    the program) or _VARIATIONS (then the prefix test below covers it)."""
    args = set(inspect.signature(build_session_prompt).parameters)
    assert args == _PROGRAM_ARGS | set(_VARIATIONS)


@pytest.mark.parametrize("arg", sorted(_VARIATIONS))
def test_static_prefix_ignores_every_session_argument(arg):
    static, tail = _split()
    other_static, other_tail = _split(**{arg: _VARIATIONS[arg]})
    assert static and other_static == static
    assert other_tail != tail, f"{arg} no longer reaches the prompt: this case tests nothing"


def test_a_built_prompt_carries_its_split_through_a_retry():
    """REFAC-43: the prompt is its own text, and a repair suffix extends the
    dynamic part; a stored prompt (a plain string) splits the same way."""
    prompt = _build(**_VARIATIONS)
    assert prompt.text == prompt == prompt.static + prompt.dynamic and type(prompt.text) is str
    assert prompt.dynamic.startswith(PROMPT_STATIC_DYNAMIC_MARKER)
    assert split_prompt_for_caching(str(prompt.text)) == (prompt.static, prompt.dynamic)
    retry = prompt + "\n\nFix these issues"
    assert split_prompt_for_caching(retry) == (prompt.static, prompt.dynamic + "\n\nFix these issues")
    assert retry == prompt.text + "\n\nFix these issues"


def test_static_prefix_ignores_all_of_them_together():
    assert _split(**_VARIATIONS)[0] == _split()[0]


@pytest.mark.parametrize("overrides", [{}, _VARIATIONS], ids=["minimal", "everything"])
def test_marker_appears_once_and_sections_do_not_repeat(overrides):
    prompt = _build(**overrides)
    assert prompt.count(PROMPT_STATIC_DYNAMIC_MARKER) == 1
    headers = re.findall(r"^## .*$", prompt, re.M)
    assert len(headers) == len(set(headers)), headers


def test_no_week_dependent_text_above_the_marker():
    static, tail = _split(**_VARIATIONS, plan=_make_plan("realization", 5))   # the phase too stays below it
    for token in ("58.3", "66.7", "realization", "Clean Variations", "light day", "## Regenerate Request",
                  "## Block Template", "## Programming Context", "## Active Principles"):
        assert token not in static, token
    for token in ("realization", "Clean Variations", "## Regenerate Request", "## Programming Context"):
        assert token in tail, token
    assert not re.search(r"\bWeek \d|\bDay \d|Deload week:|Intensity (range|ceiling):", static)


def _sections(prompt: str) -> dict[str, str]:
    parts = re.split(r"^(## .*)$", prompt, flags=re.M)
    return {h: body.strip() for h, body in zip(parts[1::2], parts[2::2], strict=True)}


@pytest.mark.parametrize("overrides", [{}, _VARIATIONS], ids=["minimal", "everything"])
def test_no_section_is_an_empty_header(overrides):
    for header, body in _sections(_build(**overrides)).items():
        assert body and body.lower() not in ("none", "n/a", "[]", "{}"), header


def test_sections_with_nothing_to_say_are_dropped():
    """DOG-2n. Previous Program always prints: "first program" is information."""
    athlete = _make_athlete()
    athlete.maxes = {"snatch": 100.0}
    headers = " | ".join(_sections(_build(athlete)))
    for title in ("Lift Ratios", "Recent Training", "Fault Correction", "Exercises to Avoid", "Injury Substitutions",
                  "Active Principles", "Similar Completed Programs", "Available Complexes",
                  "Block Template", "Regenerate Request", "Coach Instructions"):
        assert title not in headers, headers
    assert "Previous Program" in headers and "Available Exercises" in headers
