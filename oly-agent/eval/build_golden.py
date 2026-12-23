#!/usr/bin/env python3
"""
Build golden.json: a graded relevance set for the eval queries (RAG-M6).

For every query in eval/queries.py the candidate pool is the UNION of the dense
top-N and the hybrid top-N (so the labels don't favour either retriever), and an
LLM grades each candidate 0 / 1 / 2 for the query. Grades are frozen to
golden.json; run_eval.py then scores any retriever change against them.

    cd oly-agent
    PYTHONUTF8=1 uv run python -m eval.build_golden --dry-run        # queries + pool sizes, no LLM
    PYTHONUTF8=1 uv run python -m eval.build_golden --limit 5        # smoke test
    PYTHONUTF8=1 uv run python -m eval.build_golden [--model z-ai/glm-5.3-flash]   # default: settings.judge_model
    PYTHONUTF8=1 uv run python -m eval.build_golden --extend eval/golden.json --out eval/golden_union.json   # grade only new candidates
    PYTHONUTF8=1 uv run python -m eval.build_golden --judge v2 --out eval/golden_v2.json   # EVAL-3 rubric judge (eval/judge_v2.py)

Cost: ~70 queries × ~30 candidates × ~400 tokens ≈ 1M input tokens — about a
dollar on a Haiku-class model. Skim the output (grades are stored next to a
snippet) before accepting it as the baseline. Rebuild after any corpus change.
"""

import argparse
import json
import logging
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent

from shared.constants import GOLDEN_GRADER_MAX_TOKENS, SNIPPET_MAX_CHARS, VECTOR_SEARCH_MIN_SIMILARITY
from shared.excerpt import focused_excerpt
from shared.llm import (
    create_llm_client,
    create_message_with_retries,
    json_schema_kwargs,
    light_model_for,
    message_text,
    parse_llm_json,
    thinking_kwargs,
)

logger = logging.getLogger(__name__)

CANDIDATES_PER_RETRIEVER = 15
# EVAL-6: the judges see what the session prompt shows — the query-focused
# excerpt (AUD-2), at SNIPPET_MAX_CHARS — not the chunk's first 1,200 chars.
# Recorded as meta.excerpt; a set without it was graded on the head cut.
EXCERPT = "focused"
LEGACY_EXCERPT = "head1200"


def passage_excerpt(text: str | None, query: str) -> str:
    """The passage text both judges grade: the excerpt `session_prompt`
    would show the generator for this chunk retrieved by this query."""
    return focused_excerpt(str(text or ""), query, SNIPPET_MAX_CHARS)
GRADE_BATCH = 10

GRADING_PROMPT = """\
You are grading search results for an Olympic weightlifting program generator.

The QUERY is what the generator searched for when building one training session (or when
looking for how to correct a technical fault / address a strength limiter). Grade each
PASSAGE for how useful it would be as reference material for that purpose:

2 = directly useful: it addresses the query's subject with concrete programming guidance
    (exercise choice, volume/intensity, progression, correction method) for that context
1 = partially useful: related background, or the right topic without actionable guidance
0 = not useful: different topic, generic filler, table fragments, or off-domain

QUERY: {query}

PASSAGES:
{passages}

Respond with JSON only: {{"grades": [{{"id": <passage id>, "grade": 0|1|2}}, ...]}} — one entry per passage."""

# Constrains the reply (STRUCT-1). One prose-wrapped reply killed the first
# golden build on 2026-09-16; with the schema the item-by-item salvage below
# is a fallback for replies produced without it.
GRADING_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "grades": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"id": {"type": "integer"}, "grade": {"type": "integer", "enum": [0, 1, 2]}},
                "required": ["id", "grade"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["grades"],
    "additionalProperties": False,
}


def candidate_pool(loader, query: dict, n: int = CANDIDATES_PER_RETRIEVER) -> list[dict]:
    """Dense ∪ hybrid top-n under the query's production preference, deduped by id.

    The hybrid pool uses equal-weight RRF (lexical_weight=1.0), not the
    down-weighted production constant, so lexical-only candidates keep getting
    graded (AUD-3). A query with `athlete_populations` (session-shaped, RAGX-7)
    adds the dense top-n under the population-source penalty production
    applies, so the chunks that move up when population sources move down are
    graded too.

    The leg production runs comes first, so the pool's head is the ranking
    `run_eval` scores; it is stored as the query's `ranking`, which the offline
    gate replays (tools/record_eval_fixture.py)."""
    pool: dict[int, dict] = {}
    legs: list[dict] = [{"hybrid": False}, {"hybrid": True, "lexical_weight": 1.0}]
    if query.get("athlete_populations") is not None:
        legs.insert(0, {"hybrid": False, "athlete_populations": query["athlete_populations"]})
    for leg in legs:
        for r in loader.similarity_search(
            query=query["query"], top_k=n, min_similarity=VECTOR_SEARCH_MIN_SIMILARITY,
            preferred_chunk_types=query.get("preferred_chunk_types") or None, **leg,
        ):
            pool.setdefault(r["id"], r)
    return list(pool.values())


