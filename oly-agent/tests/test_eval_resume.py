# tests/test_eval_resume.py
"""
TEST-28: `--resume` in the paid golden-set harnesses, run through their own
`main()` with the grader, the client and the DB replaced.

One contract, five scripts: an aborted run keeps every finished query; a resume
pays only for the rest and ends with the same file an uninterrupted run writes;
a resume with other settings refuses before any call; a run without --resume
starts over. A bug here is paid for twice.
"""

import json
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from eval import build_golden, judge_adjudicate, judge_agreement, judge_holdout, judge_v2_check
from eval.judge_v2 import PassageJudgment

from shared.checkpoint import CheckpointMismatch
from shared.llm import LLMRunStop

QUERIES = {"session:a": ["1", "2"], "fault:b": ["3", "4"], "level:c": ["5", "6"]}


def _golden(grade=1) -> dict:
    return {"meta": {"model": "judge-0", "judge": "v2", "excerpt": "focused"},
            "queries": [{"id": q, "kind": q.split(":")[0], "query": f"text of {q}", "preferred_chunk_types": [],
                         "grades": dict.fromkeys(ids, grade)} for q, ids in QUERIES.items()]}


def _write(path: Path, data) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@dataclass
class Grader:
    """Stands in for grade_candidates / grade_candidates_v2; counts the queries
    paid for and stops the run at the `stop_at`-th."""
    stop_at: int | None = None
    unanswered: frozenset[str] = frozenset()       # queries whose every batch failed: {} comes back
    ungraded: frozenset[int] = frozenset()         # passages whose batch failed: left out of the reply
    usd: float = 0.0                               # what each v2 call costs
    paid: list[str] = field(default_factory=list)
    graded: list[int] = field(default_factory=list)

    def _pay(self, query, candidates):
        if self.stop_at is not None and len(self.paid) >= self.stop_at:
            raise LLMRunStop("402 no credit")
        self.paid.append(query)
        self.graded += [c["id"] for c in candidates]
        return [c for c in candidates if c["id"] not in self.ungraded]

    def v1(self, client, model, query, candidates, **kw):
        candidates = self._pay(query, candidates)
        return {} if query in self.unanswered else {c["id"]: c["id"] % 3 for c in candidates}

    def v2(self, client, model, query, candidates, cost=None, **kw):
        candidates = self._pay(query, candidates)
        if cost is not None:
            cost.usd += self.usd
        if query in self.unanswered:
            return {}
        return {c["id"]: PassageJudgment(id=c["id"], rationale="r", topic=2, actionable=2, context_fit=1,
                                         standalone=1, grade=c["id"] % 3) for c in candidates}


@dataclass
class Harness:
    module: object
    out: Path
    argv: list[str]
    model_flag: str
    grader_names: dict[str, str]            # attribute of the module → Grader method
    constants: dict[str, object]
    calls_per_query: int = 1

    @property
    def partial(self) -> Path:
        return self.out.with_name(self.out.name + ".partial.jsonl")

    def run(self, grader: Grader, *extra: str, model: str = "m/one") -> int:
        def rows(conn, sql, params=None):
            return [{"id": i, "raw_content": f"passage {i}"} for i in range(1, 7)]
        loader = MagicMock()
        loader.similarity_search.side_effect = lambda query, **kw: [
            {"id": int(i), "raw_content": f"passage {i}"}
            for q, ids in QUERIES.items() if query == f"text of {q}" for i in ids]
        with ExitStack() as stack:
            for name, value in self.constants.items():
                stack.enter_context(patch.object(self.module, name, value))
            for name, method in self.grader_names.items():
                target = self.module if hasattr(self.module, name) else None
                stub = getattr(grader, method)
                if target is not None:
                    stack.enter_context(patch.object(target, name, stub))
                else:                          # imported inside main()
                    stack.enter_context(patch(f"eval.{'judge_v2' if method == 'v2' else 'build_golden'}.{name}", stub))
            for name, value in (("fetch_all", rows), ("get_connection", MagicMock()),
                                ("create_llm_client", MagicMock())):
                home = "shared.llm" if name == "create_llm_client" else "shared.db"
                stack.enter_context(patch(f"{home}.{name}", value))
                if hasattr(self.module, name):
                    stack.enter_context(patch.object(self.module, name, value))
            stack.enter_context(patch("shared.spend.track_cli"))     # its at-exit print
            stack.enter_context(patch("loaders.vector_loader.VectorLoader", return_value=loader))
            stack.enter_context(patch("eval.queries.all_queries", return_value=[
                {k: v for k, v in q.items() if k != "grades"} for q in _golden()["queries"]]))
            return self.module.main([*self.argv, self.model_flag, model, *extra])


def _agreement(tmp) -> Harness:
    golden = _write(tmp / "golden.json", _golden())
    # the partial is named after the model; pin the name to follow a run's --model
    return Harness(judge_agreement, tmp / "judge_agreement_m_one.json", [], "--model",
                   {"grade_candidates": "v1"}, {"GOLDEN": golden})


