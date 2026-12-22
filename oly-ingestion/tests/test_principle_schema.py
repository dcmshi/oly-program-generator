# tests/test_principle_schema.py
"""
No-key tests for the principle condition schema (RAG-L9): unknown condition keys
are dropped at extraction time, and the extractor's key set matches what the
agent's principle_matcher can evaluate.

Run: PYTHONUTF8=1 uv run pytest tests/test_principle_schema.py -q
"""

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent.parent.parent / "oly-agent"))

from processors.principle_extractor import CONDITION_KEYS, PrincipleExtractor, sanitize_condition


def test_sanitize_condition_keeps_schema_keys_only():
    cond = {"phase": ["accumulation"], "movement_family": "snatch", "athlete_characteristics": "tall",
            "delay_minutes": 5, "weeks_out_from_competition": {"lte": 2}}
    assert sanitize_condition(cond) == {"phase": ["accumulation"], "movement_family": "snatch",
                                        "weeks_out_from_competition": {"lte": 2}}
    assert sanitize_condition(None) == {} and sanitize_condition("phase=x") == {}


def test_extract_window_strips_unknown_keys_before_building_principles():
    item = {
        "principle_name": "Taper rule", "category": "peaking", "rule_type": "guideline",
        "condition": {"weeks_out_from_competition": {"lte": 2}, "training_focus": "meet"},
        "recommendation": {"volume_modifier": 0.6}, "rationale": "r", "priority": 8,
    }
    message = MagicMock()
    message.content = [MagicMock(text=json.dumps([item]))]
    extractor = PrincipleExtractor(MagicMock(llm_model="claude-sonnet-5", llm_max_tokens=100, anthropic_api_key="k"))
    extractor._client = MagicMock()
    with patch("processors.principle_extractor.create_message_growing", return_value=message) as call:
        out = extractor._extract_window("text", "Book")
    assert len(out) == 1
    assert out[0].condition == {"weeks_out_from_competition": {"lte": 2}}
    # structured JSON out — never let a Sonnet 5 llm_model run adaptive thinking
    assert call.call_args.kwargs["thinking"] == {"type": "disabled"}
    assert call.call_args.kwargs["max_tokens"] == 100


def test_normalize_comparisons_to_matcher_form():
    """The schema's {"op", "values"} comparisons become the {"lte": 2} /
    {"between": [lo, hi]} dicts principle_matcher.compare evaluates; the
    pre-schema form passes through; malformed ones are dropped, not raised."""
    from processors.principle_extractor import normalize_comparisons

    assert normalize_comparisons({
        "weeks_out_from_competition": {"op": "lte", "values": [2]},
        "week_of_block": {"op": "between", "values": [3, 5]},
        "training_age_years": {"gte": 2},                       # old form
        "phase": ["accumulation"],
        "recent_make_rate": {"op": "lt", "values": []},          # malformed
        "rpe_average_last_week": {"op": "between", "values": [9]},   # malformed
    }) == {
        "weeks_out_from_competition": {"lte": 2},
        "week_of_block": {"between": [3, 5]},
        "training_age_years": {"gte": 2},
        "phase": ["accumulation"],
    }
    # sanitize_condition applies it after dropping unknown keys
    assert sanitize_condition({"week_of_block": {"op": "gte", "values": [3]}, "bogus": 1}) == {"week_of_block": {"gte": 3}}
    # and the matcher evaluates the result
    sys.path.insert(0, str(Path(__file__).parent.parent.parent / "oly-agent"))
    from principle_matcher import condition_matches
    cond = sanitize_condition({"week_of_block": {"op": "between", "values": [3, 5]}})
    assert condition_matches(cond, {"week_of_block": 4}) and not condition_matches(cond, {"week_of_block": 6})


def test_condition_keys_match_the_agent_matcher():
    """Drift guard: what the extractor keeps must be exactly what plan/orchestrator can evaluate."""
    from principle_matcher import KNOWN_CONDITION_KEYS

    assert set(CONDITION_KEYS) == set(KNOWN_CONDITION_KEYS)


def test_parse_response_coerces_out_of_enum_category_and_rule_type():
    """Open models via OpenRouter don't always honour schema enums (Kimi emitted
    category='hard_constraint' on Bompa); the row must not reach the DB enum."""
    from types import SimpleNamespace

    from processors.principle_extractor import PrincipleExtractor

    item = {"principle_name": "Eccentric spotter requirement", "category": "hard_constraint",
            "rule_type": "must", "condition": {}, "recommendation": {"spotter": True}, "rationale": "safety",
            "priority": 3}
    msg = SimpleNamespace(content=[SimpleNamespace(type="text", text='{"principles": [' + __import__("json").dumps(item) + ']}')])
    out = PrincipleExtractor._parse_response(msg, "Bompa")
    assert len(out) == 1
    assert out[0].category == "periodization" and out[0].rule_type == "hard_constraint"


def _reply(items):
    message = MagicMock()
    message.content = [MagicMock(text=json.dumps({"principles": items}))]
    return message


_ITEM = {"principle_name": "Taper rule", "category": "peaking", "rule_type": "guideline", "condition": {},
         "recommendation": {}, "rationale": "r", "priority": 5}