def build_grading_prompt(query: str, candidates: list[dict]) -> str:
    passages = "\n\n".join(f"[id {c['id']}] {passage_excerpt(c.get('raw_content'), query)}" for c in candidates)
    return GRADING_PROMPT.format(query=query, passages=passages)


_GRADE_ITEM_RE = re.compile(r'\{\s*"id"\s*:\s*(\d+)\s*,\s*"grade"\s*:\s*(\d)\s*\}')


def parse_grades(raw_text: str, allowed_ids: set[int]) -> dict[int, int]:
    """``[{"id": 4684, "grade": 2}, …]`` → ``{4684: 2}`` for allowed ids and
    grades 0–2. A reply with prose around the array, two arrays, or "Extra
    data" after the JSON is salvaged item by item instead of raising — one
    such reply aborted a 45-query build on 2026-09-16."""
    try:
        items: Any = parse_llm_json(raw_text)   # untrusted model JSON, shape-checked below
    except (ValueError, TypeError):
        items = [{"id": int(i), "grade": int(g)} for i, g in _GRADE_ITEM_RE.findall(raw_text)]
    if isinstance(items, dict):
        items = items.get("grades", [items])   # schema wrapper, or a bare single object
    if not isinstance(items, list):
        items = []
    grades: dict[int, int] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            cid, g = int(item["id"]), int(item["grade"])
        except (KeyError, TypeError, ValueError):
            continue
        if cid in allowed_ids and g in (0, 1, 2):
            grades[cid] = g
    return grades


