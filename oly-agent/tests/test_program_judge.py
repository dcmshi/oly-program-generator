# oly-agent/tests/test_program_judge.py
"""No-key, no-DB tests for the EVAL-4 program judge: what it sends, how it
reads and merges verdicts, and what it refuses."""

import json
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from eval import program_judge as pj
from eval.program_judge import (
    ProgramView,
    athlete_profile,
    build_compare_prompt,
    citation_batches,
    citation_pairs,
    combine_orders,
    compare_criteria,
    judge_citations,
    judge_pair,
    parse_compare,
    render_session,
)

from shared.checkpoint import Checkpoint

_SNAPSHOT = {"name": "Real Person", "email": "someone@example.com", "notes": "private", "id": 2,
             "date_of_birth": "1980-05-01", "level": "advanced", "technical_faults": ["slow_turnover"],
             "strength_limiters": [], "biological_sex": "male", "lift_emphasis": "balanced"}


def _ex(name, sets, reps, pct, ref=None, why=""):
    return {"exercise_name": name, "sets": sets, "reps": reps, "intensity_pct": pct,
            "intensity_reference": ref, "selection_rationale": why}


def _view(pid, coach=None, sessions=None, rsets=None, texts=None, rationale="# Rationale\nVolume builds."):
    sessions = sessions or [{"week": 1, "day": 1, "label": "Snatch", "exercises": [
        _ex("Snatch", 1, 2, 50, "snatch"), _ex("Snatch", 5, 2, 75, "snatch", "Main lift [C1]."),
        _ex("Back Squat", 4, 5, 78, "back_squat", "Leg strength [C2] [C1].")]}]
    return ProgramView(program_id=pid, athlete_id=2, phase="accumulation", duration_weeks=4, sessions_per_week=4,
                       athlete=athlete_profile(_SNAPSHOT, date(2026, 12, 10)), coach=coach or {},
                       rationale=rationale, sessions=sessions,
                       retrieval_sets=rsets if rsets is not None else {(1, 1): [
                           {"label": "C1", "id": 11, "session_query": "snatch session"},
                           {"label": "C2", "id": 12, "session_query": "snatch session", "population": "masters"}]},
                       chunk_texts=texts if texts is not None else {11: "Snatch at 70-80% for doubles.",
                                                                    12: "Older lifters need more recovery."})


def _reply(payload):
    return SimpleNamespace(type="message", stop_reason="end_turn", usage=None,
                           content=[SimpleNamespace(type="text", text=json.dumps(payload))])


def _verdicts(winner_by_key, overall):
    return {"criteria": [{"criterion": k, "reason": "r", "winner": w} for k, w in winner_by_key.items()],
            "overall_reason": "r", "overall": overall}


def test_the_athlete_is_described_by_training_fields_only():
    profile = athlete_profile(_SNAPSHOT, date(2026, 12, 10))
    assert profile["age_band"] == "masters" and profile["level"] == "advanced"
    assert not {"name", "email", "notes", "id", "date_of_birth"} & set(profile)
    assert "strength_limiters" not in profile                         # empty fields are left out
    prompt = build_compare_prompt(_view(1), _view(2))
    assert "example.com" not in prompt and "Real Person" not in prompt and "private" not in prompt


def test_warm_ups_are_marked_and_the_brief_criterion_appears_only_with_a_brief():
    line = render_session(_view(1).sessions[0])
    assert line.startswith("W1 D1 Snatch: Snatch 1×2 @50% (warm-up); Snatch 5×2 @75%")
    keys = [k for k, _, _ in compare_criteria(False)]
    assert "coach_brief" not in keys and keys[-1] == "rationale_fit" and keys[0] == "progression"
    assert "coach_brief" in [k for k, _, _ in compare_criteria(True)]
    prompt = build_compare_prompt(_view(1, coach={"note": "keep it under 85%", "intensity_cap": 85}), _view(2))
    assert "- coach_brief" in prompt and "note: keep it under 85%" in prompt


def test_a_reply_missing_a_criterion_is_rejected():
    keys = ["progression", "selection"]
    assert parse_compare(json.dumps(_verdicts({"progression": "A", "selection": "tie"}, "A")), keys) == \
        {"progression": "A", "selection": "tie", "overall": "A"}
    with pytest.raises(ValueError, match="selection"):
        parse_compare(json.dumps(_verdicts({"progression": "A"}, "A")), keys)


