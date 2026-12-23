# Retrieval Quality Tracker

## Golden-set harness (2026-09-15, RAG-M6) — the gate

**Current files (2026-12-10):** `eval/golden.json` (judge v2, focused excerpt, 72 queries) and `eval/baseline.json` (frozen 2026-12-10, RAGX-7/8); the judge choice rests on `eval/judge_holdout.json` / `judge_holdout_check.json`. Every older artifact named below (the September per-judge `golden_<model>.json`, `judge_adjudication*.json`, `judge_v2_check.json`, the v1-era golden and baseline, and the September–October `model_baseline_*.json` runs) moved to `eval/archive/` in EVAL-5.

**Not re-run since the 2026-12-22 re-ingest.** Five research papers (sources 747, 748, 749, 751, 812) were re-ingested that day ([CORPUS.md](CORPUS.md)). The golden set has not been extended over their new chunks and the gate has not been re-run, so the golden set, the baseline and every score below describe the corpus as it was before. One graded chunk no longer exists: `11184`, grade 1 under `population:masters`.

**Adjudicator.** `judge_adjudicate` and `judge_holdout build` use `ADJUDICATOR_MODEL` (default Claude Opus 5.5, under either provider); `--adjudicator` overrides it. The archived September adjudication was made by Opus 5, so don't mix the two. `judge_adjudicate` writes `eval/judge_adjudication_<adjudicator>.json` (`--out` overrides) and refuses, before any call, to replace another adjudicator's file or to write under `eval/archive/`, whose `judge_adjudication.json` is the truth set of `judge_v2_check` and `judge_holdout`; `--force` lifts both. A harness that is missing any grade of a query, or stopped at `--max-usd`, keeps its `.partial.jsonl` and exits 1. Re-run it with `--resume`: the grades already paid for are kept and only the missing passages are asked for (BUG-81).

**Run history.** Every finished `run_eval` (also `--composed` and `--rerank`) and `judge_holdout check` is stored in `eval_runs` and charted on `/admin/eval`, where only runs under the production settings are held to the gate (FEAT-37). `EVAL_RUNS_RECORD=0` skips it, and `python -m eval.runs --import-baseline` adds the frozen baseline as the first point.

**Offline gate.** `oly-agent/tests/test_offline_eval.py` runs in `make test`: it scores recorded rankings, so it catches a change to the metrics, the gate, the labels or the composition, not to the search. After rebuilding `golden.json`, re-record them with `tools/record_eval_fixture.py --program <id>` and read the diff of `expected`. `build_golden` stores each query's production search order as `ranking`, which the recorder replays. The current `golden.json` predates that key and was extended, so for it the recorder falls back to the order of `snippets`, where chunks added by `--extend` count as ranked last, and prints a warning.

`oly-agent/eval/` scores the live retriever under **production settings**
(`HYBRID_SEARCH_ENABLED` (dense-only since AUD-3), chunk_type preference,
`min_similarity`, `top_k`, `RERANK_ENABLED`) against a graded relevance set, and
fails on regression:

```bash
cd oly-agent
PYTHONUTF8=1 uv run python -m eval.build_golden --dry-run      # 57 queries: 35 production-shaped + 22 legacy
PYTHONUTF8=1 uv run python -m eval.build_golden                # LLM grades dense ∪ hybrid candidates 0/1/2 → eval/golden.json (~$1, Haiku-class)
PYTHONUTF8=1 uv run python -m eval.run_eval --update-baseline  # freeze eval/baseline.json
PYTHONUTF8=1 uv run python -m eval.run_eval                    # gate: nDCG@5 + normalised recall@5; exit 1 on regression
PYTHONUTF8=1 uv run python -m eval.run_eval --dense-only       # ablation
PYTHONUTF8=1 uv run python -m eval.run_eval --hybrid --lexical-weight 0.2 --rrf-k 20 --candidates-per-leg 40   # fusion sweep
PYTHONUTF8=1 uv run python -m eval.run_eval --rerank           # + listwise rerank by the light model (~$0.01)
PYTHONUTF8=1 uv run python -m eval.context_diversity 29        # what generation received: slots, distinct chunks, source share
PYTHONUTF8=1 uv run python -m eval.context_simulate 29 12      # what it would receive now: replays the logged session queries
INTEGRATION_TESTS=1 uv run pytest tests/test_eval_harness.py   # the same gate as a test
```

Production-shaped queries are built with `retrieve.py`'s own query builders
(`build_session_query` per phase × session template, `build_fault_query` per
`FAULT_OPTIONS` value, `build_limiter_query` per limiter), so the eval measures
exactly what generation receives. **Status:** `golden.json` (57 queries, Haiku 4.5
grades over dense ∪ hybrid candidate pools) and `baseline.json` were built on the dev
copy on 2026-09-16 after the full re-ingest — see the section below. Grades are tied to
chunk ids, so rebuild both after any corpus change.

## 2026-12-10: population retrieval and the population-source penalty (RAGX-7 / RAGX-8; current `baseline.json`)

On the v2 labels, the corpus batch of 2026-12-09 cost the session family about
0.04 and the population family about 0.08. The clearest cause was Foreman's
*Olympic Weightlifting for Masters* (868): it held 18 top-5 slots, 15 of them
graded 1, because it gives general advice rather than session prescriptions.
Two separate problems, two changes:

