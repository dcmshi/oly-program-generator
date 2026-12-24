"""EVAL-6 hold-out: sampling and scoring; judge_adjudicate's output path (no LLM, no DB)."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from eval import judge_adjudicate, judge_holdout, judge_v2_check
from eval.judge_holdout import family, report, sample_pairs


def _golden():
    def q(qid, grades):
        return {"id": qid, "query": qid, "grades": grades}
    return {"queries": [
        q("session:a:d1:snatch", {"1": 2, "2": 1, "3": 0, "4": 2, "5": 1}),
        q("session:a:d2:clean", {"6": 2, "7": 0}),
        q("fault:early_arm_bend", {"8": 1, "9": 0, "10": 2}),
        q("level:a:d1:snatch:beginner", {"11": 1, "12": 1}),
    ]}


def test_sample_pairs_spreads_queries_over_families_and_grades_and_skips_tuned_pairs():
    exclude = {"fault:early_arm_bend": {"10"}}
    available = set(range(1, 13)) - {12}                  # chunk 12 left the corpus
    picked = sample_pairs(_golden(), exclude, available, n_queries=3, per_query=3, seed=1)
    assert {family(q) for q in picked} == {"session", "fault", "level"}     # one per family first
    assert "10" not in picked["fault:early_arm_bend"]
    assert picked["level:a:d1:snatch:beginner"] == ["11"]
    stored = {c: g for q in _golden()["queries"] for c, g in q["grades"].items()}
    session = next(cs for q, cs in picked.items() if family(q) == "session")
    assert len({stored[c] for c in session}) == len(session)          # one per grade before any repeats
    assert picked == sample_pairs(_golden(), exclude, available, n_queries=3, per_query=3, seed=1)   # seeded


def test_report_scores_every_grader_on_the_same_pairs_per_family():
    truth = {"session:x": {"1": 2, "2": 0}, "fault:y": {"3": 1}}
    graders = {
        "a": {"session:x": {"1": 2, "2": 0}, "fault:y": {"3": 1}},
        "b": {"session:x": {"1": 1, "2": 0}},                          # never graded pair 3
    }
    rep = report(truth, graders)
    assert rep["a"]["all"]["n"] == rep["b"]["all"]["n"] == 2          # pair 3 dropped for both
    assert rep["a"]["all"]["exact"] == 1.0 and rep["b"]["all"]["exact"] == 0.5
    assert rep["b"]["session"]["under"] == 1 and "fault" not in rep["a"]


# ── judge_adjudicate: where its result goes ──────────────────────────────────

@pytest.fixture
def adjudicate(tmp_path, monkeypatch):
    """main() over two disagreeing judges, with the grader, DB and client replaced."""
    archive = tmp_path / "archive"
    archive.mkdir()
    query = {"id": "session:a", "query": "q"}
    (tmp_path / "golden.json").write_text(json.dumps({"meta": {"model": "j0"}, "queries": [{**query, "grades": {"1": 1}}]}))
    (archive / "golden_j-1.json").write_text(json.dumps({"model": "j-1", "queries": [{**query, "grades": {"1": 2}}]}))
    (archive / "judge_adjudication.json").write_text('{"adjudicator": "anthropic/claude-opus-5"}')
    grader = MagicMock(return_value={1: 2})
    for name, value in (("HERE", tmp_path), ("GOLDEN", tmp_path / "golden.json"), ("ARCHIVE", archive),
                        ("grade_candidates", grader), ("get_connection", MagicMock()),
                        ("fetch_all", lambda *a: [{"id": 1, "raw_content": "t"}]), ("create_llm_client", MagicMock())):
        monkeypatch.setattr(judge_adjudicate, name, value)
    monkeypatch.delenv("ADJUDICATOR_MODEL", raising=False)
    monkeypatch.setattr("shared.spend.track_cli", MagicMock())
    return SimpleNamespace(run=lambda *argv: judge_adjudicate.main([str(a) for a in argv]),
                           root=tmp_path, archive=archive, grader=grader)


def _files(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_default_out_is_keyed_by_the_model_and_leaves_the_archive_alone(adjudicate):
    before = _files(adjudicate.root)
    assert adjudicate.run() == 0
    after = _files(adjudicate.root)
    assert set(after) - set(before) == {"judge_adjudication_claude-opus-5-5.json"}      # the partial is gone too
    assert before.items() <= after.items()
    assert adjudicate.run() == 0                                                         # its own result: replaced
    default_out = judge_adjudicate.default_out
    assert default_out("anthropic/claude-opus-5.5") == default_out("claude-opus-5-5")
    assert default_out("z-ai/glm-5.3:free").name == "judge_adjudication_z-ai_glm-5.3_free.json"


def test_the_partial_sits_beside_the_keyed_result(adjudicate):
    adjudicate.grader.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        adjudicate.run()
    assert (adjudicate.root / "judge_adjudication_claude-opus-5-5.json.partial.jsonl").exists()


@pytest.mark.parametrize("target, content", [
    ("archive/judge_adjudication.json", None),                       # the truth set
    ("archive/new.json", None),
    ("archive/../archive/sub/new.json", None),
    ("mine.json", '{"adjudicator": "anthropic/claude-opus-5"}'),     # another model's result
    ("mine.json", '{"queries": []}'), ("mine.json", "[1]"), ("mine.json", "not json"),
])
def test_out_is_refused_unless_forced(adjudicate, capsys, target, content):
    out = adjudicate.root / target
    if content is not None:
        out.write_text(content)
    before = _files(adjudicate.root)
    with pytest.raises(SystemExit) as stop:
        adjudicate.run("--out", out)
    assert stop.value.code == 2 and "--force" in capsys.readouterr().err
    assert _files(adjudicate.root) == before and not adjudicate.grader.called

    assert adjudicate.run("--out", out, "--force") == 0
    assert json.loads(out.read_text(encoding="utf-8"))["adjudicator"] == "claude-opus-5-5"


def test_out_of_the_same_model_under_the_other_providers_id_is_accepted(adjudicate):
    out = adjudicate.root / "mine.json"
    out.write_text('{"adjudicator": "anthropic/claude-opus-5.5"}')
    assert adjudicate.run("--out", out) == 0


def test_the_other_harnesses_still_read_the_archived_truth_set():
    for module in (judge_v2_check, judge_holdout):
        assert module.ADJUDICATION == judge_adjudicate.ARCHIVE / "judge_adjudication.json"
    assert json.loads(judge_v2_check.ADJUDICATION.read_text(encoding="utf-8"))["adjudicator"] == "anthropic/claude-opus-5"