def test_a_side_wins_a_criterion_only_when_both_orders_pick_it():
    # order ab shows program a as A; order ba shows program b as A
    ab = {"progression": "A", "selection": "A", "dosing": "B", "overall": "tie"}
    ba = {"progression": "B", "selection": "A", "dosing": "A", "overall": "tie"}
    verdicts, agreement = combine_orders(ab, ba)
    assert verdicts == {"progression": "a", "selection": "tie", "dosing": "b", "overall": "tie"}
    assert agreement == pytest.approx(0.75)


def test_judge_pair_asks_both_orders_retries_a_bad_reply_and_checkpoints(tmp_path):
    keys = [k for k, _, _ in compare_criteria(False)]
    first = _verdicts(dict.fromkeys(keys, "A"), "A")                   # prefers whatever is shown first
    client = MagicMock()
    client.messages.create.side_effect = [_reply({"criteria": []}), _reply(first), _reply(first)]
    ck = Checkpoint(tmp_path / "j.json", resume=False)
    result = judge_pair(client, "z-ai/glm-5.3-flash", _view(9, rationale="NINE"), _view(4, rationale="FOUR"), ck)
    assert (result["program_a_id"], result["program_b_id"]) == (4, 9)
    assert set(result["criteria"].values()) == {"tie"} and result["order_consistency"] == 0
    prompts = [c.kwargs["messages"][0]["content"] for c in client.messages.create.call_args_list]
    assert prompts[1].index("FOUR") < prompts[1].index("NINE")          # order ab: the lower id first
    assert prompts[2].index("NINE") < prompts[2].index("FOUR")          # then swapped
    again = MagicMock()
    assert judge_pair(again, "z-ai/glm-5.3-flash", _view(4), _view(9),
                      Checkpoint(tmp_path / "j.json", resume=True)) == result
    again.messages.create.assert_not_called()                           # both orders came from the checkpoint


def test_citation_pairs_carry_the_shown_excerpt_and_skip_labels_without_text():
    view = _view(1, texts={11: "Snatch at 70-80% for doubles."})        # chunk 12's text missing
    pairs = citation_pairs(view)
    assert [(p["exercise"], p["label"], p["chunk_id"]) for p in pairs] == [("Snatch", "C1", 11), ("Back Squat", "C1", 11)]
    batches = citation_batches(citation_pairs(_view(1)), size=2)
    assert [[i for i, _ in b] for b in batches] == [[0, 2], [1]]       # grouped by chunk, numbered by position


def test_judge_citations_summarises_support_and_population_chunks_apart():
    client = MagicMock()
    client.messages.create.return_value = _reply({"judgments": [
        {"pair": 0, "reason": "r", "support": "supports"},
        {"pair": 1, "reason": "r", "support": "none"},
        {"pair": 2, "reason": "r", "support": "partial"}]})
    result = judge_citations(client, "m", _view(1))
    assert (result["pairs"], result["judged"], result["supports"], result["partial"], result["none"]) == (3, 3, 1, 1, 1)
    assert result["supported_share"] == pytest.approx(0.333)
    assert result["population_chunks"]["pairs"] == 1 and result["population_chunks"]["none"] == 1
    assert {d["chunk_id"] for d in result["details"]} == {11, 12}


def test_a_citation_batch_answered_in_part_is_retried_and_the_rest_left_unjudged():
    client = MagicMock()
    client.messages.create.return_value = _reply({"judgments": [{"pair": 0, "reason": "r", "support": "supports"}]})
    result = judge_citations(client, "m", _view(1))
    assert client.messages.create.call_count == 2 and result["judged"] == 1
    assert sum(d["support"] is None for d in result["details"]) == 2


def test_the_cli_refuses_another_athletes_programs_and_dry_run_makes_no_call(capsys):
    foreign = _view(5)
    foreign.athlete_id = 1
    with patch("shared.db.get_connection"), patch.object(pj, "load_program_view", side_effect=[_view(3), foreign]):
        with pytest.raises(SystemExit, match="not athlete 2"):
            pj.main(["3", "5", "--dry-run"])
    with patch("shared.db.get_connection"), \
         patch.object(pj, "load_program_view", side_effect=[_view(3), _view(5)]), \
         patch("shared.llm.create_llm_client") as make_client:
        assert pj.main(["3", "5", "--dry-run"]) == 0
    make_client.assert_not_called()
    out = capsys.readouterr().out
    assert "pair #3 vs #5: 2 calls" in out and "citations #3: 3 pairs, 1 calls" in out