- **RAGX-8: the population qualifier was hurting.** The session query of a
  female / youth / masters athlete ended in `, masters athlete` (AUD-5). Scored
  on the population queries' own grades, the plain session query did better:
  0.785 nDCG@5 against 0.730, with 0 ungraded slots. Masters d2 alone went
  from 0.522 to 0.850. The qualifier pulled general population advice over
  session prescriptions. Now the session query is the same for every athlete,
  and population knowledge has its own query
  (`build_population_query`: "how weightlifting training should be adapted for
  masters athletes"; chosen over two other phrasings by the sources it reached)
  and its own context slot (`MAX_POPULATION_CHUNKS_IN_CONTEXT` = 1, after the
  fault chunks).
- **RAGX-7: population sources filled other athletes' sessions.** The Masters
  book took 4 session, 4 level and 1 deload top-5 slots for an intermediate
  athlete with no population. `sources.population` (migration 0025) marks
  the 17 sources written for one population: 9 masters, 6 female and 2 youth.
  They are tagged from their titles, and championship reports and male / female
  comparisons are left untagged. The session search subtracts
  `POPULATION_SOURCE_MISMATCH_PENALTY` (0.05, the size of the chunk-type boost)
  from a chunk whose source is written for a population the athlete is not in.
  An offline simulation over the top 40 candidates gave the same result at any
  value from 0.03 to 0.05, matching a hard drop of the Masters book from
  non-masters queries. The soft penalty was kept.

**Eval changes.**
- The `population` family is now the 3 population queries, scored raw like
  fault and limiter. The 12 qualified session queries no longer exist in
  production, so they were dropped.
- Session-shaped queries carry `athlete_populations` (the eval athlete's: none),
  and `run_eval` and `--composed` search under the penalty, as production does.
- `build_golden` adds the penalised ranking to the pool.
- `build_golden --extend` (judge v2) graded 79 new pairs for $0.002: 62 for the
  3 population queries, 17 surfaced by the penalty.
- golden.json now has 72 queries and 1,473 pairs.

Same labels, penalty off vs on (raw nDCG@5):

| Family | Off | **On** |
|---|---|---|
| session (16) | 0.756 | **0.773** |
| level (8) | 0.794 | **0.808** |
| deload (4) | 0.818 | 0.818 |
| fault / limiter / legacy | 0.804 / 0.688 / 0.737 | unchanged |
| population (3, new queries) | 0.824 | 0.824 (no penalty on these) |
| **all (72)** | 0.7635 | **0.7688** (nrecall@5 0.5519 → 0.5603) |

Composed context (`--composed`, nDCG@4; population programs are no longer
replayed, so 76 sessions instead of 112):

| Family | Off | **On** |
|---|---|---|
| session (48) | 0.750 | **0.770** |
| level (24) | 0.796 | **0.819** |
| deload (4) | 0.826 | 0.802 |
| **all (76)** | 0.769 | **0.787** |

The deload drop is 4 sessions of one program. Its raw ranking is unchanged;
the program's rotation simply picked different chunks.

Population queries (nDCG@5): female 0.684, youth 0.830, masters 0.956.
Masters puts both of its grade-2 chunks in the top 5: Everett's *Masters*
section and a Masters-book chunk. The rest of the book grades 1, because it
describes how masters athletes train in general; that is what the slot is for.
Female is weakest: two of Zatsiorsky's women's-training pages (graded 1 and
0) hold top-5 slots above three more grade-2 chunks from *Chinese
Weightlifting*'s chapter on women. The corpus
still has no female-specific programming source.

**Gate.** `run_eval` passed against the EVAL-6 baseline (0.7688 / 0.5603 vs
0.7563 / 0.5323), whose `population` entry described the old qualified
queries. **`baseline.json` was re-frozen on this golden set the same day:
nDCG@5 0.7689, nrecall@5 0.5603, all 7 families gated** (72 queries). Logs:
`oly-ingestion/logs/run_eval_freeze_ragx78_20261210.log`, `oly-ingestion/logs/run_eval_ragx78_20261210.log`,
`run_eval_composed_ragx78_20261210.log`, `golden_ragx_extend_20261210.log`.

**What is left of the batch's session cost.** With every 864–869 source
filtered out, the session family scores 0.797 against 0.773 now. The rest is
mostly the NSCA position statement (867, 4 session slots at grade 1), which is
written for athletes of other sports, and two non-batch sources (730, 794) at
grade 1. The same penalty could take an "audience" tag (written for other
sports). It isn't done: 867 gains limiter +0.06, so it needs its own
measurement.

## 2026-12-09 (night): judges grade the prompt's excerpt; judge v2 adopted on a fresh hold-out; golden set re-graded and baseline re-frozen (EVAL-6)

**Why.** The EVAL-3 misses showed two problems with the old setup.
- Both judges graded each chunk's first 1,200 characters. Since AUD-2 the session prompt shows `focused_excerpt(text, query, 1500)` instead. 1,093 of the 1,139 judged chunks were longer than 1,200 characters. For 607 of them, under 60 % of the shown excerpt's words were in the head cut.
- The September truth set could not choose between the judges. On its 420 unanimous pairs v1 is right by construction, and v2's rubric had been tuned on its misses.
- The same miss analysis found 216 upside-down pages in Vorobyev's scan (OCR-FLIP, TODO.md), re-OCR'd and re-ingested before the re-grade.

**Excerpt.** `build_golden.passage_excerpt` = `focused_excerpt(raw_content, query, SNIPPET_MAX_CHARS)`, used by both judges. A golden set records `meta.excerpt` ("focused"), and `--extend` refuses a set graded on the head cut.

**Hold-out (`eval/judge_holdout.py`, `eval/judge_holdout.json`).**
- 196 pairs over 20 queries, round-robin across all 7 families, spread over the stored grades. None are from the September truth set.
- Opus 5.5 graded them once under the v2 rubric on the focused excerpt. The rubric is the spec, and the adjudicator applies it.
- Round 3 of the rubric, written before the hold-out was drawn: a neighbouring fault in the same phase of the lift is topic 1; another phase or another lift is 0. Nothing was tuned on these pairs.
- Cost $0.85.

| grader (GLM-5.3 Flash) | exact | κ | binary | over | under |
|---|---|---|---|---|---|
| stored golden (v1, head excerpt) | 0.622 | 0.438 | 0.837 | 41 | 33 |
| v1, focused excerpt | 0.663 | 0.466 | 0.888 | 45 | 21 |
| **v2 model grade, focused excerpt** | **0.770** | **0.673** | **0.903** | 23 | 22 |
| v2 derived grade | 0.755 | 0.642 | 0.842 | 12 | 36 |

- v2 is ahead in 6 of 7 families, including fault (0.889 vs 0.407) and session (0.850 vs 0.600). It trails on limiter (0.767 vs 0.867).
- A cluster bootstrap over the 20 queries gives v2 − v1 = +0.107 exact, 95 % CI [−0.010, +0.226]. The excerpt alone gives v1 +0.041 [−0.071, +0.151].
- Most of v2's lead comes from the fault queries; without them it is 0.751 vs 0.704.
- **Decision:** v2 (model grade) becomes the golden-set judge. Its κ lead is +0.21, and its errors are balanced: 23 over / 22 under, against v1's 45 / 21.
- **Caveat:** the truth is Opus under the v2 rubric, so v1 is judged against v2's definitions. That choice is deliberate: the rubric is what "useful" means here.

**Golden set re-graded.** `build_golden --judge v2` (now the default), fresh, not extended: 81 queries, 1,632 pairs, 0 left ungraded, $0.04. It is smaller than the v1 set's 2,381 pairs because v1 had accumulated candidates over several `--extend` rounds.
- Grade distribution: 210 / 741 / 681 (0 / 1 / 2).
- Agreement with the old grades on the 1,597 shared pairs: 0.622.
- The old files are kept as `eval/archive/golden_v1_head_20261209.json` and `eval/archive/baseline_v1_head_20261209.json` (EVAL-5).

**Baseline re-frozen** on the v2 set: nDCG@5 **0.7563**, nrecall@5 **0.5323**, and every family is now gated.

| family | n | nDCG@5 | nrecall@5 |
|---|---|---|---|
| deload | 4 | 0.818 | 0.700 |
| fault | 13 | 0.804 | 0.639 |
| level | 8 | 0.794 | 0.625 |
| session | 16 | 0.756 | 0.525 |
| legacy | 22 | 0.737 | 0.478 |
| population | 12 | 0.730 | 0.483 |
| limiter | 6 | 0.688 | 0.375 |

The v1-era numbers (0.8008 / 0.6456) are not comparable: they used a different judge, excerpt and pool.

**RAGX-7 / RAGX-8 under the new labels.** With sources 864–869 filtered out of the ranking, nDCG@5 is 0.770 (session 0.797, population 0.810, limiter 0.632) against 0.754 with them.
- Under v1 labels the batch had looked blameless for the session drop. Under v2 it costs session −0.04 and population −0.08, and the NSCA position statement gains limiter +0.06.
- Foreman's *Masters* (868) takes 18 top-5 slots across the 81 queries, and 15 of them grade only 1: general advice displacing session prescriptions.
- NSCA (867) takes 22 slots, 8 of them grade 2. *Chinese Weightlifting* (869) takes 1.

**Composed context (`--composed`) on the v2 labels:**

| kind | sessions | raw nDCG@4 | composed nDCG@4 | raw source share | composed source share |
|---|---|---|---|---|---|
| all | 112 | 0.766 | 0.753 | 0.522 | 0.417 |
| session | 48 | 0.752 | 0.750 | 0.531 | 0.432 |
| population | 36 | 0.752 | 0.720 | 0.542 | 0.431 |

`eval/judge_v2_check.py` stays as the record of the September truth set. It now grades the focused excerpt against truth graded on the head cut, so don't use it to choose a judge; use `judge_holdout`.

## 2026-12-09 (late): composed-context scoring, 24 new queries, judge v2 measured and set aside (EVAL-1 / 2 / 3)

**Composed context (`run_eval --composed`).** Every program's sessions are replayed in order: week 1 for 3 weeks, then the deload week. Each session's 4 prompt chunks are composed from the production candidate list (`retrieve.search_session_candidates`) with one diversity state per program, then scored at k = 4 next to the raw top 4. Report only, no gate.

| kind | sessions | raw nDCG@4 | composed nDCG@4 | raw max source share | composed |
|---|---|---|---|---|---|
| session | 48 | 0.824 | 0.815 | 0.500 | 0.396 |
| population | 36 | 0.705 | 0.708 | 0.542 | 0.431 |
| level | 24 | 0.621 | 0.640 | 0.469 | 0.365 |
| deload | 4 | 0.747 | 0.747 | 0.375 | 0.312 |
| all | 112 | 0.739 | 0.741 | 0.502 | 0.397 |

The source cap cuts the largest source's share by a fifth at almost no relevance cost.

**New query families (`eval.queries.variant_queries`).** 24 accumulation-phase queries built by `build_session_query`, each family its own `kind`: female / youth / masters (`population`), the deload week (`deload`), beginner / advanced (`level`). They were graded with the v1 judge (`--extend`, $0.006). The gate now compares only the kinds the baseline was frozen on (`gated_summary`), and its numbers are unchanged (0.7875 / 0.6234). Raw nDCG@5: population 0.722, deload 0.731, level 0.646, session 0.827. Roman holds 41 of the 96 top-5 slots across the new queries. The new masters book grades 1 or 0 for session queries, and the youth paper never surfaces (TODO RAGX-8).

**Judge v2 (pydantic, rubric) did not pass.** `eval/judge_v2.py` returns a rationale, then topic / actionable / context_fit / standalone, then a grade, through a pydantic-generated schema (`shared.llm.schema_from_model`). `eval.judge_v2_check` scores it against the Opus 5 adjudication: the 595 disputed pairs, plus the unanimous pairs, where 124 that v2 disputed were re-adjudicated by Opus (`judge_adjudication_extra.json`, $0.45).

| judge (GLM-5.3 Flash) | disputed exact | re-checked unanimous | all 1,139: exact / κ / binary |
|---|---|---|---|
| v1 (current) | 0.640 | 0.694 | **0.779 / 0.701 / 0.900** |
| v2 round 1 | 0.682 | 0.290 | 0.757 / 0.647 / 0.882 |
| v2 round 2 | 0.610 | 0.613 | 0.714 / 0.619 / 0.868 |

Round 1 won the hard pairs but over-graded the easy ones: it counted a different lift or fault as "related", because one of its own anchors said so. Round 2 fixed that and under-graded instead. Further rule changes would be fitted to this truth set, so v1 stays the judge. Next options are in TODO EVAL-3.

## 2026-12-09: golden set extended over the corpus-gap batch; the gate fails and the baseline is not re-frozen

Six sources were ingested (864–869; docs/CORPUS.md #31–#36). That morning the RAGX-2 / BUG-16 backfill re-embedded ~2,000 book and paper chunks with new context prefixes and `section` lines. `build_golden --extend` (GLM judge, $0.025) graded 216 new candidates over 53 queries: 68 rated 2, 117 rated 1, 31 rated 0. Existing grades are unchanged, and every top-5 slot is now graded.

| family | nDCG@5 at the 2026-11-06 freeze | nDCG@5 now | without sources 864–869 |
|---|---|---|---|
| fault (13) | 0.767 | 0.772 | 0.772 |
| legacy (22) | 0.743 | 0.772 | 0.756 |
| limiter (6) | 0.773 | 0.773 | 0.710 |
| session (16) | 0.919 | **0.827** | 0.848 |
| **all (57)** | 0.801 | **0.788** | 0.781 |

nrecall@5 is 0.623 against 0.646, outside the 0.02 tolerance, so `run_eval` exits 1. The last column filters the new sources out of each result list and re-scores (one ablation run, about ±0.005 from the main run). The batch is a net gain: +0.06 on limiter and +0.02 on legacy, against −0.02 on session (NSCA and Masters chunks graded 1 in 6 of the 80 session slots). Most of the session loss is older than the batch. The likeliest cause is the backfill's re-embedding, and Catalyst top-ups are the other change. Roman now holds 34 of the 80 session top-5 slots and Everett 19. `baseline.json` stays at 0.801 / 0.646 until that is understood (TODO RAGX-7).

## 2026-11-06: golden set extended over the 2026-10-19 ingest, baseline re-frozen (current `baseline.json`)

`run_eval` had drifted to nDCG@5 0.780 / nrecall@5 0.625, against the 2026-09-22 gate of 0.795 / 0.640 (tolerance 0.02). Chunks ingested on 2026-10-19 — the *Snatch Error Correction Manual* (13710–13737) and *Better Snatch Overhead Stability* (13738–13739) — now fill fault queries' top 5, but `golden.json` was last extended on 2026-10-12. Ungraded chunks score 0, so fault nDCG@5 fell to 0.693 (TODO DOG-2s).

The same day, DOG-2r rewrote 6 of Roman's fraction-notation chunks as plain rep schemes and re-embedded them. Their ids didn't change, so their grades stand.

`build_golden --extend` graded the 40 new candidates across 20 queries with the GLM judge: 17 rated 2, 19 rated 1, 4 rated 0, skimmed against the snippets.

| family | nDCG@5 (2026-09-22 gate) | nDCG@5 now | nrecall@5 now |
|---|---|---|---|
| fault (13) | 0.756 | **0.767** | 0.623 |
| legacy (22) | 0.743 | 0.743 | 0.559 |
| limiter (6) | 0.773 | 0.773 | 0.533 |
| session (16) | 0.908 | **0.919** | 0.825 |
| **all (57)** | 0.795 | **0.801** | **0.646** |

Every family is at or above the old gate, so `baseline.json` is re-frozen at **nDCG@5 0.801 · nrecall@5 0.646**. The session gain is DOG-2r: the 6 rewritten chunks now rank in the top 5 of all 16 session queries.

## AUD-3 part 2 — 2026-09-22: dense-only production, rerank measured (off), composed-context diversity

Same golden set (57 queries, GLM grades, union pool) and embeddings (`-large`) as the
freeze below. Gate = nDCG@5 + grade-2 nrecall@5; run-to-run noise ≈ ±0.005 nDCG for the
retriever (HNSW + query-embedding jitter; two identical dense runs gave 0.796 / 0.796).

**1. Fusion.** `similarity_search` now takes `lexical_weight` / `rrf_k` /
`candidates_per_leg` (defaults `HYBRID_LEXICAL_WEIGHT`, `RRF_K`,
`HYBRID_CANDIDATES_PER_LEG`); the fused score is `1/(k + vec_rank) + w/(k + lex_rank)`.
Sweep (all 57 queries; session family in the last column):

| variant | nDCG@5 | nrecall@5 | MRR | src share | session nDCG / nR |
|---|--:|--:|--:|--:|--:|
| **dense-only (production now)** | **0.796** | **0.644** | 0.974 | 0.488 | 0.907 / 0.825 |
| hybrid w=1.0 k=60 per=20 (old production) | 0.712 | 0.527 | 0.921 | 0.565 | 0.805 / 0.600 |
| hybrid w=1.0 k=60 per=40 | 0.651 | 0.475 | 0.934 | 0.590 | 0.779 / 0.588 |
| hybrid w=1.0 k=20 per=20 | 0.697 | 0.516 | 0.930 | 0.554 | 0.794 / 0.588 |
| hybrid w=0.5 k=60 per=20 | 0.749 | 0.573 | 0.936 | 0.523 | 0.839 / 0.650 |
| hybrid w=0.5 k=20 per=40 | 0.762 | 0.609 | 0.974 | 0.533 | 0.871 / 0.725 |
| hybrid w=0.3 k=20 per=20 | 0.776 | 0.629 | 0.965 | 0.523 | 0.886 / 0.762 |
| hybrid w=0.2 k=60 per=40 | 0.781 | 0.627 | 0.962 | 0.505 | 0.875 / 0.750 |
| hybrid w=0.2 k=20 per=40 | 0.777 | 0.629 | 0.965 | 0.495 | 0.901 / 0.800 |
| hybrid w=0.1 k=60 per=20 | 0.782 | 0.639 | 0.953 | 0.488 | 0.901 / 0.787 |
| hybrid w=0.1 k=20 per=40 | 0.780 | 0.633 | 0.974 | 0.505 | 0.900 / 0.812 |

(20 variants run; the rest sit between their neighbours.) Every step down in lexical
weight helps and none reaches dense-only, so under `-large` the lexical leg only costs
rank. **`HYBRID_SEARCH_ENABLED = False`**; `HYBRID_LEXICAL_WEIGHT = 0.1` (the best hybrid
row) applies if it is switched back on; the lexical path and its tests stay.
`build_golden` still builds its hybrid pool at weight 1.0 so lexical-only candidates keep
being graded. `baseline.json` re-frozen dense-only: **nDCG@5 0.796 · nrecall@5 0.644** ·
nrecall g≥1 0.930 · recall@5 0.213 · MRR 0.974 · src share 0.488 (+0.080 / +0.114 over the
hybrid freeze below).

**2. Listwise rerank (`oly-agent/rerank.py`, `RERANK_ENABLED = False`).** One
schema-constrained call per query (`{"ranking": [passage numbers]}`, `thinking_kwargs(model,
"disabled")` as base, `message_text`), 400-char query-focused excerpts, cached per (model,
query, candidate ids); any error or malformed reply keeps the retrieval order. Reranking
the dense top 20 surfaced 37 never-graded chunks into the top 5 (scored 0), so the fair
depth is the graded one, **top 15** (`RERANK_TOP_N`):

| rerank of dense top-N | nDCG@5 | nrecall@5 | session | fault | limiter | legacy | $ / 57 queries |
|---|--:|--:|--:|--:|--:|--:|--:|
| none (dense-only) | 0.796 | 0.644 | 0.907 / 0.825 | 0.759 / 0.619 | 0.772 / 0.533 | 0.742 / 0.556 | 0 |
| DeepSeek V4.1 Flash, top 20 (biased) | 0.741 | 0.633 | 0.771 / 0.675 | 0.694 / 0.550 | 0.644 / 0.633 | 0.773 / 0.651 | 0.018 |
| DeepSeek V4.1 Flash (light), top 15, run 1 | 0.817 | 0.686 | 0.893 / 0.812 | 0.731 / 0.554 | 0.861 / 0.700 | 0.802 / 0.670 | 0.012 |
| DeepSeek V4.1 Flash (light), top 15, run 2 | 0.818 | 0.657 | 0.853 / 0.713 | 0.758 / 0.554 | 0.836 / 0.667 | 0.824 / 0.674 | 0.009 |
| GLM-5.3 Flash (judge), top 15 | 0.825 | 0.682 | 0.902 / 0.825 | 0.780 / 0.650 | 0.842 / 0.633 | 0.791 / 0.611 | 0.009 |

The aggregate gain (+0.02 nDCG) comes from the legacy free-form and limiter queries. On the
**session family — which fills most of every composed context — the light-model rerank
lost 0.014 and 0.054 nDCG in two runs** (its own run-to-run spread — 0.04 on session nDCG,
0.03 on aggregate nrecall — is as large as the aggregate gain), and it moved fault nrecall down. GLM
matches dense on sessions and gains on fault/limiter, but GLM is the golden set's judge —
reranking with the grader is circular — it failed (fell back) on 11 of 57 calls, and it
takes ~12 s per call on the prefetch path. **Left off.** Cost would be ≈ $0.0002 per query
(≈ $0.003 per program at 12–16 distinct queries), inside the $0.01 budget, if a future
judge-independent reranker is worth it. Total LLM spend for these measurements: ≈ $0.05.

**3. Composed-context diversity.** `compose_session_context(state=ContextDiversityState)`
keeps per-program use counts (in the orchestrator's per-program query cache under
`CONTEXT_STATE_KEY`, lock-guarded; retrieval runs on the main thread in (week, day) order —
AUD-4 prefetch — so it is also deterministic): (a) each fault's ranked list is walked
least-shown-first, so fault slots rotate; (b) a source holding
`MAX_SOURCE_SHARE_IN_PROGRAM` (0.4) of the program's slots is passed over while another
candidate can fill the slot — a second pass fills any slot left empty, so the cap never
starves a session (DOG-1). Measured with `eval.context_simulate` (the real composition
over each program's logged `session_query`s, dense-only, no generation):

| program | composition | distinct chunks / slots | sources | max source share | chunks in ≥ 50 % of sessions | mean session-chunk similarity |
|---|---|--:|--:|--:|--:|--:|
| 29 | logged (hybrid, 2026-09-21) | 13 / 96 (0.135) | 8 | 0.688 (Everett) | 2 (fault C1/C2 24/24) | — |
| 29 | stateless, replayed | 9 / 96 (0.094) | 3 | 0.500 | 4 (fault C1/C2 24/24) | 0.628 |
| 29 | rotation only (share 1.0) | 12 / 96 (0.125) | 3 | 0.677 | 2 | 0.628 |
| 29 | share 0.5 | 17 / 96 (0.177) | 7 | 0.490 | 0 | 0.623 |
| 29 | **rotation + share 0.4 (production)** | **16 / 96 (0.167)** | **7** | **0.385** | **0** | 0.619 |
| 12 | stateless, replayed | 11 / 64 (0.172) | 5 | 0.500 | 3 | 0.623 |
| 12 | **rotation + share 0.4 (production)** | **17 / 64 (0.266)** | **7** | **0.375** | **0** | 0.616 |

The cost is ≈ 0.01 mean cosine similarity on the session chunks (all above
`VECTOR_SEARCH_MIN_SIMILARITY`); fault chunks still lead every context and the `[Cn]`
order is faults first, then session chunks by rank (RAG-M5). The remaining repetition is
session-side: 12 distinct session queries share most of their top chunks.

## The gate since 2026-09-22 (AUD-3): nDCG@5 + normalised recall; composed-context diversity

**Why the gate moved.** The union-graded golden set (57 queries) holds **23.7 relevant
chunks per query** (grade ≥ 1; 10.3 at grade 2), and 56 of 57 queries have ≥ 5 of them.
With `k = 5`, plain recall@5 = hits / relevant is capped at 5 / 23.7 ≈ 0.21 whatever the
ranking does: it read 0.206 hybrid and 0.213 dense-only, although dense-only is clearly the
better ranker. hit@5 is 1.0 on every query and MRR is 0.93–0.97, so neither of them
registers a change either. Only nDCG@5 moved.

**What is gated now** (`run_eval.GATED_METRICS`, `REGRESSION_TOLERANCE = 0.02` absolute):

- `ndcg_at_k`: graded nDCG@5, unchanged.
- `nrecall_at_k`: **grade-2 recall normalised by min(k, relevant)**
  (`metrics.recall_at_k_normalized`). A top 5 made entirely of directly useful chunks scores
  1.0. The grade-2 set averages 10.3 and is under 5 on only 6 queries, so the metric
  still has range.

Reported but **not gated** (`INFORMATIONAL_METRICS`, kept for continuity with the older
tables below): recall@5, MRR, hit@5, max source share, and `nrecall_g1_at_k`, the same
normalisation over grade ≥ 1. The grade ≥ 1 variant saturates like MRR (0.90 hybrid, 0.93
dense). When relevant ≥ k it is simply precision@5, and nearly every candidate the judge
saw is at least partially relevant. A baseline frozen before a gated metric existed is
skipped on that metric rather than failed. `--update-baseline` now also records the gate
(`"gate": {gated_metrics, tolerance, top_k, hybrid}`).

Re-frozen 2026-09-22 on the same golden set and embeddings (`-large`). The old metrics
reproduce the EMBED-1 freeze to the decimal:

| | nDCG@5 | nrecall@5 (g2) | nrecall@5 (g≥1) | recall@5 | MRR | src share |
|---|--:|--:|--:|--:|--:|--:|
| **hybrid, baseline.json** | **0.716** | **0.530** | 0.902 | 0.206 | 0.930 | 0.572 |
| · session (16) | 0.810 | 0.613 | 0.988 | 0.178 | 1.000 | 0.675 |
| · fault (13) | 0.757 | 0.615 | 0.892 | 0.232 | 0.923 | 0.569 |
| · limiter (6) | 0.786 | 0.567 | 1.000 | 0.181 | 1.000 | 0.467 |
| · legacy (22) | 0.605 | 0.411 | 0.818 | 0.218 | 0.864 | 0.527 |
| dense-only (ablation) | 0.796 | 0.644 | 0.930 | 0.213 | 0.974 | 0.488 |
| · session (16) | 0.908 | 0.825 | 1.000 | 0.180 | 1.000 | 0.538 |

Going from hybrid to dense-only moves the new metric by **+0.114** (session queries
+0.21) and plain recall@5 by +0.007. That gap is the resolution the old gate lacked, and
the reranker / fusion-weight work in AUD-3 is judged on it.

**Composed-context diversity (`eval/context_diversity.py`).** The golden set scores one
query at a time, so it cannot see that a whole program is fed the same few chunks. The
script reads `generation_log.retrieval_set` for a program (read-only; one attempt per
(week, day), the last successful one) and reports the number of slots, the distinct
chunks and distinct-chunk ratio, the largest share of slots filled from one source, and
the chunks shown in ≥ 50 % of sessions (`REPEAT_SESSION_FRACTION`). These are the
**"before" numbers for the context-diversity fix**, measured 2026-09-22:

| Program | sessions | slots | distinct chunks | distinct ratio | sources | max source share | chunks in ≥ 50 % of sessions |
|---|--:|--:|--:|--:|--:|--:|---|
| 29 (advanced, 2026-09-21) | 24 | 96 | 13 | 0.135 | 8 | 0.688 (Everett, 66 slots) | 4534 + 4533 (Everett `fault_correction`), as C1/C2 in 24/24 |
| 12 (2026-09-16) | 16 | 64 | 10 | 0.156 | 4 | 0.844 (Everett, 54 slots) | 4534 + 4533, as C1/C2 in 16/16 |

Program 23 was also requested but has no rows: it no longer exists, and 12 and 29 are the
only programs with logged retrieval sets. In both programs the fault-first
composition puts the same two Everett fault chunks in C1–C2 of every session, which is half
of every context. The fix should raise the distinct ratio and cut the repeat list without
lowering the gated retrieval metrics.

## Embedding upgrade — 2026-09-22 (EMBED-1): `text-embedding-3-small` → `-large` @ 1536 (hybrid freeze, superseded by AUD-3 part 2)

All 6,839 chunks re-embedded with `text-embedding-3-large` (Matryoshka-truncated to the
existing `vector(1536)`; ~7M tokens ≈ $0.90; `reembed.py`). To compare the two models on
the same labels, the golden set was **extended, not rebuilt**: `build_golden --extend`
kept the 1,140 existing grades and had the GLM judge grade only the 477 candidates `-large`
surfaced that `-small` never had (every `-small` pool member was already graded). Both
models were then scored on that union (the vectors were swapped through a backup table,
`emb_backup_small_20260922`, kept for rollback):

| nDCG@5 (union golden, k = 5) | `-small` | `-large` |
|---|--:|--:|
| hybrid (production) — all 57 | 0.664 | **0.721** |
| · session (16) | 0.747 | 0.821 |
| · fault (13) | 0.620 | 0.759 |
| · limiter (6) | 0.685 | 0.786 |
| · legacy free-form (22) | 0.623 | 0.609 |
| dense-only — all 57 | 0.695 | **0.796** |

MRR under hybrid dipped 0.980 → 0.947 (all on legacy queries); recall@5 is capped by the
set (AUD-3) and moved 0.202 → 0.206. The similarity distributions are near-identical
(median top-1 0.628 vs 0.641; 14 vs 15 of 855 top-15 rows below the 0.45 cutoff), so
`VECTOR_SEARCH_MIN_SIMILARITY` is unchanged. **Under `-large`, dense-only beats hybrid
(0.796 vs 0.721)** — the lexical leg now costs rank; re-weighting or dropping it is an
AUD-3 decision, gated on the fixed metrics. Baseline re-frozen under `-large` hybrid:
recall@5 0.206 · MRR 0.930 · nDCG@5 0.716 · max source share 0.572 (re-runs vary ≈ ±0.005:
approximate HNSW + query-embedding jitter). **Rollback:** the `-small` copy (`emb_backup_small_20260922`) was dropped on 2026-10-12 after three weeks on `-large`; going back now means setting `EMBEDDING_MODEL=text-embedding-3-small`, re-embedding with `oly-ingestion/reembed.py` (~$0.15) and restoring `golden.json` / `baseline.json` from git.

## Judge study — 2026-09-21 (JUDGE-1): the grader moved from Haiku 4.5 to GLM-5.3 Flash

Every production role had left Anthropic but the golden set was still graded by Claude
Haiku 4.5. Two tools now make a judge change a measured decision rather than a swap:

- `eval/judge_agreement.py --model X` re-grades the *existing* pool with a candidate and
  reports exact agreement, linear-weighted Cohen's κ on the 0/1/2 scale, and binary
  (relevant-or-not) agreement against the stored grades; `--write` keeps the candidate's
  grades as `eval/golden_<model>.json`.
- `eval/judge_adjudicate.py` builds the inter-judge κ matrix over every judge on disk, sends
  each (query, chunk) pair the judges *disagree* on to a strong adjudicator (Opus 5 in this run,
  `ADJUDICATOR_MODEL` now; blind to the judges' grades), and scores every judge against that adjudication.

Agreement with Haiku alone was misleading — the two best judges scored "worst" on it:

| Judge | κ vs Haiku | accuracy vs Opus 5 (601 disputed) | κ vs Opus | relevant/not vs Opus | over / under | $ per regrade |
|---|---:|---:|---:|---:|---:|---:|
| Kimi K3 | 0.651 | 0.812 | 0.479 | 0.923 | 111 / 105 | ~$1.00 |
| **GLM-5.3 Flash** | 0.620 | **0.813** | 0.475 | 0.919 | 117 / 98 | **~$0.06** |
| Haiku 4.5 (incumbent) | — | 0.750 | 0.336 | 0.872 | 91 / 196 | ~$0.60 |
| DeepSeek V4.1 Flash | 0.592 | 0.690 | 0.232 | 0.832 | 49 / 307 | ~$0.10 |

Inter-judge κ: Haiku–Kimi 0.65, Haiku–GLM 0.62, Haiku–DeepSeek 0.59, Kimi–GLM 0.69,
DeepSeek–anyone ≤ 0.57. 546 of 1,147 pairs were unanimous; on the 601 disputed ones Opus
sided with Kimi and GLM 81 % of the time and with Haiku 75 %. Haiku's and DeepSeek's errors
are almost all *under*-grading (196 and 307 "under" vs 91 / 49 "over"): they call directly
useful chunks "partially useful". Kimi and GLM are balanced and statistically tied; GLM was
chosen on cost (≈ 17× cheaper than Kimi, 10× cheaper than Haiku) and vendor independence.
Caveats recorded: the adjudicator is itself a Claude model (it nonetheless disagreed with
Haiku more than with the open models), and the pool it judged was Haiku-built.

`JUDGE_MODEL` in `.env` (blank = `LIGHT_MODEL`) now names the grader; `build_golden.py`
reads it. Changing it means re-freezing — the baselines below the next heading are the last
Haiku-era numbers and are not comparable to the decimal with the GLM-era ones above them.

## Golden-set baseline — 2026-09-21, GLM judge (superseded)

First freeze under the new judge: same 57 queries, fresh pools (15 candidates per
retriever), graded by GLM-5.3 Flash — 1,140 graded ids, 934 relevant (GLM grades more
chunks relevant than Haiku did: 82 % vs 75 %, consistent with the adjudication finding
that Haiku under-graded). Corpus 6,835 chunks, Haiku labels, `k=5`, hybrid on. Grading cost
≈ $0.06 (GLM's mandatory 1,024-token thinking budget makes it slower than Haiku, ~15 min for
the pool, not dearer).

| Query family | n | recall@5 | MRR | nDCG@5 | max source share |
|---|---:|---:|---:|---:|---:|
| **all (baseline.json)** | 57 | **0.281** | **0.980** | **0.669** | 0.554 |
| fault | 13 | 0.287 | 0.962 | 0.618 | 0.631 |
| limiter | 6 | 0.268 | 1.000 | 0.687 | 0.433 |
| session | 16 | 0.259 | 1.000 | 0.736 | 0.525 |
| legacy (22 free-form) | 22 | 0.298 | 0.970 | 0.646 | 0.564 |

Read against the Haiku-era line below (0.307 / 0.942 / 0.653): recall@5 is lower only because
the denominator grew (more chunks count as relevant under a judge that doesn't under-grade),
while MRR and nDCG — which reward putting a relevant chunk first — both rose. Session queries
lead on nDCG (0.736) with MRR 1.0. Not comparable to the decimal with the Haiku-era numbers;
the regression gate now compares against this freeze.

## Golden-set baseline — 2026-09-21 (corpus 6,835 chunks; Haiku judge — superseded by the GLM re-freeze above)

Rebuilt after the 2026-09-20/21 additions (Charniga stubs, SBS, JTS, Pendlay, Pritchard,
13 open-access papers, Roman, Verkhoshansky, Vorobyev, Bompa, four Charniga volumes, Kono —
`docs/CORPUS.md` rows 12–27; 4,607 → 6,835 chunks, 2,234 → 4,182 principles). Fresh pools,
15 candidates per retriever, graded by the same Haiku 4.5 judge (kept deliberately so the
corpus is the only change — JUDGE-1): 1,158 graded ids, 869 relevant. New rows went through
the Jev quarantine pass at ingest, `dedupe_principles.py` (88 restatements marked) and
`relabel_chunk_types.py --min-id 10562` before grading. Haiku labels, `k=5`, hybrid on.

| Query family | n | recall@5 | MRR | nDCG@5 | max source share |
|---|---:|---:|---:|---:|---:|
| **all (baseline.json)** | 57 | **0.307** | **0.942** | **0.653** | 0.554 |
| fault | 13 | 0.337 | 0.962 | 0.674 | 0.631 |
| limiter | 6 | 0.261 | 1.000 | 0.744 | 0.433 |
| session | 16 | 0.275 | 0.969 | 0.653 | 0.525 |
| legacy (22 free-form) | 22 | 0.324 | 0.894 | 0.615 | 0.564 |

Against the 2026-09-20 freeze (0.282 / 0.950 / 0.644): recall +0.025, nDCG +0.009, MRR
−0.008, and **max source share 0.614 → 0.554** — the new sources are being retrieved rather
than sitting behind Everett/Catalyst. Session queries gained most (recall 0.239 → 0.275); the
one soft spot is `session:intensification:d2:clean` (MRR 0.5, nDCG 0.33), where the top hit
is a Bompa general-strength chunk rather than a clean-specific one — a case for the reranker
noted under the label A/B below. Pools are fresh (not a union with the previous set), so the
absolute numbers are comparable only in direction, not to the decimal.

## Golden-set baseline — 2026-09-20 (union-graded pool; superseded by the 2026-09-21 rebuild)

The golden set was re-graded on the **union** of the candidate pools under two chunk_type
label sets (Haiku's, in production, and Jev's — see JEV-1 in `TODO.md`), additions graded by
the same Haiku 4.5 judge: 1,269 graded ids (was 1,160). Recall drops against the earlier
freeze only because more relevant chunks are now known. Haiku labels, `k=5`, hybrid on.

| Query family | n | recall@5 | MRR | nDCG@5 | max source share |
|---|---:|---:|---:|---:|---:|
| **all (baseline.json, after quarantine)** | 57 | **0.282** | **0.950** | **0.644** | 0.614 |
| all, before quarantine | 57 | 0.279 | 0.950 | 0.640 | 0.621 |
| fault | 13 | 0.303 | 0.962 | 0.662 | 0.646 |
| limiter | 6 | 0.241 | 1.000 | 0.828 | 0.467 |
| session | 16 | 0.239 | 1.000 | 0.643 | 0.663 |
| legacy (22 free-form) | 22 | 0.305 | 0.894 | 0.574 | 0.618 |

Dense-only ablation: 0.274 / 0.965 / 0.649 — same picture as before (hybrid wins recall,
dense edges MRR/nDCG). **Label A/B on this pool:** Jev's labels score 0.255 / 0.936 / 0.614;
the session and limiter families are identical under both label sets, the gap is entirely in
the free-form legacy queries (0.313 → 0.253 recall) and fault queries (0.303 → 0.285), even
though a Sonnet 5 adjudication of the 914 disagreements finds Jev's label the better one in
565 cases vs Haiku's 234 (115 neither). Reading: the chunk-type preference boost benefits from
Haiku's *looser* `programming_rationale` / `fault_correction` sets; more precise labels shrink
the boosted set without a ranking gain. A precision label wants a different lever (a reranker),
not a better labeller.

## Golden-set baseline — 2026-09-20, earlier freeze (superseded by the union-graded pool above)

Corpus: 4,607 chunks · 2,234 principles · 612 sources · 39 templates. Since 2026-09-16:
Medvedev re-chunked (613 × 324 chars → 143 × 1,430), `relabel_chunk_types.py` applied
(`concept` 2,314 → 1,018; `methodology` 0 → 226, `case_study` 0 → 350), Takano and Medvedev
template fragments deduped. The golden set was rebuilt (50 of its graded ids had been Medvedev
chunks) with the same Haiku 4.5 judge, reached through OpenRouter (`LLM_PROVIDER=openrouter`);
57 queries, `k=5`, hybrid RRF on, session chunk-type preference on.

| Query family | n | recall@5 | MRR | nDCG@5 | max source share |
|---|---:|---:|---:|---:|---:|
| **all (baseline.json)** | 57 | **0.307** | **0.950** | **0.655** | 0.611 |
| fault | 13 | 0.344 | 0.962 | 0.674 | 0.662 |
| limiter | 6 | 0.256 | 1.000 | 0.828 | 0.467 |
| session | 16 | 0.255 | 1.000 | 0.643 | 0.663 |
| legacy (22 free-form) | 22 | 0.337 | 0.894 | 0.605 | 0.582 |

Dense-only ablation (`--dense-only`, same golden set): all 0.297 / 0.965 / 0.659; fault
0.323 / 1.000 / 0.674; limiter 0.236 / 1.000 / 0.753; session 0.248 / 1.000 / 0.639; legacy
0.334 / 0.909 / 0.639. Hybrid still wins recall overall and on the limiter / session families
(+0.02 / +0.01 recall, +0.07 nDCG on limiter); dense edges MRR and the legacy nDCG, as on
2026-09-16. The 2026-09-16 numbers below are a different graded pool (re-graded after the
corpus change), so read the change as directional: every family moved up, and the relabel is
what session queries needed (0.210 → 0.255 recall, 0.534 → 0.643 nDCG).

## Golden-set baseline — 2026-09-16 (dev copy, post re-ingest; superseded)

Corpus: 5,077 chunks · 2,135 principles · 612 sources · 49 templates (all seven PDF sources
re-chunked on joined pages with `--contextualize`; Catalyst 428 articles → 1,055 chunks;
Charniga 168 articles → 1,001 chunks). Settings: `top_k=5`, `min_similarity=0.45`, hybrid
RRF on, session chunk-type preference on. `k=5`, 57 queries.

| Query family | n | recall@5 | MRR | nDCG@5 | max source share |
|---|---:|---:|---:|---:|---:|
| **all (baseline.json)** | 57 | **0.255** | **0.904** | **0.574** | 0.614 |
| fault | 13 | 0.300 | 0.962 | 0.669 | 0.708 |
| limiter | 6 | 0.256 | 1.000 | 0.760 | 0.567 |
| session | 16 | 0.210 | 0.906 | 0.534 | 0.625 |
| legacy (22 free-form) | 22 | 0.260 | 0.841 | 0.497 | 0.564 |

Dense-only ablation (`--dense-only`, same golden set): all 0.269 / 0.915 / 0.594; fault
0.317 / 1.000 / 0.715; limiter 0.210 / 1.000 / 0.612; session 0.189 / 0.875 / 0.515; legacy
0.315 / 0.871 / 0.575. **Reading (RAG-M1 acceptance):** hybrid fusion helps the two
production-shaped families that carry structured vocabulary — session queries (+0.02
recall, +0.02 nDCG) and limiter queries (+0.05 recall, +0.15 nDCG) — and costs the
free-form legacy questions (−0.05 recall, −0.08 nDCG), whose wording the lexical leg
matches on incidental terms. The production retriever stays hybrid; the legacy numbers are
the case for a per-family fusion weight (RRF_K or lexical share by query kind) rather than
for switching it off. recall@5 is low everywhere because the grader marks 4–11 chunks
relevant per query and `top_k` is 5 — hit@5 is 0.98 and MRR 0.90, i.e. the first result
is almost always relevant; recall grows with `top_k`, not with ranking changes.

## Legacy 22-query report (print-only)

`oly-ingestion/tests/test_retrieval_eval.py` was deleted on 2026-11-06 (CLEAN-11): the graded harness in `oly-agent/eval/` replaced it. The numbers below are kept as history.

Since 2026-09-15 this report also searches under production settings (hybrid +
session preference); the 2026-03-18 numbers below were taken unfiltered and
dense-only.

## Baseline — 2026-03-18

Corpus: 3,796 chunks · 151 principles · 11 sources (incl. Takano, source_id=2)
Settings: `top_k=5`, `min_similarity=0.45`

| Q# | Query (abbreviated) | Sim range | Topic hits | Type hits | Notes |
|----|---------------------|-----------|------------|-----------|-------|
| 1 | Accumulation volume structure | 0.472–0.511 | ✅ | ✅ | Top result still Soviet abbreviation noise (`concept` type); blocked in agent by chunk_type filter. |
| 2 | Snatch misses forward — exercises | 0.681–0.694 | ✅ | ✅ | |
| 3 | Weeks out for volume reduction | 0.482–0.590 | ✅ | ✅ | 3 results (2 filtered by threshold). Chunks correctly `concept` type. |
| 4 | Beginner → structured programming | — | n/a | n/a | 0 results after threshold — corpus lacks strong content here. Honest. |
| 5 | Squat strength vs C&J | 0.611–0.679 | ✅ | ✅ | |
| 6 | Jerk press-out cause & fix | 0.653–0.680 | ✅ | ✅ | |
| 7 | Clean catch + thoracic mobility | 0.553–0.583 | ✅ | ✅ | |
| 8 | Recovery between heavy sessions | 0.643–0.698 | ✅ | ✅ | Chunks correctly `recovery_adaptation` type. |
| 9 | Competition attempt selection | 0.602–0.655 | ✅ | ✅ | |
| 10 | Multi-year training structure | 0.619–0.664 | ✅ | ✅ | |
| 11 | Sessions/week for intermediate | 0.601–0.621 | ✅ | ✅ | |
| 12 | Prilepin 80–90% sets/reps | 0.461–0.497 | ✅ | ✅ | Low sim expected — Prilepin lives in structured table, not vector store. |
| 13 | Upper back hypertrophy volume | 0.539–0.638 | ✅ | ✅ | Top result now Catalyst back-training article (improved after threshold). Content gap documented in O2. |
| 14 | Hypertrophy alongside comp lifts | 0.580–0.640 | ✅ | ✅ | |
| 15 | Hip mobility for clean receive | 0.588–0.607 | ✅ | ✅ | |
| 16 | Overhead mobility for snatch | 0.700–0.714 | ✅ | ✅ | |
| 17 | Ankle mobility → squat fold | 0.568–0.602 | ✅ | ✅ | |
| 18 | Off-season GPP | 0.605–0.631 | ✅ | ✅ | |
| 19 | Loaded carries + conditioning | 0.582–0.603 | ✅ | ✅ | |
| 20 | RPE autoregulation | 0.496–0.540 | ✅ | ✅ | |
| 21 | Barbell curl (negative) | 0.504–0.569 | n/a | n/a | Returns 5 results — all above threshold. Inherent vector search limitation (see O3). |
| 22 | Back squat percentage (ambiguous) | 0.556–0.607 | n/a | n/a | Multi-source, expected. |

## Open Issues

### O1 — Soviet abbreviation noise (Q1) — RESOLVED 2026-03-18
**Symptom**: Q1 top result was a Medvedev chunk of unexpanded abbreviations at sim=0.511.

**Resolution**: Two-layer defence implemented:
1. `VECTOR_SEARCH_MIN_SIMILARITY = 0.45` added to `shared/constants.py`; `min_similarity` param added to `vector_loader.similarity_search()` (SQL WHERE filter, doesn't count against top_k)
2. ~~Agent's session/limiter searches already filter to `programming_rationale`/`periodization` chunk_types — Soviet `concept` chunks never reach the agent regardless of threshold~~ **Reversed 2026-09-15 (RAG-H2):** that hard filter left session generation 15% of the corpus (`concept` is 61%; 0 of the deload chunks were reachable). `chunk_type` is now a *soft preference* (`preferred_chunk_types` → `CHUNK_TYPE_PREFERENCE_BOOST` on a similarity-ranked candidate pool), so abbreviation-noise chunks are outranked, not excluded. The RAG-H1 re-ingest also replaces the Medvedev fragment chunks that produced this noise.

The Q1 abbreviation chunk (0.511, `concept` type) still appears in the unfiltered eval; in production it now competes on score rather than being filtered out. Re-embedding with expanded abbreviations not worth the cost.

### O2 — Israelit per-muscle volume prescriptions absent (Q13) — CLOSED (content gap)
**Symptom**: No source has specific per-muscle MEV/MAV/MRV volume tables.

**Resolution**: Accepted. Israetel covers the framework; per-muscle tables don't exist in the corpus. Eval expectation updated to not require numbers. Q13 top result improved to Catalyst "Back Training for Weightlifting" (sim=0.638) after threshold filtering removed low-quality chunks. Adding a new source with muscle-specific tables (e.g. RP app data) would close the gap — low priority for a weightlifting tool.

### O3 — Q21 negative test (barbell curl) always returns results — CLOSED (inherent limitation)
**Symptom**: Vector search returns 5 results (sim 0.504–0.569) for out-of-domain queries.
**Resolution**: Expected — `similarity_search` always returns top_k. The 0.45 threshold doesn't help here since all results are above it. A binary relevance gate would be needed but adds significant complexity. ~~In practice the agent's chunk_type filters block most irrelevant content anyway.~~ (2026-09-15: the chunk_type filter is gone — see O1 — so this is no longer a mitigation; production queries are fixed templates that never ask out-of-domain questions, which is the real reason this doesn't matter.)