def _adjudicate(tmp) -> Harness:
    golden = _write(tmp / "golden.json", _golden(1))
    # a second judge disagrees on every pair, so all six go to the adjudicator
    _write(tmp / "archive" / "golden_judge-1.json", {"model": "judge-1", "queries": _golden(2)["queries"]})
    out = tmp / "judge_adjudication.json"
    return Harness(judge_adjudicate, out, ["--out", str(out)], "--adjudicator", {"grade_candidates": "v1"},
                   {"GOLDEN": golden, "ARCHIVE": tmp / "archive"})


def _v2_check(tmp) -> Harness:
    golden = _write(tmp / "golden.json", _golden())
    archive = tmp / "archive"
    for name in judge_v2_check.CANDIDATE_JUDGES:
        _write(archive / name, {"model": name, "queries": _golden()["queries"]})
    adjudication = _write(archive / "adj.json", {"adjudicated": {q: dict.fromkeys(ids, 2) for q, ids in QUERIES.items()}})
    out = tmp / "check.json"
    return Harness(judge_v2_check, out, ["--out", str(out)], "--model", {"grade_candidates_v2": "v2"},
                   {"GOLDEN": golden, "ARCHIVE": archive, "ADJUDICATION": adjudication,
                    "ADJUDICATION_EXTRA": archive / "none.json"})


def _holdout_build(tmp) -> Harness:
    golden = _write(tmp / "golden.json", _golden())
    out = tmp / "holdout.json"
    return Harness(judge_holdout, out, ["build", "--out", str(out), "--queries", "3", "--per-query", "2"],
                   "--adjudicator", {"grade_candidates_v2": "v2"},
                   {"GOLDEN": golden, "_excluded": lambda: {}})


def _holdout_check(tmp) -> Harness:
    pair = {"rationale": "r", "topic": 2, "actionable": 2, "context_fit": 1, "standalone": 1, "grade": 2, "golden_v1": 1}
    holdout = _write(tmp / "holdout.json", {
        "meta": {"adjudicator": "a"}, "queries": {q: f"text of {q}" for q in QUERIES},
        "pairs": {q: {c: pair for c in ids} for q, ids in QUERIES.items()}})
    out = tmp / "holdout_check.json"
    return Harness(judge_holdout, out, ["check", "--holdout", str(holdout), "--out", str(out)], "--model",
                   {"grade_candidates": "v1", "grade_candidates_v2": "v2"}, {}, calls_per_query=2)


def _build_v1(tmp) -> Harness:
    out = tmp / "golden_new.json"
    return Harness(build_golden, out, ["--judge", "v1", "--out", str(out)], "--model",
                   {"grade_candidates": "v1"}, {})


def _build_v2(tmp) -> Harness:
    out = tmp / "golden_new.json"
    return Harness(build_golden, out, ["--judge", "v2", "--out", str(out)], "--model",
                   {"grade_candidates_v2": "v2"}, {})


HARNESSES = [_agreement, _adjudicate, _v2_check, _holdout_build, _holdout_check, _build_v1, _build_v2]


@pytest.fixture(params=HARNESSES, ids=lambda f: f.__name__.strip("_"))
def harness(request, tmp_path) -> Harness:
    return request.param(tmp_path)


def _abort_after_one(h: Harness) -> Grader:
    first = Grader(stop_at=h.calls_per_query)
    with pytest.raises(LLMRunStop):
        h.run(first)
    assert h.partial.exists() and not h.out.exists()
    return first


def _results(h: Harness, grader: Grader):
    """What the run left behind, minus what differs between any two runs."""
    if not h.out.exists():                     # judge_agreement prints its report instead
        return None
    data = json.loads(h.out.read_text(encoding="utf-8"))
    for noisy in ("cost_usd", "built_at"):
        data.pop(noisy, None)
        (data.get("meta") or {}).pop(noisy, None)
    return data


def test_a_resume_pays_only_for_what_is_missing(harness, capsys):
    first = _abort_after_one(harness)
    second = Grader()
    assert harness.run(second, "--resume") == 0
    assert not set(first.paid) & set(second.paid)
    assert len(first.paid) + len(second.paid) == len(QUERIES) * harness.calls_per_query
    assert not harness.partial.exists()                            # finished: nothing left to resume
    resumed, report = _results(harness, second), capsys.readouterr().out

    harness.out.unlink(missing_ok=True)
    assert harness.run(Grader()) == 0                              # the same run, never interrupted
    assert _results(harness, second) == resumed
    if resumed is None:
        assert capsys.readouterr().out.split("\n\n")[-1] == report.split("\n\n")[-1] and "exact agreement" in report