def test_empty_reply_for_a_real_window_is_re_asked():
    """Kimi K3 returned {"principles": []} at random for a window that yields
    rules on the next call (2026-09-22) — an empty reply is retried."""
    from shared.constants import PRINCIPLE_EMPTY_RETRY_MIN_CHARS
    extractor = PrincipleExtractor(MagicMock(llm_model="moonshotai/kimi-k3", llm_max_tokens=100))
    extractor._client = MagicMock()
    with patch("processors.principle_extractor.create_message_growing",
               side_effect=[_reply([]), _reply([_ITEM])]) as call:
        out = extractor._extract_window("x" * PRINCIPLE_EMPTY_RETRY_MIN_CHARS, "Book")
    assert len(out) == 1 and call.call_count == 2


def test_empty_reply_retries_are_bounded_and_short_text_is_not_retried():
    from shared.constants import PRINCIPLE_EMPTY_RETRIES, PRINCIPLE_EMPTY_RETRY_MIN_CHARS
    extractor = PrincipleExtractor(MagicMock(llm_model="moonshotai/kimi-k3", llm_max_tokens=100))
    extractor._client = MagicMock()
    with patch("processors.principle_extractor.create_message_growing", return_value=_reply([])) as call:
        assert extractor._extract_window("x" * PRINCIPLE_EMPTY_RETRY_MIN_CHARS, "Book") == []
    assert call.call_count == PRINCIPLE_EMPTY_RETRIES + 1
    with patch("processors.principle_extractor.create_message_growing", return_value=_reply([])) as call:
        assert extractor._extract_window("short", "Book") == []
    assert call.call_count == 1


def test_windows_never_emit_a_tail_the_previous_window_contains():
    """BUG-21: 15,001 chars gave windows of 8,000 / 7,501 / 1 — the last one a
    paid call on one character the second window already held."""
    from processors.principle_extractor import _PRINCIPLE_OVERLAP, _PRINCIPLE_WINDOW

    step = _PRINCIPLE_WINDOW - _PRINCIPLE_OVERLAP
    for n in (step * 2 + 1, step * 2 + 500, step * 2 + 501, step + _PRINCIPLE_WINDOW, 40_123):
        text = "".join(chr(65 + i % 26) for i in range(n))
        windows = PrincipleExtractor._windows(text)
        assert windows[-1] == text[(len(windows) - 1) * step:]        # still reaches the end
        assert all(len(w) == _PRINCIPLE_WINDOW for w in windows[:-1])
        if len(windows) > 1:                                          # the last one isn't inside the one before
            assert (len(windows) - 2) * step + _PRINCIPLE_WINDOW < n
    assert [len(w) for w in PrincipleExtractor._windows("a" * 15_001)] == [8_000, 7_501]


def test_a_failed_window_raises_instead_of_reading_as_no_principles():
    """BUG-54: `_extract_window` caught every Exception — retries exhausted, a
    timeout, unparseable JSON — and returned [], so the section counted as done
    and the checkpoint moved past it. It raises; `extract` lets it through."""
    import pytest
    extractor = PrincipleExtractor(MagicMock(llm_model="moonshotai/kimi-k3", llm_max_tokens=100))
    extractor._client = MagicMock()
    with patch("processors.principle_extractor.create_message_growing", side_effect=TimeoutError("read timed out")):
        with pytest.raises(TimeoutError):
            extractor._extract_window("text", "Book")
        with pytest.raises(TimeoutError):
            extractor.extract("text", "Book", 1)
    bad = MagicMock()
    bad.content = [MagicMock(text="not json at all")]
    with patch("processors.principle_extractor.create_message_growing", return_value=bad), \
            pytest.raises(ValueError):
        extractor._extract_window("text", "Book")


def test_enum_values_are_read_in_any_case():
    """MODEL-17: structured outputs don't guarantee enum casing. "Peaking" fell
    back to periodization, and a condition the matcher compares exactly
    ("Accumulation") never matched."""
    cond = {"phase": ["Accumulation", "REALIZATION"], "athlete_level": ["Advanced"], "movement_family": "Snatch",
            "week_of_block": {"op": "GTE", "values": [3]}}
    assert sanitize_condition(cond) == {"phase": ["accumulation", "realization"], "athlete_level": ["advanced"],
                                        "movement_family": "snatch", "week_of_block": {"gte": 3}}
    assert sanitize_condition({"phase": "Taper"}) == {"phase": "Taper"}          # not a member: left as it came

    item = {"principle_name": "Taper", "category": "Peaking", "rule_type": "Hard_Constraint", "condition": {},
            "recommendation": {}, "rationale": "r", "priority": 8}
    message = MagicMock()
    message.content = [MagicMock(text=json.dumps({"principles": [item, {**item, "category": "bogus"}]}))]
    first, second = PrincipleExtractor._parse_response(message, "Book")
    assert (first.category, first.rule_type) == ("peaking", "hard_constraint")
    assert second.category == "periodization"


def test_overlapping_windows_validates_and_covers_the_text():
    import pytest
    from processors.windows import overlapping_windows

    assert overlapping_windows("", 10, 2) == [""] and overlapping_windows("a" * 10, 10, 2) == ["a" * 10]
    assert overlapping_windows("abcdefghijk", 10, 2) == ["abcdefghij", "ijk"]
    for overlap in (-1, 10):
        with pytest.raises(ValueError):
            overlapping_windows("abc", 10, overlap)
