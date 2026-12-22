# tests/test_dedupe_principles.py
"""No-key tests for dedupe_principles.py (PRIN-DEDUPE): the cosine prefilter,
the union-find canonical mapping, and the plan.py consumer's filter."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from dedupe_principles import candidate_pairs, canonical_map, pair_state, principle_text


def test_candidate_pairs_same_category_above_cosine():
    import numpy as np

    rows = [{"category": "deload"}, {"category": "deload"}, {"category": "volume"}, {"category": "deload"}]
    v = np.array([[1, 0], [0.99, 0.14], [0.99, 0.14], [0, 1]], dtype=np.float32)
    v /= np.linalg.norm(v, axis=1, keepdims=True)
    pairs = candidate_pairs(rows, v, 0.9)
    assert [(i, j) for i, j, _c in pairs] == [(0, 1)]        # (0,2) crosses categories, (0,3) is orthogonal
    assert pairs[0][2] > 0.98


def _all_pairs_matrix(rows, vectors, min_cosine):
    """candidate_pairs as it was before PERF-26: one n x n matrix, then drop the
    cross-category pairs."""
    import numpy as np

    sims = vectors @ vectors.T
    out = []
    for i in range(len(rows)):
        for j in np.nonzero(sims[i, i + 1:] >= min_cosine)[0] + i + 1:
            if rows[i]["category"] == rows[j]["category"]:
                out.append((i, int(j), float(sims[i, j])))
    return out


def test_candidate_pairs_by_category_match_the_all_pairs_matrix():
    """PERF-26: same pairs in the same order (the judged states, and so the score
    cache keys, are built from them), cosines equal to float32 rounding."""
    import numpy as np

    rng = np.random.default_rng(7)
    rows = [{"category": c} for c in rng.choice(["deload", "volume", "technique", None], size=300, p=[.5, .3, .15, .05])]
    rows.append({"category": "only one"})
    centres = rng.normal(size=(12, 64))
    v = (centres[rng.integers(0, 12, size=301)] + rng.normal(scale=0.45, size=(301, 64))).astype(np.float32)
    v /= np.linalg.norm(v, axis=1, keepdims=True)
    old, new = _all_pairs_matrix(rows, v, 0.80), candidate_pairs(rows, v, 0.80)
    assert len(old) > 100
    assert [p[:2] for p in new] == [p[:2] for p in old]
    assert np.allclose([p[2] for p in new], [p[2] for p in old], atol=1e-6)
    assert all(type(i) is int and type(j) is int for i, j, _c in new)
    assert candidate_pairs([], np.empty((0, 64), dtype=np.float32), 0.8) == []


def test_canonical_map_collapses_chains_to_lowest_id():
    mapping = canonical_map([10, 11, 12, 13, 20], [(11, 12), (12, 13), (20, 10)])
    assert mapping == {12: 11, 13: 11, 20: 10}       # two groups; canonical = lowest id in each
    assert canonical_map([1, 2], []) == {}


def test_pair_state_and_text_are_bounded():
    row = {"principle_name": "Deload every fourth week", "condition": {"phase": "deload"},
           "recommendation": {"volume_modifier": 0.6}, "rationale": "x" * 1000}
    st = pair_state(row, row)
    assert set(st) == {"principle_A", "principle_B"} and len(st["principle_A"]["rationale"]) == 400
    assert principle_text(row).startswith("Deload every fourth week — ") and len(principle_text(row)) < 450


def test_plan_skips_marked_duplicates():
    import inspect
    sys.path.insert(0, str(Path(__file__).parent.parent.parent / "oly-agent"))
    import plan
    assert "duplicate_of IS NULL" in inspect.getsource(plan._load_principles)


# ── Jev score cache ──────────────────────────────────────────────────────────

def _states():
    a = {"principle_name": "Deload every fourth week", "condition": {}, "recommendation": {"volume_modifier": 0.6},
         "rationale": "r1"}
    b = {**a, "principle_name": "Fourth-week deload"}
    c = {**a, "principle_name": "Taper 10 days out"}
    return [pair_state(a, b), pair_state(a, c)]


def test_score_cache_reuses_scores_and_rejudges_only_new_or_edited_pairs(tmp_path):
    from dedupe_principles import ScoreCache, judge_with_cache

    calls = []

    def fake_judge(states, on_result=None):
        calls.append(len(states))
        out = {}
        for i, _s in enumerate(states):
            out[i] = 0.9 - 0.1 * i
            on_result(i, out[i])
        return out

    path = tmp_path / "scores.jsonl"
    cache = ScoreCache(path)
    first = judge_with_cache(_states(), cache, judge=fake_judge)
    cache.close()
    assert first == {0: 0.9, 1: 0.8} and calls == [2]

    # a fresh process: both pairs from the file, no judge call
    cache = ScoreCache(path)
    assert judge_with_cache(_states(), cache, judge=fake_judge) == first and calls == [2]

    # an edited rule (new rationale) changes that pair's key — only it is judged again
    edited = _states()
    edited[1]["principle_B"]["rationale"] = "rewritten by a re-ingest"
    probs = judge_with_cache(edited, cache, judge=fake_judge)
    cache.close()
    assert calls == [2, 1] and probs == {0: 0.9, 1: 0.9}


def test_score_cache_skips_a_torn_line_and_keeps_scores_of_a_failed_run(tmp_path):
    from dedupe_principles import ScoreCache, judge_with_cache, pair_key

    path = tmp_path / "scores.jsonl"
    key = pair_key(_states()[0])
    path.write_text(f'{{"key": "{key}", "p": 0.75}}\n{{"key": "torn', encoding="utf-8")
    cache = ScoreCache(path)
    assert key in cache and cache[key] == 0.75 and len(cache.scores) == 1

    def dies_after_one(states, on_result=None):
        on_result(0, 0.4)
        raise RuntimeError("network")

    try:
        judge_with_cache(list(reversed(_states())), cache, judge=dies_after_one)
    except RuntimeError:
        pass
    cache.close()
    assert len(ScoreCache(path).scores) == 2          # the score that landed before the failure is kept


# ── BUG-17: canonical must be actionable; an unscored pair never wipes links ──

def test_is_actionable_mirrors_the_prompt_filter():
    from dedupe_principles import is_actionable

    assert is_actionable({"intensity_ceiling": 85}) and is_actionable("prefer singles")
    assert not is_actionable(None) and not is_actionable({}) and not is_actionable("")
    assert not is_actionable({"intensity_ceiling": None, "avoid_exercises": [], "note": ""})
    assert not is_actionable({"total_reps_max": 50})                  # hidden key only: never selected
    assert is_actionable({"total_reps_max": 50, "intensity_ceiling": 80})


def test_canonical_is_the_lowest_actionable_member():
    # 10 was emptied by a PRIN-AUDIT strip: it must not hide 11 and 12
    assert canonical_map([10, 11, 12], [(10, 11), (11, 12)], actionable={11, 12}) == {10: 11, 12: 11}
    # no actionable member: lowest id, as before
    assert canonical_map([10, 11], [(10, 11)], actionable=set()) == {11: 10}
    assert canonical_map([10, 11], [(10, 11)]) == {11: 10}


def _rows():
    return [{"id": 10, "principle_name": "a", "category": "deload", "source_id": 1, "condition": {},
             "recommendation": {}, "rationale": ""},
            {"id": 11, "principle_name": "b", "category": "deload", "source_id": 2, "condition": {},
             "recommendation": {"volume_modifier": 0.6}, "rationale": ""},
            {"id": 12, "principle_name": "c", "category": "deload", "source_id": 2, "condition": {},
             "recommendation": {"volume_modifier": 0.6}, "rationale": ""}]


def test_plan_links_points_duplicates_at_an_actionable_canonical():
    from dedupe_principles import plan_links

    pairs = [(0, 1, 0.95), (1, 2, 0.93), (0, 2, 0.91)]
    dup_pairs, mapping, prob = plan_links(_rows(), pairs, {0: 0.9, 1: 0.8, 2: 0.2}, 0.7)
    assert dup_pairs == [(10, 11), (11, 12)]
    assert mapping == {10: 11, 12: 11} and prob[10] == 0.9 and prob[12] == 0.8
    # an unscored pair (absent from probs) is not a duplicate here
    assert plan_links(_rows(), pairs, {0: 0.9}, 0.7)[1] == {10: 11}


def _run_main(monkeypatch, probs, argv=()):
    from unittest.mock import MagicMock

    import dedupe_principles as dp

    conn = MagicMock()
    cur = conn.cursor.return_value
    cols = ("id", "principle_name", "category", "source_id", "condition", "recommendation", "rationale")
    cur.fetchall.return_value = [tuple(r[c] for c in cols) for r in _rows()]
    monkeypatch.setattr(dp, "Settings", lambda: MagicMock(database_url="postgres://x"))
    monkeypatch.setattr(dp.psycopg2, "connect", lambda _url: conn)
    loader = MagicMock()
    loader._embed_batch.return_value = [[1.0, 0.0]] * 3
    monkeypatch.setattr(dp, "VectorLoader", lambda _s: loader)
    monkeypatch.setattr(dp, "judge_with_cache", lambda states, cache: probs)
    monkeypatch.setattr(dp.Path, "write_text", lambda *a, **k: None)
    return dp.main(["--no-score-cache", *argv]), cur, conn


def test_main_leaves_links_alone_when_a_pair_failed_to_score(monkeypatch, capsys):
    """An outage under --no-score-cache used to clear every duplicate_of link,
    because the write resets them all and a failed score counted as distinct."""
    rc, cur, conn = _run_main(monkeypatch, {0: 0.9, 1: 0.95})           # pair 2 never scored
    assert rc == 1
    assert not any("duplicate_of = NULL" in c.args[0] for c in cur.execute.call_args_list)
    cur.executemany.assert_not_called()
    conn.commit.assert_not_called()
    assert "could not be scored" in capsys.readouterr().out


def test_main_writes_links_when_every_pair_scored(monkeypatch):
    rc, cur, conn = _run_main(monkeypatch, {0: 0.9, 1: 0.95, 2: 0.2})
    assert rc == 0
    assert any("duplicate_of = NULL" in c.args[0] for c in cur.execute.call_args_list)
    written = cur.executemany.call_args.args[1]
    assert sorted((dup, canon) for canon, _p, dup in written) == [(10, 11), (12, 11)]
    conn.commit.assert_called_once()