def test_a_resume_with_another_model_refuses_before_paying(harness):
    _abort_after_one(harness)
    kept = harness.partial.read_bytes()
    if harness.module is judge_agreement:
        # its partial is per model, so the clash needs the other model's file name
        harness.partial.rename(harness.partial.with_name("judge_agreement_m_two.json.partial.jsonl"))
        harness.out = harness.out.with_name("judge_agreement_m_two.json")
    grader = Grader()
    with pytest.raises(CheckpointMismatch):
        harness.run(grader, "--resume", model="m/two")
    assert not grader.paid and harness.partial.read_bytes() == kept     # the paid grades are still there


def test_without_resume_the_run_starts_over(harness):
    _abort_after_one(harness)
    grader = Grader()
    assert harness.run(grader) == 0
    assert len(grader.paid) == len(QUERIES) * harness.calls_per_query


def test_a_query_that_got_no_grades_is_asked_again(harness):
    """The graders swallow a failed call and answer {}; saved as done, that query
    stays ungraded for good (RESUME-1: only successes are checkpointed)."""
    failing = Grader(stop_at=harness.calls_per_query, unanswered=frozenset(f"text of {q}" for q in QUERIES))
    with pytest.raises(LLMRunStop):
        harness.run(failing)
    grader = Grader()
    assert harness.run(grader, "--resume") == 0
    assert set(failing.paid) <= set(grader.paid)


def test_a_finished_run_with_an_ungraded_query_can_still_be_resumed(harness):
    """No abort: the run reaches its end, says so with exit 1 and keeps the partial,
    and a resume pays for that query alone."""
    missing = "text of fault:b"
    assert harness.run(Grader(unanswered=frozenset({missing}))) == 1
    assert harness.partial.exists()
    grader = Grader()
    assert harness.run(grader, "--resume") == 0
    assert set(grader.paid) == {missing} and not harness.partial.exists()


def test_a_partly_graded_query_is_not_done_and_only_the_rest_is_paid_for(harness):
    """BUG-81: one batch of fault:b failed. The run says so and keeps the partial;
    a resume sends passage 4 alone and ends with the file a clean run writes."""
    assert harness.run(Grader(ungraded=frozenset({4}))) == 1
    assert harness.partial.exists()
    still_failing = Grader(ungraded=frozenset({4}))                  # and a resume that fails again loses nothing
    assert harness.run(still_failing, "--resume") == 1
    grader = Grader()
    assert harness.run(grader, "--resume") == 0
    assert set(still_failing.graded) == set(grader.graded) == {4}
    assert not harness.partial.exists()
    resumed = _results(harness, grader)
    harness.out.unlink(missing_ok=True)
    assert harness.run(Grader()) == 0
    assert _results(harness, grader) == resumed


@pytest.mark.parametrize("make", [_v2_check, _holdout_build], ids=["v2_check", "holdout_build"])
def test_stopping_on_max_usd_keeps_the_partial(make, tmp_path):
    """BUG-81: the stop used to end in finish(), which deleted what had been paid for."""
    h = make(tmp_path)
    first = Grader(usd=1.0)
    assert h.run(first, "--max-usd", "0.5") == 1                    # the first query spends past the limit
    assert len(first.paid) == 1 and h.partial.exists()
    second = Grader(usd=1.0)
    assert h.run(second, "--resume", "--max-usd", "0.5") == 1       # each leg has its own limit
    assert len(second.paid) == 1
    data = json.loads(h.out.read_text(encoding="utf-8"))
    done = data["judged"] if make is _v2_check else data["pairs"]
    assert sum(bool(v) for v in done.values()) == 2                 # both legs' queries are in the report
    third = Grader()
    assert h.run(third, "--resume") == 0
    assert sorted(first.paid + second.paid + third.paid) == sorted(f"text of {q}" for q in QUERIES)
    assert not h.partial.exists()


def test_golden_build_refuses_a_partial_from_another_embedding_model(tmp_path, monkeypatch):
    """Its pools come from the vector search, so the grades belong to one embedding space."""
    h = _build_v2(tmp_path)
    monkeypatch.setenv("EMBEDDING_MODEL", "text-embedding-3-large")
    _abort_after_one(h)
    monkeypatch.setenv("EMBEDDING_MODEL", "text-embedding-3-small")
    grader = Grader()
    with pytest.raises(CheckpointMismatch):
        h.run(grader, "--resume")
    assert not grader.paid


def test_a_changed_disputed_set_is_adjudicated_again(tmp_path):
    """The key holds the chunk ids: a judge added since changes which pairs are disputed."""
    h = _adjudicate(tmp_path)
    _abort_after_one(h)
    other = _golden(2)["queries"]
    other[0]["grades"] = {"1": 2, "2": 1}                          # pair 2 of the first query is agreed now
    _write(tmp_path / "archive" / "golden_judge-1.json", {"model": "judge-1", "queries": other})
    grader = Grader()
    assert h.run(grader, "--resume") == 0
    assert len(grader.paid) == len(QUERIES)