def grade_candidates(client, model: str, query: str, candidates: list[dict],
                     max_tokens: int = GOLDEN_GRADER_MAX_TOKENS) -> dict[int, int]:
    """Grade a query's candidate pool in batches. A batch whose reply can't be
    graded is retried once with a stricter instruction and then skipped with a
    warning — the query keeps the grades of its other batches."""
    grades: dict[int, int] = {}
    for i in range(0, len(candidates), GRADE_BATCH):
        batch = candidates[i:i + GRADE_BATCH]
        ids = {c["id"] for c in batch}
        prompt = build_grading_prompt(query, batch)
        for attempt in (1, 2):
            try:
                message = create_message_with_retries(
                    client, spend_role="judge", model=model, max_tokens=max_tokens,
                    messages=[{"role": "user", "content": prompt}],
                    **json_schema_kwargs(GRADING_SCHEMA, thinking_kwargs(model, "disabled")),
                )
                got = parse_grades(message_text(message), ids)
            except Exception as e:                       # API error, refusal, unparseable reply
                got = {}
                logger.warning(f"grading failed for {query[:50]!r} batch {i // GRADE_BATCH} (attempt {attempt}): {e}")
            if got:
                grades.update(got)
                break
            prompt = build_grading_prompt(query, batch) + "\n\nReply with ONLY the JSON array — no prose, no code fences."
        else:
            logger.warning(f"no grades for {query[:50]!r} batch {i // GRADE_BATCH} after 2 attempts — skipped")
    return grades


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Build the graded golden set for the retrieval eval (RAG-M6)")
    parser.add_argument("--out", type=Path, default=_HERE / "golden.json")
    parser.add_argument("--dry-run", action="store_true", help="print queries + pool sizes; no LLM calls")
    parser.add_argument("--limit", type=int, default=0, help="only the first N queries (smoke test)")
    parser.add_argument("--model", default=None, help="grading model (default: settings.judge_model — JUDGE_MODEL in .env)")
    parser.add_argument("--resume", action="store_true",
                        help="continue an aborted build: queries in <out>.partial.jsonl are not regraded")
    parser.add_argument("--judge", choices=("v1", "v2"), default="v2",
                        help="v2 (default since EVAL-6, 2026-12-09): the rubric judge, which also stores each "
                             "passage's rationale and criterion scores under `judgments`; v1: one 0/1/2 per "
                             "passage (GRADING_PROMPT)")
    parser.add_argument("--extend", type=Path, default=None,
                        help="keep this golden set's grades and grade only the candidates it lacks — the union "
                             "pool for comparing two retrievers (e.g. embedding models) on the same labels")
    args = parser.parse_args(argv)
    from shared import spend
    spend.track_cli()                    # COST-2: prints what the run paid at exit

    from eval.queries import all_queries
    from loaders.vector_loader import VectorLoader

    from shared.config import Settings

    settings = Settings()
    queries = all_queries()
    if args.limit:
        queries = queries[:args.limit]
    loader = VectorLoader(settings)
    client = None
    if not args.dry_run:
        client = create_llm_client(settings)
    model = args.model or settings.judge_model or light_model_for(settings, None)

    base = {}
    if args.extend:
        prior_set = json.loads(args.extend.read_text(encoding="utf-8"))
        prior_judge = (prior_set.get("meta") or {}).get("judge", "v1")
        if prior_judge != args.judge:
            print(f"{args.extend} was graded by judge {prior_judge}; extending it with {args.judge} would mix "
                  "two grading scales. Build a fresh set instead.")
            return 2
        prior_excerpt = (prior_set.get("meta") or {}).get("excerpt", LEGACY_EXCERPT)
        if prior_excerpt != EXCERPT:
            print(f"{args.extend} was graded on the {prior_excerpt} excerpt; this build grades the {EXCERPT} "
                  "excerpt (EVAL-6). Build a fresh set instead.")
            return 2
        base = {q["id"]: q for q in prior_set["queries"]}
    cost = None
    if args.judge == "v2":
        from eval.judge_v2 import JUDGE_V2_GRADE_SOURCE, JudgeCost, chosen_grade, grade_candidates_v2, judgment_record
        cost = JudgeCost()

    checkpoint = None
    if not args.dry_run:
        from shared.checkpoint import Checkpoint
        checkpoint = Checkpoint(args.out, resume=args.resume, signature={
            "model": model, "extend": str(args.extend or ""), "embedding_model": settings.embedding_model,
            **({"judge": args.judge} if args.judge != "v1" else {})})
    graded = []
    try:
        for q in queries:
            if checkpoint is not None and q["id"] in checkpoint:     # RESUME-1
                graded.append(checkpoint.get(q["id"]))
                continue
            pool = candidate_pool(loader, q)
            prior = base.get(q["id"], {})
            if checkpoint is not None:               # BUG-81: the batches an earlier leg did pay for
                prior = checkpoint.partial(q["id"], prior)
            new = [c for c in pool if str(c["id"]) not in prior.get("grades", {})]
            if args.dry_run:
                print(f"{q['id']:44s} pool={len(pool):3d} ungraded={len(new):3d}  {q['query'][:60]}")
                continue
            assert checkpoint is not None   # set whenever not a dry run
            row: dict[str, Any] = {k: q[k] for k in ("id", "kind", "query", "preferred_chunk_types")}
            if q.get("athlete_populations") is not None:     # RAGX-7: run_eval applies the same penalty
                row["athlete_populations"] = q["athlete_populations"]
            if args.judge == "v2":
                judged = grade_candidates_v2(client, model, q["query"], new, cost=cost)
                new_grades = {cid: chosen_grade(j) for cid, j in judged.items()}
                row["judgments"] = {**prior.get("judgments", {}),
                                    **{str(cid): judgment_record(j) for cid, j in judged.items()}}
            else:
                new_grades = grade_candidates(client, model, q["query"], new)
            grades = {**prior.get("grades", {}), **{str(cid): g for cid, g in new_grades.items()}}
            row["grades"] = grades
            row["snippets"] = {**prior.get("snippets", {}),
                               **{str(c["id"]): str(c.get("raw_content", ""))[:160] for c in pool}}
            row["ranking"] = [c["id"] for c in pool[:CANDIDATES_PER_RETRIEVER]]     # `snippets` loses it on --extend
            graded.append(row)
            if all(str(c["id"]) in grades for c in new):
                checkpoint.put(q["id"], row)
            else:                                    # a batch failed: --resume asks for the rest (BUG-81)
                checkpoint.failed(q["id"], row)
            n2 = sum(1 for g in grades.values() if g == 2)
            print(f"{q['id']:44s} pool={len(pool):3d} graded={len(grades):3d} grade2={n2:2d}"
                  + (f"  ${cost.usd:.3f}" if cost is not None else ""))
    finally:
        loader.close()

    if args.dry_run:
        print(f"\n{len(queries)} queries (dry run)")
        return 0
    out = {
        "meta": {"built_at": datetime.now(UTC).isoformat(timespec="seconds"), "model": model,
                 "judge": args.judge, "excerpt": EXCERPT,
                 **({"grade_source": JUDGE_V2_GRADE_SOURCE, "cost_usd": round(cost.usd, 4)}
                    if cost is not None else {}),
                 "candidates_per_retriever": CANDIDATES_PER_RETRIEVER, "n_queries": len(graded),
                 **({"extends": str(args.extend), "embedding_model": settings.embedding_model} if args.extend else {})},
        "queries": graded,
    }
    args.out.write_text(json.dumps(out, indent=1), encoding="utf-8")
    assert checkpoint is not None   # dry runs returned above
    print(f"\ngolden set written: {args.out} ({len(graded)} queries)")
    return 0 if checkpoint.finish() else 1


if __name__ == "__main__":
    sys.exit(main())
