"""EVAL-6 hold-out: sampling and scoring (no LLM, no DB)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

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
