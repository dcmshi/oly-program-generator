#!/usr/bin/env python3
"""
Mark duplicate programming principles (JEV-1b / PRIN-DEDUPE).

Four books each restate Prilepin, warm-up ramps and deload rules, and the
joined-section extractor keeps them all — 2,234 principles on the dev copy
where `MAX_PRINCIPLES_IN_PROMPT` should be choosing among distinct rules.

Two stages: (1) embed every principle (name + rationale) with the corpus
embedder and pair same-category near neighbours by cosine similarity —
the prefilter a name-similarity scan missed (44 pairs vs the real number);
(2) ask Jev (TypeSafe AI) one calibrated yes/no per pair — "do these state
the same rule?" — and, for pairs at or above the threshold, point the later
row at the earlier via `programming_principles.duplicate_of` (migration
0016; union-find keeps chains on one canonical root). Nothing is deleted;
`plan._load_principles` skips rows with `duplicate_of` set.

Usage (from oly-ingestion/):
    PYTHONUTF8=1 uv run python dedupe_principles.py --dry-run
    PYTHONUTF8=1 uv run python dedupe_principles.py [--min-cosine 0.80] [--threshold 0.7]
    PYTHONUTF8=1 uv run python dedupe_principles.py --release      # clear every duplicate_of

Cost: one embedding batch (~250k tokens, cents) + one Jev call per candidate
pair (~$0.04 per 1,000 pairs). Needs OPENAI_API_KEY + TYPESAFE_API_KEY.
Jev scores are cached by pair content in sources/.principle_dedupe_scores.jsonl,
so a re-run after a re-ingest pays only for new or edited pairs
(`--no-score-cache` to re-judge everything).
"""

import argparse
import asyncio
import hashlib
import json
import logging
import sys
from pathlib import Path

import psycopg2

sys.path.insert(0, str(Path(__file__).parent))
from config import Settings
from loaders.vector_loader import VectorLoader, cap_embedding_inputs

