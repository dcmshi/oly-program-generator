# oly-agent/tests/test_judge_v2.py
"""
No-key tests for the EVAL-3 golden-set judge (eval/judge_v2.py), its gate
(eval/judge_v2_check.py), `build_golden --judge v2` and
`shared.llm.schema_from_model`.

Run: PYTHONUTF8=1 uv run pytest tests/test_judge_v2.py -q
"""

import json
import sys
from pathlib import Path
from typing import Literal
from unittest.mock import MagicMock, patch

import pytest
from pydantic import BaseModel, ConfigDict, ValidationError

sys.path.insert(0, str(Path(__file__).parent.parent))

from eval.judge_v2 import (
    GRADING_SCHEMA_V2,
    PassageJudgment,
    chosen_grade,
    derived_grade,
    grade_candidates_v2,
    judgment_record,
    parse_reply,
)
from eval.judge_v2_check import report, score, truth_set

from shared.llm import schema_from_model

_FORBIDDEN = {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
              "minLength", "maxLength", "pattern", "maxItems", "uniqueItems", "$ref", "$defs", "title", "default"}


def _walk(node):
    """The structured-output rules (as tests/test_schema_enums.py in oly-ingestion)."""
    if isinstance(node, dict):
        if node.get("type") == "object" or "properties" in node:
            assert node.get("additionalProperties") is False
            assert set(node.get("required", [])) <= set(node["properties"])
        assert not (_FORBIDDEN & set(node)), _FORBIDDEN & set(node)
        for v in node.values():
            _walk(v)
    elif isinstance(node, list):
        for v in node:
            _walk(v)


def _j(cid=1, topic=2, actionable=2, context_fit=1, standalone=1, grade=2, rationale="r") -> PassageJudgment:
    return PassageJudgment(id=cid, rationale=rationale, topic=topic, actionable=actionable,
                           context_fit=context_fit, standalone=standalone, grade=grade)


def _reply(*judgments: PassageJudgment) -> MagicMock:
    m = MagicMock()
    m.content = [MagicMock(type="text", text=json.dumps({"judgments": [j.model_dump() for j in judgments]}))]
    m.usage = None
    m.stop_reason = "end_turn"
    return m


# ── schema ───────────────────────────────────────────────────────────────────

def test_schema_from_model_inlines_refs_and_obeys_the_api_rules():
    class Inner(BaseModel):
        model_config = ConfigDict(extra="forbid")
        score: Literal[0, 1]

    class Outer(BaseModel):
        model_config = ConfigDict(extra="forbid")
        items: list[Inner]
        note: str = "x"

    schema = schema_from_model(Outer)
    _walk(schema)
    assert schema["properties"]["items"]["items"]["properties"]["score"] == {"enum": [0, 1], "type": "integer"}
    _walk(GRADING_SCHEMA_V2)
    item = GRADING_SCHEMA_V2["properties"]["judgments"]["items"]
    # rationale before the scores: structured outputs generate in schema order
    assert list(item["properties"])[:2] == ["id", "rationale"] and set(item["required"]) == set(item["properties"])


# ── grading ──────────────────────────────────────────────────────────────────

def test_parse_reply_validates_and_keeps_only_the_batch_ids():
    text = json.dumps({"judgments": [_j(1).model_dump(), _j(9).model_dump(), _j(1, grade=0).model_dump()]})
    got = parse_reply(text, {1, 2})
    assert list(got) == [1] and got[1].grade == 2                     # first one wins, stray id 9 dropped
    with pytest.raises(ValidationError):
        parse_reply(json.dumps({"judgments": [{**_j(1).model_dump(), "grade": 3}]}), {1})
    with pytest.raises(ValidationError):
        parse_reply(json.dumps({"judgments": [{**_j(1).model_dump(), "extra": 1}]}), {1})


def test_derived_grade_rules():
    assert derived_grade(_j()) == 2                                  # on subject + concrete, generic context
    assert derived_grade(_j(context_fit=2)) == 2
    assert derived_grade(_j(actionable=1)) == 1
    assert derived_grade(_j(topic=1)) == 1
    assert derived_grade(_j(standalone=0)) == 0                      # unusable fragment
    assert derived_grade(_j(context_fit=0)) == 0                     # another sport / contradicts
    assert derived_grade(_j(topic=0)) == 0
    assert chosen_grade(_j(grade=1), "model") == 1 and chosen_grade(_j(grade=1), "derived") == 2
    rec = judgment_record(_j(actionable=1, grade=2))
    assert "id" not in rec and rec["grade"] == 2 and rec["derived_grade"] == 1


