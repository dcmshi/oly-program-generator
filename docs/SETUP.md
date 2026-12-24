# Setup & Operations Guide

> Quick reference for running, testing, and maintaining the system locally.

---

## Prerequisites

- Python 3.11+
- [uv](https://docs.astral.sh/uv/) — `pip install uv`
- Docker Desktop (for Postgres + PgBouncer + Redis)
- `OPENAI_API_KEY` (embeddings) and one LLM provider key: `LLM_PROVIDER=openrouter` + `OPENROUTER_API_KEY` (the code default since 2026-09-22 — GPT-6.1 Sol / Kimi K3 / DeepSeek V4.1 Flash / GLM-5.3 Flash by role, Claude also reachable through the same account; no Message Batches, so `--batch` runs synchronously) or `LLM_PROVIDER=anthropic` + `ANTHROPIC_API_KEY` (Claude Sonnet 5 / Haiku 4.5 defaults, Batches available). The no-key test suites pin `LLM_PROVIDER=anthropic` themselves, and the live-API tests below need `ANTHROPIC_API_KEY` for the same reason. Optional `TYPESAFE_API_KEY` for Jev label/score decisions. Model roles and the provider notes are in `.env.example`.
- `make` — on Windows: `winget install GnuWin32.Make`, or skip it: `python tasks.py <target>` runs the same targets

---

## Local Setup

### 1. Configure environment

```bash
cd oly-ingestion
cp .env.example .env
```

Edit `.env` and fill in real values — at minimum `POSTGRES_PASSWORD`, `SECRET_KEY`, and the API keys. The file is gitignored and never committed. `shared/config.py` loads it automatically for both subsystems.

Every variable is described in `.env.example`; a blank one means its default. The ones a deployment may need beyond the keys:

| Variable | Default | Effect |
|---|---|---|
| `ALLOW_SIGNUP` | open | `false` closes `/setup` to visitors; the first account and a logged-in admin still get through |
| `TRUSTED_PROXY_HEADER` | unset | Header a reverse proxy puts the client's address in, for the rate limits. Only one the proxy always overwrites |
| `API_DOCS` | off | `true` serves `/docs`, `/redoc` and `/openapi.json` (development only) |
| `ADJUDICATOR_MODEL` | Claude Opus 5.5 | The eval's adjudicator (`eval/judge_adjudicate.py`, `eval/judge_holdout.py`) |
| `EVAL_RUNS_RECORD` | on | `0` stops the eval harnesses from storing their finished runs in `eval_runs`. |

The full production list is in [ARCHITECTURE.md](../ARCHITECTURE.md#production-deployment).

### 2. Install dependencies + start infrastructure

```bash
make sync     # uv sync for both subsystems (shared/ comes along as an editable path dependency)
make up       # docker compose up -d (Postgres + PgBouncer + Redis)
make migrate  # alembic upgrade head (creates all tables + seed data)
```

> **Packaging (CLEAN-5):** `shared/` has its own `pyproject.toml` and both
> subsystems install it editable (`[tool.uv.sources]`), so `import shared…`
> needs no `sys.path` line. The local embedder's `sentence-transformers` (and
> torch) is an optional extra: `uv sync --extra local-embed` in the subsystem
> that runs `EMBEDDING_PROVIDER=local`.

> **Migrations against a non-local database:** `make migrate` rewrites
> `localhost:5432` → `:5433` to bypass the local PgBouncer (transaction pooling
> is incompatible with DDL). For any remote/production database, set
> `ALEMBIC_DATABASE_URL` to a **direct** Postgres URL (not through a
> transaction-mode pooler) — it passes through untouched.

### 3. Ports

| Port | Service | Used by |
|------|---------|---------|
| 5432 | **PgBouncer** (transaction pooling) | `DATABASE_URL` — all application + ingestion traffic |
| 5433 | **Postgres direct** | psql, Alembic DDL, debugging |
| 6379 | Redis | ARQ job queue |

Connection strings: `postgresql://oly:oly@localhost:5432/oly_programming` (app)
and `postgresql://oly:oly@localhost:5433/oly_programming` (direct).

---

## Database Operations

```bash
# Connect (no -it flag on Windows — there is no TTY)
docker exec oly-postgres psql -U oly -d oly_programming -c "\dt"

# Spot-check after an ingestion run
docker exec oly-postgres psql -U oly -d oly_programming -c "
  SELECT source_id, count(*) AS chunks FROM knowledge_chunks GROUP BY source_id;
  SELECT source_id, count(*) AS principles FROM programming_principles GROUP BY source_id;
  SELECT id, status, chunks_created FROM ingestion_runs ORDER BY id DESC LIMIT 5;
"

make reset   # down -v, up, migrate — drops all data and rebuilds
```

`python tasks.py` refuses `reset`, because the volume holds the corpus. Migration 0027 stops, naming the
athlete, if one already has two active programs: supersede one and run `make migrate` again.

**Existing database that predates Alembic:** mark every migration as applied
without running it with `cd oly-agent && uv run alembic stamp head`. Always
stamp `head`, never a specific revision — a partial stamp goes stale as the
chain grows and then dies mid-upgrade on non-idempotent DDL.

---

## Running the Web UI

The web UI requires **three processes** running simultaneously. Open three terminals:

```bash
make up      # Terminal 1: infrastructure (if not already running)
make web     # Terminal 2: uvicorn on :8080 (--reload)
make worker  # Terminal 3: ARQ background worker
```

Open `http://localhost:8080`. Create an account at `/setup` or log in at `/login`.

The web server and ARQ worker are **separate processes** — both connect to the same Redis and Postgres. The worker can be restarted independently without affecting the web server or any open sessions. After pulling an update, run `make migrate` and then restart both: the worker writes what the newest migrations added, and a worker on older code fails the jobs a newer web server queues.

| Process | Role |
|---------|------|
| Docker (Postgres) | Stores knowledge corpus, athlete profiles, programs, training logs |
| Docker (Redis) | Queues generation jobs between the web server and worker |
| uvicorn (web server) | Serves the UI, handles auth, reads/writes DB, enqueues generation jobs |
| ARQ worker | Polls Redis for jobs, runs the 6-step agent pipeline, stores result |

---

## Running Ingestion

If you only want to ingest source material (no web UI needed):

```bash
make up   # Postgres only needed; Redis is not required for ingestion

cd oly-ingestion

# EPUB / PDF book
PYTHONUTF8=1 uv run python pipeline.py \
  --source "./sources/book.epub" --title "Title" --author "Author" --type book

# PDF with vision OCR fallback (scanned / image-only PDFs)
PYTHONUTF8=1 uv run python pipeline.py \
  --source "./sources/book.pdf" --title "Title" --author "Author" --type book --vision

# Catalyst Athletics web articles
PYTHONUTF8=1 uv run python ingest_web.py
```

> The `make` targets set `PYTHONUTF8=1` automatically. When running `uv run` directly on Windows, prefix it manually.

### Exporting a program for someone outside the app

`cd oly-agent && PYTHONUTF8=1 uv run python -m eval.program_export <program_id> --pdf --out ~/Desktop`
writes a standalone `program_<id>.html` and, with Chrome installed, `program_<id>.pdf` (headless
print): maxes on file, the rationale, every session as a table (sets × reps, kg, % of which max, RPE,
rest), warm-ups greyed, and a weekly-loading summary. No login needed — it reads the database. The
in-app **Export PDF** button is the browser-print equivalent.

### Reading the log

A book ingest logs three stage banners with elapsed time (`── 1/3 Extract text … done in 13m 02s`,
`2/3 Classify sections`, `3/3 Route sections`) and one line per section
(`[section 12/48 · 25%] mixed 'Chapter 3' (3,412 ch) · chunks=40 principles=120 · elapsed 4m · ETA ~12m`);
vision OCR logs every 5-page group and any pages still blank after the retry. `ingest_web.py` logs
`[article i/n]` the same way. If you pipe the output through `grep`, add `--line-buffered` or the
file stays empty until the process exits.

### Useful flags

| Flag | Applies to | Effect |
|------|-----------|--------|
| `--vision` | `pipeline.py` | Enables the vision OCR fallback (on `VISION_MODEL`) for image-only PDFs (opt-in — it costs money) |
| `--max-pages N` | `pipeline.py` | Limits extraction to the first N pages — use when testing an OCR run |
| `--ocr-postcorrect` | `pipeline.py` | OCR-QA: pages still garbled after the multi-view check go to the light model for guarded OCR error correction (kept only if the garbled share drops and the length stays within ±10 %); off by default |
| `--no-principle-audit` | `pipeline.py`, `ingest_web.py` | Skip the end-of-ingest pass that strips principle numbers the source text never states (PRIN-AUDIT) |
| `--no-quarantine` | `pipeline.py`, `ingest_web.py` | Skip the Jev junk pass that runs over the new source's chunks at the end of every ingest (per article on the web path) |
| `--force-vision` | `pipeline.py` | With `--vision`: ignore the PDF's text layer and OCR every page — for old scans whose embedded OCR is one block per line (paragraphs lost) or spaced digits |
| `--flip-pages N,N-M,…` | `pipeline.py` | OCR-FLIP: 1-based pages scanned upside down (ranges allowed). They render turned 180° before vision OCR, and a cached page listed here is re-OCR'd once. The OCR gate turns a page it reads in reverse word order on its own; list the pages whose lines came back bottom-to-top. Vorobyev: `40,44,47-57,83,118-319` (every `/Rotate 270` page) |
| `--blank-pages N,N,…` | `pipeline.py` | OCR-QA: 1-based pages checked by eye that carry no text (photo plates, chapter-opener photos, a back cover). Every view reads them as blank, which otherwise fails the run as unresolved. A listed page that produced text still fails it; excused pages are recorded as `ocr_pages_declared_blank` |
| `--no-ocr-cache` | `pipeline.py` | Ignore `sources/.ocr_cache/` and transcribe every page again; by default vision-OCR text is cached per file hash + model, so a re-ingest of an unchanged scanned PDF costs no OCR (ING-M5) |
| `--classifier jev` | `pipeline.py` | Routes sections with one calibrated Jev `Choice` each instead of heuristics + LLM fallback (JEV-1c; beat the heuristic 13:4 on adjudicated disagreements); needs `TYPESAFE_API_KEY`, ~$0.002 per book |
| `--judge jev` | `relabel_chunk_types.py` | Labels through TypeSafe's Jev instead of the light model: one calibrated `Choice` per passage, ~185 ms and ~$0.19 for the corpus; needs `TYPESAFE_API_KEY`. Re-freeze the golden set / baseline after applying it (labels feed the chunk-type preference boost) |
| `--batch` | `pipeline.py`, `relabel_chunk_types.py` | Sends principle extraction, vision OCR (and the relabel calls) through the Message Batches API at half price — `LLM_PROVIDER=anthropic` only; under OpenRouter it degrades to synchronous with a warning. Principle sections are queued and sent as one batch after the section loop (without `--batch` they are extracted a few at a time during it); a batch takes minutes to hours, so not for smoke tests (COST-1) |
| `--contextualize` | `pipeline.py`, `ingest_web.py` | Writes an LLM retrieval-context prefix (1–2 sentences) into each chunk before embedding and into `knowledge_chunks.context_prefix`; one short call per chunk, opt-in (RAG-M3) |
| `--context-model MODEL` | `pipeline.py`, `ingest_web.py` | Model for `--contextualize` (default: the light model) |
| `--categories technique` | `ingest_web.py` | Restrict to one category instead of all priority categories |
| `--site charniga` | `ingest_web.py` | Crawl Charniga via the Wayback CDX index instead of Catalyst |
| `--site urls --url-file sources/url_lists/<name>.json` | `ingest_web.py` | Ingest a curated URL list from any site (SBS, JTS, Pendlay); generic WordPress-style extraction, progress in `sources/urls_progress.json` |
| `--new-only` | `ingest_web.py` | Catalyst top-up: only articles newer than the newest one in `sources/catalyst_progress.json`, from the `/articles/` index (catches articles not yet filed under a section; keeps crawled sections + unfiled ones). Usually 2–3 requests when nothing is new; combine with `--dry-run` to preview |
| `--limit 20` | `ingest_web.py` | Cap article count for a smoke test |
| `--dry-run` | `ingest_web.py` | Collect URLs only, ingest nothing |
| `--delay SECONDS` | `ingest_web.py` | Pause after an article before the next live request (default 1.0), on top of the per-host spacing; pages read from the cache don't wait |

PDF ingestion fails before classification when extraction yields no text or OCR leaves pages unresolved. The run is marked failed and resumable rather than completed with missing content; correct the source or OCR settings and re-run the same command.
`pipeline.py` exits 1 when a section failed; the same command resumes at that section.

Web ingestion records completed URLs in `sources/catalyst_progress.json` (and
`charniga_progress.json`). Runs are safe to interrupt — a re-run resumes and
skips what is already stored. Delete the progress file to force a full re-ingest.

### Importing Kobo purchases

Kobo's download button yields Adobe-DRM `.acsm` tickets, not EPUBs. `kobo_import.py check | authorize | fulfil | export | verify` drives Calibre + the DeACSM and DeDRM plugins end to end (`fulfil` exits 1 when a file could not be fulfilled or stripped, and `--delete` keeps that file) — see [KOBO-IMPORT.md](KOBO-IMPORT.md) for the plugin list and pitfalls.

### Maintenance scripts: dry run or write

Each script below prints `WRITING: …` or `DRY RUN: …` first (`cli_mode.py`).

| Writes by default (`--dry-run` to preview, `--apply` accepted) | Writes only with `--apply` |
|---|---|
| `quarantine_chunks` · `retag_chunks` · `reembed` · `relabel_chunk_types` · `dedupe_principles` · `backfill_context` | `normalize_rep_notation` · `tag_source_population` · `principle_audit` (with `--backup FILE`) · `mine_accessories` |

### Re-tagging existing chunks

After changing `KEYWORD_TO_TOPIC` in the chunker, re-tag stored chunks in place —
no re-embedding and no API cost:

```bash
PYTHONUTF8=1 uv run python retag_chunks.py               # all chunks
PYTHONUTF8=1 uv run python retag_chunks.py --source-id 499
PYTHONUTF8=1 uv run python retag_chunks.py --dry-run     # preview only
```

### Tagging source populations

`sources.population` (female / youth / masters) is set from the title when a
source is inserted (`source_profiles.infer_source_population`). After changing
those patterns, or after a restore from a dump older than migration 0025,
re-tag the stored rows (RAGX-7; free, no re-embedding):

```bash
PYTHONUTF8=1 uv run python tag_source_population.py          # dry run: list the changes
PYTHONUTF8=1 uv run python tag_source_population.py --apply
```

---

## Running the Agent via CLI

To generate programs or log sessions without the web UI:

```bash
cd oly-agent

# Generate a program
uv run python orchestrator.py --athlete-id 1 --dry-run  # ASSESS + PLAN only
uv run python orchestrator.py --athlete-id 1            # full generation
uv run python orchestrator.py --athlete-id 1 --macrocycle 16 --dry-run  # plan a 16-week macrocycle (goal's meet date wins)
uv run python orchestrator.py --athlete-id 1 --macrocycle-id 3          # generate that macrocycle's next block

# Training log
uv run python log.py show     --athlete-id 1          # view current week
uv run python log.py session  --athlete-id 1          # log a session (interactive)
uv run python log.py exercise --log-id 5              # add exercise details to a logged session
uv run python log.py status   --athlete-id 1          # RPE / make-rate warnings
uv run python log.py history  --athlete-id 1 --weeks 2  # recent session history
```

CLI generation only needs Postgres (no Redis, no web server, no ARQ worker).

---

## Frontend Assets

Nothing is loaded from a CDN — Tailwind, htmx, Chart.js and both webfonts are all
served from `oly-agent/web/static/`. The generated files are **committed**, so a
clone runs and deploys without npm or network access, and neither target below is
part of setup.

```bash
make css      # compile web/static/tailwind.css from web/tailwind/  (needs npm)
make fonts    # refetch the self-hosted woff2 files + regenerate fonts.css
```

Run `make css` after using a Tailwind utility class that no template used before —
the compiler only emits what it finds in the content globs, so a brand-new class
silently has no styles until you rebuild.

The colour palette lives in `web/tailwind/tailwind.config.js`, defined by role:
`paper` (surfaces), `line` (borders), `ink` (text on those surfaces), `navy` (nav
and primary buttons, with its own light text shades for use *on* navy), and
`canvas` (page background). Tailwind's default `gray` is deliberately left
unremapped and unused — a stray `text-gray-500` renders visibly cool against the
warm theme, and a test fails on any `-gray-` utility.
`web/tailwind/build_palette.py` regenerates the accent tints and audits the
contrast of every fill/text pair the templates use.

## Running Tests

```bash
make test              # all no-key/no-DB tests (both subsystems)
make test-agent        # oly-agent unit + web router tests
make test-ingestion    # oly-ingestion unit tests
make lint typecheck    # ruff + ty, at the versions pinned in the Makefile
make check             # repo rules: sys.path, LLM client, test lists, tailwind.css
make coverage          # both suites under coverage; fails under the floors in coverage-floor.ini
make eval              # retrieval gate vs baseline.json (corpus DB + OPENAI_API_KEY)
make clean             # delete tool caches and coverage files
```

Without `make` (Windows), `python tasks.py <target>` runs the same targets from the Makefile's own lists; with no argument it lists them. `PYTHONUTF8=1 uv run python -m shared.doctor` (from either subsystem) is a free preflight to run before anything paid. `.pre-commit-config.yaml` holds optional commit hooks that run the lint and `make check` rules (`pre-commit install`).

A warning raised in our own code fails the suite it runs in, and a template that prints a variable its route didn't pass fails the agent suite.

### Tests that need a database or an API

They are not in `make test`, and skip unless a switch allows them:

| Switch | Runs | Needs |
|---|---|---|
| `INTEGRATION_DB=1` | The DB suites, with the paid APIs replaced by a local stub | A **throwaway** Postgres at Alembic head |
| `INTEGRATION_PAID=1` | Tests that only call a paid API | The provider's key |
| `INTEGRATION_TESTS=1` | Both, against the real APIs | Both |

```bash
# free: DATABASE_URL must be a throwaway database (one holding a corpus is refused)
DATABASE_URL=postgresql://… make test-integration

# paid, and they write test rows
cd oly-ingestion && INTEGRATION_TESTS=1 uv run pytest tests/test_principle_extractor.py   # judges what the model extracted, so never stubbed
cd oly-ingestion && INTEGRATION_TESTS=1 uv run pytest tests/test_pipeline.py              # both keys, e2e
```

CI runs the first form on an empty database, after taking the migrations up, down to nothing and up again.

Finished runs of `run_eval`, `judge_holdout check`, `model_baseline`, `program_judge` and `dosing_report`
are stored in `eval_runs` and shown on `/admin/eval`. To start its trend at the frozen baseline (once, free):

```bash
cd oly-agent
PYTHONUTF8=1 uv run python -m eval.runs --import-baseline --dry-run   # print the row
PYTHONUTF8=1 uv run python -m eval.runs --import-baseline
```

Program quality (EVAL-4, paid; eval athlete only):

```bash
cd oly-agent
PYTHONUTF8=1 uv run python -m eval.program_judge 65 66 --dry-run   # prompt sizes, no calls
PYTHONUTF8=1 uv run python -m eval.program_judge 65 66             # every pair in both orders + citation faithfulness
```

Every paid ingestion run ends with a spend summary by role (COST-2); `pipeline.py` and
`ingest_web.py` also store it in `ingestion_runs.result.spend`:

```bash
docker exec oly-postgres psql -U oly -d oly_programming -c \
  "SELECT id, source_id, result->'spend'->>'usd' AS usd FROM ingestion_runs ORDER BY id DESC LIMIT 5"
```

The canonical list of which suites run without a DB or keys is `AGENT_TESTS` /
`INGESTION_TESTS` in the root `Makefile` — prefer that over any list in prose.

---

## Database Backup & Restore

Backups are stored in `backups/` (gitignored). The custom format (`-Fc`) is compressed and supports selective restore.

```bash
make backup                                                   # backups/oly_programming_<date>.dump
make restore FILE=backups/oly_programming_2026-03-19.dump CONFIRM=yes
```

`python tasks.py backup` and `python tasks.py restore FILE=… CONFIRM=yes` are the same (`tools/db_dump.py`, through the `oly-postgres` container). A backup never overwrites an existing file, and a failed `pg_dump` leaves nothing behind. **A restore drops and replaces every table the dump holds**, so it refuses without `CONFIRM=yes` and refuses a file that isn't a custom-format dump. Back up first.

### Full recovery (Docker volume wiped)

```bash
make up && make migrate                                       # 1. recreate the schema
make restore FILE=backups/<newest>.dump CONFIRM=yes           # 2. restore the data on top
```

For a dump older than the current migrations, leave out the first `make migrate`: restore into the empty database (the dump carries its own schema), then run `make migrate` to bring it to head.

---

## Granting Admin Access

The admin pages are `/admin/jobs` (generation history), `/admin/trace/{program_id}` (one program's steps and LLM attempts, with prompts), `/admin/eval` (eval runs against the gate) and `/admin/usage` (spend and budgets). They are restricted to athletes with `is_admin = true` (athlete id=1 is seeded as admin). To grant access to another user:

```sql
UPDATE athletes SET is_admin = true WHERE username = 'someone';
```

The flag is read from the database on every request, so granting or clearing it takes effect at once.

### Monthly budgets

An admin sets each login's monthly budget on `/admin/usage` (blank = no cap, 0 = nothing may start). Paid jobs are
refused once the month's recorded spend reaches it; every login sees its own on `/usage`. Spend is recorded from
migration 0031 on. To fill in the attempts logged before that (once, free):

```bash
cd oly-agent
PYTHONUTF8=1 uv run python -m web.backfill_spend           # show what it would add
PYTHONUTF8=1 uv run python -m web.backfill_spend --apply
```

---

## Project Structure

Tracked files only (`git ls-files`); tests, templates and data files are summarised per directory.

```
oly-program-generator/
├── README.md · LICENSE
├── Makefile                         # Every dev task, the no-key test lists, the pinned ruff / ty versions
├── tasks.py                         # Runs the Makefile's targets without make (UTIL-1)
├── tools/                           # check_repo.py (repo rules) · db_dump.py (backup / restore) · clean.py ·
│                                    # record_eval_fixture.py (rankings for the offline retrieval gate)
├── CLAUDE.md                        # Claude Code project instructions + invariants
├── ARCHITECTURE.md                  # Service architecture + Mermaid diagrams, production env vars
├── TODO.md                          # Current audit findings and their status
├── TODO-audit-2026-07-03.md         # Older audit + roadmap #17–#23
├── ruff.toml                        # Lint config (ruff version pinned in the Makefile)
├── .pre-commit-config.yaml          # Optional commit hooks: the same checks as make lint / make check
├── .github/                         # workflows/ci.yml (lint, types, suites with coverage floors, DB suites) · dependabot.yml
├── .claude/skills/kobo-import/      # Claude Code skill wrapping kobo_import.py
├── screenshots/                     # README screenshots
├── docs/
│   ├── SETUP.md                     # This file — setup, DB ops, ingestion, CLI, tests, backup
│   ├── SCHEMA.md                    # ER diagrams + table reference (Alembic is the source of truth)
│   ├── CORPUS.md                    # Ingested + planned sources, chunk-size profiles, SOURCE_PROFILE_MAP
│   ├── RETRIEVAL_EVAL.md            # Retrieval-quality baseline and the eval gate
│   ├── RAG_RESEARCH.md              # RAG / ingestion / vector-DB review and remediation plan (RAG-* items)
│   ├── AGENTIC_PLANNING.md          # Agentic planning design and the gates behind the AGENT-* items
│   ├── PROGRAMMING_ASSUMPTIONS.md   # Audit of hard-coded programming decisions (PLAN-1 / PLAN-2)
│   ├── KOBO-IMPORT.md               # Kobo purchase → clean EPUB (Calibre + DeACSM + DeDRM)
│   ├── CONTRIBUTING.md              # Security audit, scaling checklist, coverage
│   ├── DB-MACHINE-RUNBOOK.md        # Historical ops replay list (everything in it has run)
│   ├── arch-*.png                   # Static renders of the Mermaid diagrams
│   └── design/                      # Historical build docs (pipeline, agent, code reference, security, scaling)
│
├── shared/                          # Imported by both subsystems
│   ├── config.py                    # Settings dataclass (reads oly-ingestion/.env); provider-aware model defaults
│   ├── constants.py                 # Project-wide numeric constants
│   ├── checkpoint.py                # Resumable paid harnesses: <out>.partial.jsonl + --resume (RESUME-1)
│   ├── excerpt.py                   # Query-focused chunk excerpts for the prompt (AUD-2)
│   ├── db.py                        # psycopg2 fetch_one / fetch_all / execute helpers, plain_row, athlete_today
│   ├── doctor.py                    # Free preflight: keys, database, Redis, migrations, optional imports (UTIL-8)
│   ├── hashing.py · jsonio.py       # SHA-256 helpers (the chunk dedup key) · atomic JSON and JSONL state files
│   ├── llm.py                       # LLM client (Anthropic SDK → Anthropic or OpenRouter), sending, reading; re-exports:
│   ├── llm_models.py                #   MODEL_CAPS — prices, thinking / sampling rules — and what a call cost
│   ├── llm_schema.py · llm_batch.py #   structured-output schemas · Message Batches
│   ├── retry.py                     # Backoff and Retry-After arithmetic (UTIL-14)
│   ├── spend.py                     # Spend ledger: what a paid run spent, by role and model (COST-2)
│   ├── schema_enums.py              # Enum values for the structured-output schemas (mirrored against the migrations)
│   ├── exercise_mapping.py          # EXERCISE_NAME_TO_INTENSITY_REF + COMP_LIFT_REFS, movement families
│   ├── exercise_aliases.py          # Coach-sheet / note names → catalogue rows and max references (CLEAN-1)
│   ├── formulas.py · timeutil.py    # Derived metrics · timezone-aware "today"
│   ├── lift_ratios.py               # The one table of sourced lift-ratio ranges
│   ├── prilepin.py                  # Zone lookup + per-session rep targets
│   ├── program_sql.py               # Program delete / activate SQL, once for asyncpg and psycopg2 (CLEAN-3)
│   └── volume_tables.py             # Selectable comp-lift volume tables: Prilepin / Medvedev (PLAN-3d)
│
├── oly-ingestion/                   # Ingestion pipeline (CLI only)
│   ├── pyproject.toml · uv.lock
│   ├── .env.example                 # Template for the gitignored .env (keys, provider, model roles)
│   ├── docker-compose.yml           # Postgres + PgBouncer + Redis
│   ├── config.py                    # Shim re-exporting shared/config.py
│   ├── pipeline.py                  # EPUB / PDF / article ingestion orchestrator
│   ├── ingest_web.py                # Web ingestion (Catalyst · Charniga via Wayback · curated URL lists)
│   ├── paths.py · cli_mode.py       # sources/, logs/ and cache paths · the WRITING / DRY RUN banner
│   ├── web_fetch.py                 # Polite fetching for every web path: robots.txt, spacing, page cache (WEB-POLITE)
│   ├── kobo_import.py               # Kobo .acsm → DRM-free EPUB via Calibre (docs/KOBO-IMPORT.md)
│   ├── retag_chunks.py              # Re-tag stored chunks after KEYWORD_TO_TOPIC changes
│   ├── tag_source_population.py     # Backfill sources.population from titles (RAGX-7)
│   ├── relabel_chunk_types.py       # Re-label chunk_type with the light model or Jev
│   ├── backfill_context.py          # Adds --contextualize prefixes to stored chunks
│   ├── reembed.py                   # Re-embed chunks under a new embedding model (RAG-M8 / EMBED-1)
│   ├── normalize_rep_notation.py    # Rewrite Roman's fraction-notation sets in stored chunks + re-embed (DOG-2r)
│   ├── quarantine_chunks.py         # Jev junk pass — marks non-content chunks quarantined (CLI)
│   ├── dedupe_principles.py         # Marks restated principles duplicate_of their canonical twin
│   ├── mine_accessories.py          # DOG-2g — accessory exercises named in prose → exercises (report, --apply)
│   ├── principle_audit.py           # PRIN-AUDIT — strips principle numbers the source never states (CLI)
│   ├── principle_model_compare.py   # Head-to-head principle extraction across models (MODEL-2)
│   ├── template_model_compare.py    # Template parsing across models vs a hand-checked reference (ING-EVAL-1)
│   ├── ocr_model_compare.py         # Vision OCR across models on fixed scanned pages (ING-EVAL-1)
│   ├── eval_refs/                   # template_parse_reference.json (counts + spot facts; text stays in sources/eval/)
│   ├── ocr_audit.py                 # Re-runs the OCR-QA checks on cached OCR output
│   ├── eval_queries.py              # Original hand-written retrieval queries
│   ├── extractors/                  # pdf_extractor (PyMuPDF → pdfplumber → vision OCR) · epub_extractor ·
│   │                                # html_extractor · jats_extractor (Europe PMC) · ocr_cache · page_text · spreads
│   ├── processors/
│   │   ├── classifier.py            # Heuristic (+ LLM / Jev) section routing
│   │   ├── sectioning.py            # Section splitting, capping and fragment merging before classification
│   │   ├── section_processor.py     # Per-section routing shared by both entry points
│   │   ├── chunker.py               # Profile-aware chunking, keep-together patterns, validate_chunk
│   │   ├── source_profiles.py       # Chunk-size profiles + SOURCE_PROFILE_MAP (title → profile)
│   │   ├── topic_tags.py            # KEYWORD_TO_TOPIC + keyword_tag (re-run retag_chunks.py after edits)
│   │   ├── tokens.py                # tiktoken token counting
│   │   ├── rep_notation.py          # Roman's fraction notation → `W kg (P%) × R reps × S sets` (DOG-2r)
│   │   ├── contextualizer.py        # --contextualize retrieval-context prefixes
│   │   ├── principle_extractor.py   # LLM if/then rule extraction (schema-constrained)
│   │   ├── ocr_quality.py           # OCR-QA gate (suspect signals + multi-view agreement)
│   │   ├── ocr_corrections.py       # OCR correction dictionary for Soviet-era sources
│   │   ├── jev_judge.py             # Label / score decisions through Jev (TypeSafe); ask_many is the one fan-out
│   │   ├── ingest_stats.py          # The stats one ingest records (IngestStats)
│   │   ├── principle_audit.py · quarantine.py   # The two end-of-ingest passes; the CLIs above wrap them
│   │   ├── windows.py               # Overlapping windows for long LLM inputs
│   │   └── progress.py              # Stage banners, per-section progress and ETA
│   ├── loaders/
│   │   ├── vector_loader.py         # Chunk insert + dedup + hybrid similarity_search
│   │   ├── embedders.py             # Embedder interface + openai / openai_compat providers
│   │   ├── local_embedder.py        # sentence-transformers provider
│   │   └── structured_loader.py     # Exercises, templates, principles → structured tables
│   ├── sources/                     # Source files + progress JSON (gitignored), except:
│   │   └── url_lists/               # Curated URL lists for --site urls (sbs · jts · pendlay · extras) + one-off scripts
│   └── tests/
│
└── oly-agent/                       # Programming agent + web UI
    ├── pyproject.toml · uv.lock · alembic.ini
    ├── orchestrator.py              # Main pipeline runner (CLI entry point): plan, audit, repair, explain
    ├── week_scheduler.py            # Which weeks run when, one session from prompt to saved row, regenerate_slots (REFAC-30)
    ├── assess.py / plan.py / retrieve.py / generate.py / validate.py / explain.py
    ├── session_prompt.py            # The session prompt: one _*_section helper per section (golden-pinned)
    ├── principle_matcher.py         # Evaluates principle conditions against one session
    ├── exercise_rows.py · volume.py # Reading one exercise row (% → kg) · the one count of competition-lift reps
    ├── prefs.py                     # Training preferences: warm-ups, deload style, volume table (PLAN-2)
    ├── dosing.py                    # Code sets the numbers: loads, reps per set, sets toward the target (DOSE-1)
    ├── complexes.py                 # Exercise complexes: annotation, component counting, display (PLAN-3a)
    ├── coach.py                     # Coach constraints applied to one program (COACH-1)
    ├── macrocycle.py                # Macrocycle block layout, reflow after completion (PLAN-3e)
    ├── demographics.py              # Age / age band from date of birth (AUD-5)
    ├── rerank.py                    # Listwise reranker (built, off — RERANK_ENABLED)
    ├── weight_resolver.py           # LLM output → DB-ready values, [Cn] citations → source_chunk_ids
    ├── program_audit.py             # Whole-program audit before EXPLAIN → generation_params.audit (AGENT-0a)
    ├── audit_repair.py              # Which sessions the audit's errors send back, and when a repair is kept (GEN-2)
    ├── program_resume.py            # Resuming a stopped draft: plan snapshot, saved sessions (RESUME-1)
    ├── rationale_markers.py         # The headings of an unfinished program's rationale
    ├── run_trace.py                 # Step timings of a run → generation_params.trace (FEAT-36)
    ├── session_regen.py · redose.py # Regenerate one session (FEAT-1) · re-dose a running program (FEAT-4, GEN-3)
    ├── max_test.py · competition_day.py   # The max-test session · meet-day warm-up plan
    ├── program_store.py             # The psycopg2 program writer shared by the orchestrator and importers
    ├── models.py · schemas.py       # Pipeline dataclasses · Pydantic models for JSONB columns
    ├── phase_profiles.py · phase_progression.py · session_templates.py
    ├── feedback.py · log.py         # Outcome summary + max promotion · training-log CLI
    ├── import_program_csv.py        # Import a coach-written program CSV as a completed program
    ├── import_program_md.py         # Import a coach-written Markdown/text program to train (--activate)
    ├── program_import.py            # What both importers and the web import page share (FEAT-5)
    ├── setup_auth.py
    ├── coverage-floor.ini           # Modules that must stay covered (oly-ingestion/ has one too)
    ├── eval/                        # Retrieval + model evaluation harness
    │   ├── build_golden.py · run_eval.py · metrics.py · queries.py
    │   │                            # Golden set → golden.json, gated run vs baseline.json
    │   ├── judge_agreement.py · judge_adjudicate.py   # Judge selection (JUDGE-1); the September files are in eval/archive/
    │   ├── judge_v2.py · judge_holdout.py   # The golden-set judge and the hold-out that chose it (EVAL-6)
    │   ├── model_baseline.py        # Generation-model baseline runs (model_baseline_*.json; older runs in eval/archive/)
    │   ├── context_diversity.py     # Composed-context diversity metric (AUD-3)
    │   ├── context_simulate.py      # Replays a program's session queries through compose_session_context
    │   ├── openrouter_prices.py     # Every OpenRouter endpoint's price, quantization and schema support
    │   ├── dosing_report.py         # What DOSE-1 dosing did to generated programs (from generation_log)
    │   ├── program_audit.py         # AGENT-0a audit of stored programs (plan read back from the prompts)
    │   ├── program_judge.py         # EVAL-4 LLM grader: pairwise on the coach rubric + citation faithfulness
    │   ├── runs.py                  # One eval_runs row per finished run, for /admin/eval (FEAT-37)
    │   ├── program_diff.py          # Side-by-side program comparison
    │   └── program_export.py        # Standalone HTML / PDF export of a program
    ├── migrations/                  # Alembic env + versions/ (`alembic history` for the chain)
    ├── tests/                       # Unit + router tests (the Makefile lists which need no DB/keys); factories.py has the builders
    └── web/                         # FastAPI web UI
        ├── app.py                   # Application factory + middleware + Jinja2 filters
        ├── async_db.py              # asyncpg pool (web-only async DB layer)
        ├── worker.py · jobs.py      # ARQ worker entry point + job handler
        ├── auth.py · deps.py        # bcrypt auth, revocable sessions · settings/db/limiter dependencies
        ├── login_throttle.py        # Failed logins per username, in Redis (SEC-3)
        ├── units.py · training_days.py   # kg / lb display and entry · training weekdays → session dates
        ├── formparse.py · options.py · logging_config.py
        ├── coach_form.py            # Coach-mode form parsing, pre-filled from the profile (COACH-1)
        ├── coach_presets.py · roster.py   # Saved coach briefs (FEAT-21) · the coach page's athlete rows (FEAT-18)
        ├── set_log.py               # Per-set logging: reading set rows, deriving the exercise row (FEAT-9)
        ├── plan_compare.py · emphasis.py   # Free plan preview / comparison (FEAT-33) · lift-emphasis hint (FEAT-29)
        ├── program_calendar.py      # Month grid and .ics of the active program (FEAT-15)
        ├── spend_store.py · backfill_spend.py   # A job's spend → llm_spend · fill it from generation_log (FEAT-40)
        ├── routers/                 # auth · setup · dashboard · program · session_edit · log_session · coach · labels
        │                            # generate · plan_compare · import_program · export · account · history · calendar
        │                            # report · competition · profile · usage · admin · admin_trace · admin_eval · health
        ├── queries/                 # Async DB query modules (share.py builds the share page, account.py the export and deletion)
        ├── tailwind/                # Tailwind source (input.css, tailwind.config.js palette, package.json),
        │                            # build_palette.py (tints + contrast audit), build_fonts.py
        ├── static/                  # Committed build output: tailwind.css, fonts.css + fonts/*.woff2,
        │                            # vendor/ (htmx, Chart.js), favicon.svg
        └── templates/               # Jinja2 templates + HTMX partials
```