from shared.constants import (
    PRINCIPLE_DUPLICATE_MIN_COSINE,
    PRINCIPLE_DUPLICATE_THRESHOLD,
    PROMPT_HIDDEN_RECOMMENDATION_KEYS,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

SAME_RULE = ("Do principle_A and principle_B state the same programming rule — the same trigger (condition) and "
             "the same prescription (recommendation) — such that keeping both would be a duplicate?")


def principle_text(row: dict) -> str:
    return f"{row['principle_name']} — {(row['rationale'] or '')[:400]}"


def candidate_pairs(rows: list[dict], vectors, min_cosine: float) -> list[tuple[int, int, float]]:
    """(i, j, cosine) over same-category pairs with cosine >= min_cosine; i < j by
    list index, sorted by (i, j). `vectors` is an (n, d) array of unit-normalised
    embeddings. The similarity matrix is built per category (PERF-26), so its
    size follows the largest category, not the whole table."""
    import numpy as np

    by_category: dict[str | None, list[int]] = {}
    for i, row in enumerate(rows):
        by_category.setdefault(row["category"], []).append(i)
    out: list[tuple[int, int, float]] = []
    for members in by_category.values():
        group = vectors[members]
        sims = group @ group.T
        # members ascend, so a < b in the group means i < j in the list
        for a, b in zip(*np.nonzero(np.triu(sims >= min_cosine, k=1)), strict=True):
            out.append((members[a], members[b], float(sims[a, b])))
    out.sort(key=lambda pair: pair[:2])
    return out


DEFAULT_SCORE_CACHE = Path(__file__).parent / "sources" / ".principle_dedupe_scores.jsonl"


def pair_key(state: dict) -> str:
    """Content key of one judged pair: the question plus both principles as
    judged, so an edited principle (re-ingest, PRIN-AUDIT strip) or a changed
    question is judged again and nothing else is."""
    blob = json.dumps({"q": SAME_RULE, "state": state}, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class ScoreCache:
    """Jev scores by `pair_key`, appended to a JSONL file as each one lands —
    a killed run keeps every score it paid for (RESUME-1). Lives in the
    gitignored sources/ because the key hashes book-derived text."""

    def __init__(self, path: Path):
        self.path = path
        self.scores: dict[str, float] = {}
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    rec = json.loads(line)
                    self.scores[rec["key"]] = float(rec["p"])
                except (ValueError, KeyError, TypeError):
                    continue                     # a torn last line from a killed run
        self._fh = None

    def __contains__(self, key: str) -> bool:
        return key in self.scores

    def __getitem__(self, key: str) -> float:
        return self.scores[key]

    def put(self, key: str, p: float) -> None:
        self.scores[key] = p
        if self._fh is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            torn = self.path.exists() and self.path.stat().st_size and not self.path.read_bytes().endswith(b"\n")
            self._fh = self.path.open("a", encoding="utf-8")
            if torn:                             # a killed run's half line: don't glue the next record onto it
                self._fh.write("\n")
        self._fh.write(json.dumps({"key": key, "p": p}) + "\n")
        self._fh.flush()

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None


def judge_with_cache(states: list[dict], cache: ScoreCache | None, judge=None) -> dict[int, float]:
    """{pair index: P(same rule)} — cached scores reused, the rest judged and
    cached as they land. `judge(states, on_result=…)` defaults to `judge_pairs`."""
    judge = judge or judge_pairs
    keys = [pair_key(s) for s in states]
    probs = {k: cache[key] for k, key in enumerate(keys) if cache is not None and key in cache}
    todo = [k for k in range(len(states)) if k not in probs]
    logger.info(f"Jev: {len(probs)} pair score(s) from cache, {len(todo)} to judge")
    if todo:
        def on_result(i: int, p: float) -> None:
            if cache is not None:
                cache.put(keys[todo[i]], p)
        fresh = judge([states[k] for k in todo], on_result=on_result)
        probs.update({todo[i]: p for i, p in fresh.items()})
    return probs


async def judge_pairs_async(pairs: list[dict], concurrency: int = 8, on_result=None) -> dict[int, float]:
    """{pair index: P(same rule)}; failed calls are left out. `on_result(k, p)`
    is called as each score lands (the score cache)."""
    from typesafe_sdk import AsyncTypeSafeClient, Noul

    q = Noul(instructions=SAME_RULE)
    out: dict[int, float] = {}
    sem = asyncio.Semaphore(concurrency)
    async with AsyncTypeSafeClient() as client:
        async def one(k: int, state: dict) -> None:
            async with sem:
                try:
                    r = await client.system_one(state=state, questions={"same": q})
                except Exception as e:
                    logger.warning(f"Jev failed for pair {k}: {type(e).__name__}: {e}")
                    return
            out[k] = float(r.nouls["same"].noul)
            if on_result is not None:
                on_result(k, out[k])
        await asyncio.gather(*(one(k, s) for k, s in enumerate(pairs)))
    return out


def judge_pairs(pairs: list[dict], **kwargs) -> dict[int, float]:
    return asyncio.run(judge_pairs_async(pairs, **kwargs))


_EMPTY_JSON_VALUES = (None, [], {}, "")


def is_actionable(recommendation) -> bool:
    """Whether a principle can reach a prompt: the mirror of
    `plan._load_principles`' SQL (not NULL, `{}`, or an object whose every value
    is null / empty) and of `principle_matcher.only_hidden_recommendation` (a
    rule whose only values are under PROMPT_HIDDEN_RECOMMENDATION_KEYS is never
    selected)."""
    if isinstance(recommendation, dict):
        shown = [k for k, v in recommendation.items() if v not in _EMPTY_JSON_VALUES]
        return any(k not in PROMPT_HIDDEN_RECOMMENDATION_KEYS for k in shown)
    return recommendation not in (None, "")


def canonical_map(ids: list[int], duplicate_pairs: list[tuple[int, int]],
                  actionable: set[int] | None = None) -> dict[int, int]:
    """Union-find over duplicate pairs → {id: canonical id} for non-canonical ids.

    The canonical member of a group is its lowest *actionable* id (`actionable`;
    None = every id), else its lowest id. `_load_principles` shows only
    actionable rows with `duplicate_of IS NULL`, so a canonical emptied by a
    PRIN-AUDIT strip used to hide every actionable duplicate (BUG-17)."""
    parent = {i: i for i in ids}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b in duplicate_pairs:
        ra, rb = find(a), find(b)
        if ra != rb:
            lo, hi = sorted((ra, rb))
            parent[hi] = lo
    groups: dict[int, list[int]] = {}
    for i in ids:
        groups.setdefault(find(i), []).append(i)
    mapping: dict[int, int] = {}
    for members in groups.values():
        if len(members) < 2:
            continue
        usable = [m for m in members if actionable is None or m in actionable]
        canon = min(usable or members)
        mapping.update({m: canon for m in members if m != canon})
    return mapping


def plan_links(rows: list[dict], pairs: list[tuple[int, int, float]], probs: dict[int, float],
               threshold: float) -> tuple[list[tuple[int, int]], dict[int, int], dict[int, float]]:
    """(duplicate id pairs, {duplicate id: canonical id}, {principle id: best
    P(same rule) over its duplicate pairs}) from the judged candidate pairs.
    An unscored pair (absent from `probs`) counts as distinct here; the caller
    refuses to write when there is one."""
    dup_pairs: list[tuple[int, int]] = []
    prob_by_id: dict[int, float] = {}
    for k, (i, j, _c) in enumerate(pairs):
        p = probs.get(k)
        if p is None or p < threshold:
            continue
        a, b = rows[i]["id"], rows[j]["id"]
        dup_pairs.append((a, b))
        for pid in (a, b):
            prob_by_id[pid] = max(prob_by_id.get(pid, 0.0), p)
    actionable = {r["id"] for r in rows if is_actionable(r["recommendation"])}
    mapping = canonical_map([r["id"] for r in rows], dup_pairs, actionable)
    return dup_pairs, mapping, prob_by_id


def pair_state(a: dict, b: dict) -> dict:
    def view(r):
        return {"name": r["principle_name"], "condition": r["condition"], "recommendation": r["recommendation"],
                "rationale": (r["rationale"] or "")[:400]}
    return {"principle_A": view(a), "principle_B": view(b)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Mark duplicate principles with an embedding prefilter + Jev (PRIN-DEDUPE)")
    ap.add_argument("--min-cosine", type=float, default=PRINCIPLE_DUPLICATE_MIN_COSINE)
    ap.add_argument("--threshold", type=float, default=PRINCIPLE_DUPLICATE_THRESHOLD)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--release", action="store_true", help="clear duplicate_of on every principle")
    ap.add_argument("--no-score-cache", action="store_true", help="re-judge every pair (ignore the Jev score cache)")
    ap.add_argument("--score-cache", type=Path, default=DEFAULT_SCORE_CACHE, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    from shared import spend
    spend.track_cli()                    # COST-2: prints what the run paid at exit

    settings = Settings()
    conn = psycopg2.connect(settings.database_url)
    cur = conn.cursor()
    if args.release:
        cur.execute("UPDATE programming_principles SET duplicate_of = NULL, duplicate_probability = NULL")
        conn.commit()
        print(f"released {cur.rowcount} principle(s)")
        return 0

    cur.execute("SELECT id, principle_name, category::text, source_id, condition, recommendation, rationale "
                "FROM programming_principles ORDER BY id")
    cols = ("id", "principle_name", "category", "source_id", "condition", "recommendation", "rationale")
    rows = [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]
    logger.info(f"{len(rows)} principles")

    import numpy as np

    loader = VectorLoader(settings)
    vectors = np.array(loader._embed_batch(cap_embedding_inputs([principle_text(r) for r in rows])), dtype=np.float32)
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
    loader.close()
    pairs = candidate_pairs(rows, vectors, args.min_cosine)
    logger.info(f"{len(pairs)} same-category pairs at cosine >= {args.min_cosine}")

    states = [pair_state(rows[i], rows[j]) for i, j, _c in pairs]
    cache = None if args.no_score_cache else ScoreCache(args.score_cache)
    try:
        probs = judge_with_cache(states, cache)
    finally:
        if cache is not None:
            cache.close()
    dup_pairs, mapping, prob_by_id = plan_links(rows, pairs, probs, args.threshold)
    unscored = len(pairs) - sum(1 for k in range(len(pairs)) if k in probs)
    cross = sum(1 for a, b in dup_pairs if next(r for r in rows if r["id"] == a)["source_id"] != next(r for r in rows if r["id"] == b)["source_id"])
    print(f"{'DRY RUN — ' if args.dry_run else ''}{len(dup_pairs)} duplicate pairs at P >= {args.threshold} "
          f"({cross} cross-source) → {len(mapping)} principles marked as duplicates of {len(set(mapping.values()))} canonical rows; "
          f"{len(rows) - len(mapping)} distinct principles remain")
    by_id = {r["id"]: r for r in rows}
    for dup, canon in sorted(mapping.items(), key=lambda kv: -prob_by_id.get(kv[0], 0))[:8]:
        print(f"  {prob_by_id.get(dup, 0):.2f}  #{dup} {by_id[dup]['principle_name'][:60]!r}  →  #{canon} {by_id[canon]['principle_name'][:60]!r}")
    if unscored:
        # A failed Jev call counted as "not a duplicate", and the write below
        # clears every link first — so an outage under --no-score-cache wiped
        # the links (BUG-17). Leave them as they are; the scores that did land
        # are cached, so a re-run pays only for the missing pairs.
        print(f"{unscored} of {len(pairs)} pair(s) could not be scored — the counts above treat them as distinct. "
              f"{'Nothing would be written.' if args.dry_run else 'Existing duplicate_of links left unchanged.'} "
              "Re-run when the judge is reachable.")
        return 0 if args.dry_run else 1
    if args.dry_run:
        return 0
    cur.execute("UPDATE programming_principles SET duplicate_of = NULL, duplicate_probability = NULL")
    cur.executemany("UPDATE programming_principles SET duplicate_of = %s, duplicate_probability = %s WHERE id = %s",
                    [(canon, prob_by_id.get(dup), dup) for dup, canon in mapping.items()])
    conn.commit()
    (Path(__file__).parent / "sources" / "principle_duplicates_last_run.json").write_text(
        json.dumps({"pairs": dup_pairs, "mapping": mapping}, indent=1), encoding="utf-8")
    print(f"written: {len(mapping)} duplicate_of links")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