def test_grade_candidates_v2_retries_missing_ids_and_skips_a_bad_batch():
    bad = MagicMock()
    bad.content = [MagicMock(type="text", text="not json")]
    bad.usage = None
    bad.stop_reason = "end_turn"
    client = MagicMock()
    # batch 1 (ids 1, 2): id 2 missing → asked again for id 2 alone
    # batch 2 (id 3): two invalid replies → left ungraded
    client.messages.create.side_effect = [_reply(_j(1)), _reply(_j(2, grade=1)), bad, bad]
    pool = [{"id": i, "raw_content": f"passage {i}"} for i in (1, 2, 3)]
    out = grade_candidates_v2(client, "z-ai/glm-5.3-flash", "snatch session", pool, batch_size=2)
    assert {k: v.grade for k, v in out.items()} == {1: 2, 2: 1}
    assert client.messages.create.call_count == 4
    retry_prompt = client.messages.create.call_args_list[1].kwargs["messages"][0]["content"]
    assert "[id 2]" in retry_prompt and "[id 1]" not in retry_prompt
    fmt = client.messages.create.call_args_list[0].kwargs["output_config"]["format"]
    assert fmt["schema"] == GRADING_SCHEMA_V2


# ── the gate ─────────────────────────────────────────────────────────────────

def test_truth_set_takes_opus_on_disputed_pairs_and_unanimous_grades_elsewhere():
    adjudication = {"adjudicated": {"q": {"1": 2}}}
    judges = [{"q": {"1": 0, "2": 1, "3": 2}}, {"q": {"1": 1, "2": 1, "3": 0}}]
    truth = truth_set(adjudication, judges)
    assert truth == {"q": {"1": (2, "disputed"), "2": (1, "unanimous")}}     # 3 disputed but never adjudicated
    checked = truth_set(adjudication, judges, {"adjudicated": {"q": {"2": 0, "1": 1}}})
    assert checked["q"]["2"] == (0, "unanimous_checked") and checked["q"]["1"] == (2, "disputed")   # disputed keeps Opus


def test_score_and_report_compare_graders_on_the_same_pairs():
    s = score([(2, 2), (1, 2), (0, 0), (2, 1)])
    assert s["n"] == 4 and s["exact"] == 0.5 and s["over"] == 1 and s["under"] == 1 and s["binary"] == 1.0
    truth = {"q": {"1": (2, "disputed"), "2": (0, "unanimous"), "3": (1, "disputed")}}
    v1 = {"q": {"1": 1, "2": 0, "3": 1}}
    judged = {"q": {"1": {"grade": 2, "derived_grade": 1}, "2": {"grade": 0, "derived_grade": 0}}}   # 3 not judged
    rep = report(truth, v1, judged)
    assert rep["v1_glm"]["disputed"]["n"] == 1 and rep["v1_glm"]["disputed"]["exact"] == 0.0
    assert rep["v2_model"]["disputed"]["exact"] == 1.0 and rep["v2_derived"]["all"]["n"] == 2


# ── build_golden --judge v2 ─────────────────────────────────────────────────

def test_build_golden_v2_stores_grades_and_judgments_and_refuses_to_mix_judges(tmp_path):
    from eval import build_golden

    q = {"id": "q1", "kind": "legacy", "query": "snatch pulls", "preferred_chunk_types": []}
    loader = MagicMock()
    loader.similarity_search.return_value = [{"id": 1, "raw_content": "a"}, {"id": 2, "raw_content": "b"}]
    out = tmp_path / "golden_v2.json"

    def fake_v2(client, model, query, candidates, cost=None):
        return {c["id"]: _j(c["id"], actionable=1, grade=2) for c in candidates}

    with patch("eval.queries.all_queries", return_value=[q]), \
         patch("loaders.vector_loader.VectorLoader", return_value=loader), \
         patch.object(build_golden, "create_llm_client", return_value=MagicMock()), \
         patch("eval.judge_v2.grade_candidates_v2", side_effect=fake_v2):
        assert build_golden.main(["--judge", "v2", "--out", str(out), "--model", "m"]) == 0
        data = json.loads(out.read_text())
        assert data["meta"]["judge"] == "v2" and data["meta"]["grade_source"] in ("model", "derived")
        row = data["queries"][0]
        assert set(row["grades"]) == {"1", "2"} and row["judgments"]["1"]["derived_grade"] == 1
        # a v1 set can't be extended by the v2 judge
        v1_set = tmp_path / "v1.json"
        v1_set.write_text(json.dumps({"meta": {}, "queries": [{**q, "grades": {"1": 2}}]}))
        assert build_golden.main(["--judge", "v2", "--extend", str(v1_set), "--out", str(tmp_path / "x.json"),
                                  "--model", "m"]) == 2
