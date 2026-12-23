# Olympic Weightlifting Program Generator

[![CI](https://github.com/dcmshi/oly-program-generator/actions/workflows/ci.yml/badge.svg)](https://github.com/dcmshi/oly-program-generator/actions/workflows/ci.yml)

Generates personalised Olympic weightlifting mesocycles from a RAG pipeline built on ~7,550 live chunks of coaching literature — 23 books, 31 research papers and ~700 web articles (current counts: [docs/CORPUS.md](docs/CORPUS.md)). A 6-step agent pipeline — ASSESS → PLAN → RETRIEVE → GENERATE → VALIDATE → EXPLAIN — applies Prilepin's chart programmatically to enforce per-session volume and intensity constraints before writing each session to the database. Ships with a full FastAPI + HTMX web UI, ARQ background job queue, session logging with PR detection, and a no-key test suite for both subsystems (`make test`).

**Stack:** Python 3.11 · FastAPI · HTMX · asyncpg · Postgres 16 + pgvector · Redis · ARQ · LLMs via OpenRouter (GPT-6.1 Sol / Kimi K3 / DeepSeek V4.1 Flash by default) or Anthropic Claude · OpenAI `text-embedding-3-large` embeddings · Alembic · uv · Docker

![Dashboard](screenshots/02-dashboard.png)

---

## Screenshots

The flow: generate a program → review it week by week → log each session against the prescription → watch the trend per exercise.

**Generate** — triggers the 6-step agent pipeline as a background job
![Generate](screenshots/07-generate.png)

**Program detail** — week accordions, exercise tables with weights / intensity / RPE
![Program detail](screenshots/04-program-detail.png)

**Session logging** — prescribed exercises prefilled, log actual sets/reps/weight/RPE
![Session log](screenshots/05-session-log.png)

<details>
<summary>More screenshots</summary>

**Login**
![Login](screenshots/01-login.png)

**Programs** — every generated program with its phase and status
![Programs](screenshots/03-programs.png)

**Exercise history** — per-exercise trend across all logged sessions
![Exercise history](screenshots/06-history.png)

**Profile**
![Profile](screenshots/08-profile.png)

</details>

---

## Architecture

```mermaid
flowchart TB
    subgraph Sources["📚 Source Material"]
        PDF[PDF Books]
        EPUB[EPUB Books]
        WEB[Web Articles]
    end

    subgraph Ingestion["Ingestion Pipeline  oly-ingestion/"]
        EXT["Extractors<br/>pdf / epub / html"]
        CLASS["Classifier<br/>heuristic + LLM fallback"]
        CHUNK["Chunker<br/>profile-aware sizing"]
        PE["Principle Extractor<br/>LLM (LLM_MODEL)"]
        VL["Vector Loader<br/>OpenAI text-embedding-3-large"]
        SL["Structured Loader<br/>upsert tables"]
    end

    subgraph DB["🗄  Postgres 16 + pgvector"]
        KC[("knowledge_chunks<br/>7,987 chunks (7,552 live) · embeddings")]
        PP[("programming_principles<br/>extracted if/then rules")]
        EX[("exercises · 50+<br/>substitutions · complexes")]
        PC[("prilepin_chart<br/>4 intensity zones")]
        AP[("athletes · maxes<br/>goals · logs")]
        GP[("generated_programs")]
        PS[("program_sessions<br/>session_exercises")]
        TL[("training_logs<br/>log_exercises")]
    end

    subgraph SharedPkg["shared/"]
        CFG["config.py<br/>Settings dataclass"]
        DBSH["db.py<br/>connection helpers"]
        LLM["llm.py<br/>LLM client (OpenRouter / Anthropic) + cost"]
        PRI["prilepin.py<br/>zone lookup + rep targets"]
    end

    subgraph Agent["🤖 Programming Agent  oly-agent/"]
        ORCH["orchestrator.py"]
        ASSESS["1 · ASSESS<br/>assess.py"]
        PLAN["2 · PLAN<br/>plan.py"]
        RETRIEVE["3 · RETRIEVE<br/>retrieve.py"]
        GENERATE["4 · GENERATE<br/>generate.py"]
        VALIDATE["5 · VALIDATE<br/>validate.py"]
        EXPLAIN["6 · EXPLAIN<br/>explain.py"]
    end

    subgraph UI["🌐 Web UI  oly-agent/web/"]
        AUTH["Login / Setup<br/>session auth · bcrypt · multi-athlete"]
        DASH["Dashboard<br/>current week · adherence · warnings · lift ratios"]
        PROG["Program view<br/>week accordions · exercise tables · CSV export"]
        LOGUI["Log session<br/>prescribed vs actual · prefill · PR detection"]
        GEN["Generate<br/>background job · HTMX polling"]
        PROF["Profile / Settings<br/>edit athlete fields · change password · data export"]
        HIST["Exercise History<br/>per-exercise log · trend · back navigation"]
    end

    subgraph CLI["💻 CLI"]
        LOG["log.py<br/>show · session · exercise<br/>status · history"]
        FEEDBACK["feedback.py<br/>outcome + max promotion"]
    end

    CLAUDE(["LLM via LLM_PROVIDER<br/>default: GPT-6.1 Sol on OpenRouter"])

    Sources --> EXT
    EXT --> CLASS
    CLASS -->|prose| CHUNK --> VL --> KC
    CLASS -->|if-then rules| PE --> PP
    CLASS -->|tables| SL --> EX & PC

    ORCH --> ASSESS & PLAN & RETRIEVE & GENERATE & VALIDATE & EXPLAIN
    ASSESS --> AP
    PLAN --> PC & PP
    RETRIEVE --> KC & EX & PP
    GENERATE <--> CLAUDE
    EXPLAIN <--> CLAUDE
    ORCH --> GP & PS

    UI --> DB
    UI -.->|triggers| ORCH
    CLI --> TL & PS
    FEEDBACK --> GP
```

> _If the diagram above doesn't render, see the static PNG: [docs/arch-main.png](docs/arch-main.png)_

---

## Agent Pipeline

Each program generation runs 6 steps in sequence:

| Step | Module | What it does |
|------|--------|-------------|
| 1 · ASSESS | `assess.py` | Load athlete profile, maxes, active goal, recent training history, technical faults |
| 2 · PLAN | `plan.py` | Select phase (accumulation / intensification / realization / general prep) and duration; build per-week intensity and volume targets using Prilepin's chart |
| 3 · RETRIEVE | `retrieve.py` | Fetch fault-targeted exercises via structured lookup; per-session knowledge retrieval — pgvector search, chunk_type as a soft preference, cosine floor 0.45 |
| 4 · GENERATE | `generate.py` | One LLM call per session with a static-first, prefix-cached prompt (labelled `[Cn]` context chunks, per-session principles, the matching template week); retries on JSON parse or validation failures |
| 5 · VALIDATE | `validate.py` | Enforce Prilepin rep ranges, intensity envelope, reps-per-set limits, avoid-list, and principle adherence |
| 6 · EXPLAIN | `explain.py` | One LLM call producing a structured rationale with per-section headings |

A 4-week, 4-session/week program = 16 sessions × ~1–2 LLM calls + 1 explain call. Measured on the default GPT-6.1 Sol via OpenRouter: about **$0.011** per session (vs $0.017 on Kimi K3; TODO.md MODEL-3).

**Models.** `LLM_PROVIDER` picks the endpoint and the per-role defaults (`shared/config.py`): `openrouter` (default) runs generation, explanation, template parsing and vision OCR on GPT-6.1 Sol, principle extraction on Kimi K3, light tasks on DeepSeek V4.1 Flash and the retrieval-eval judge on GLM-5.3 Flash; `anthropic` runs Claude Sonnet 5 / Haiku 4.5 and is the only provider with Message Batches for ingestion. Every role can be overridden by env var.

---

## Programming Model

- **Prilepin's chart** enforced programmatically per session and intensity zone. Hard cap at 1.5× the range ceiling to account for multiple snatch variations referencing the same max.
- **Phase progression** is automatic: adherence ≥ 70% and make rate ≥ 75% in the previous block advances to the next phase; high RPE deviation blocks advancement. Phase and outcome data feed directly into the next program's intensity and volume targets.
- **Cold-start safety**: first program → intensity capped at 80%, max 4 weeks, max exercise complexity 3.
- **Warmup sets**: 2–3 sets at 50–60% prescribed before every competition lift or heavy pull.
- **Pydantic validation** on the `outcome_summary` JSONB field at both write (`feedback.py`) and read (`plan.py`, `generate.py`) boundaries — bad data raises immediately rather than silently degrading future programs.

---

## Knowledge Corpus

Content routed before chunking — classifier sends each section to exactly one path (prose → vector store, if-then rules → principle extraction, tables → structured tables, mixed → both).

Live chunks (quarantined non-content excluded) and extracted principles, 2026-12-09:

| Source | Format | Chunks | Principles |
|--------|--------|-------:|-----------:|
| Charniga — Sportivny Press essays (Wayback) | Web | 1,196 | 344 |
| Catalyst Athletics articles | Web | 1,083 | 495 |
| Research papers — tapering, block periodization, pulling derivatives, deload, sleep, injury, RIR-RPE, female/masters/youth athletes, nutrition, the NSCA weightlifting position statement (31) | PDF / Europe PMC | 915 | 318 |
| Drechsler — *Weightlifting Encyclopedia* | PDF | 695 | 459 |
| Everett — *Olympic Weightlifting* | EPUB | 574 | 76 |
| Stronger by Science articles | Web | 285 | 140 |
| Zatsiorsky — *Science and Practice of Strength Training* | PDF | 273 | 347 |
| Charniga — *Weightlifting Training and Biomechanics* · *A De-Masculinization of Strength* · *There Is No System* | EPUB | 270 | 26 |
| Bompa & Buzzichelli — *Periodization of Strength Training for Sports* | EPUB | 250 | 536 |
| Kono — *Weightlifting, Olympic Style* | PDF (vision OCR) | 230 | 113 |
| Buitrago & Ma — *Chinese Weightlifting: Technical Mastery and Training* | PDF (vision OCR) | 222 | 415 |
| Israetel — *Scientific Principles of Hypertrophy Training* | EPUB | 187 | 21 |
| Roman — *The Training of the Weightlifter* | PDF (vision OCR) | 150 | 421 |
| Medvedev — *A Program of Multi-Year Training in Weightlifting* | PDF (vision OCR) | 141 | 188 |
| Starrett — *Becoming a Supple Leopard* | EPUB | 134 | 16 |
| Foreman — *Olympic Weightlifting for Masters* | EPUB | 128 | 151 |
| Vorobyev — *A Textbook on Weightlifting* | PDF (vision OCR) | 123 | 235 |
| Dan John — *Intervention* | PDF | 115 | 66 |
| Takano — *Weightlifting Programming: A Winning Coach's Guide* | PDF | 97 | 141 |
| Laputin & Oleshko — *Managing the Training of Weightlifters* | PDF (vision OCR) | 97 | 125 |
| Verkhoshansky — *Programming and Organization of Training* | PDF (vision OCR) | 89 | 31 |
| JTS / Max Aita articles | Web | 82 | 20 |
| Zhekov / Charniga — *Weightlifting Training and Technique* | EPUB | 81 | 86 |
| Verkhoshansky & Verkhoshansky — *Special Strength Training: Manual for Coaches* | PDF (vision OCR) | 65 | 210 |
| Everett — *Snatch Error Correction Manual* | PDF | 34 | 17 |
| Everett — *Olympic Weightlifting for Sports* | PDF | 25 | 40 |
| Pendlay — beginner program | Web | 7 | 10 |
| Cissik — summary of Medvedyev's *A System of Multi-Year Training* (tables transcribed) | Web | 4 | 52 |
| **Total** | | **7,552** | **5,099** |

> Source ids, chunk-size profiles, and ingestion notes: [docs/CORPUS.md](docs/CORPUS.md)
> Retrieval quality — graded golden set (72 queries) and the regression gate: [docs/RETRIEVAL_EVAL.md](docs/RETRIEVAL_EVAL.md)

---

## Web UI

FastAPI + Jinja2 + HTMX — no JavaScript build at runtime; the Tailwind CSS is compiled once (`make css`) and committed, and every asset is served from `/static`.

| Page | URL | Description |
|------|-----|-------------|
| Login / Signup | `/login` `/setup` | bcrypt auth, session cookies, multi-athlete support |
| Dashboard | `/` | Current week, adherence, active warnings, lift ratio analysis |
| Programs | `/program` | Every program with its phase and status |
| Program detail | `/program/{id}` | Week accordions, exercise tables, rationale; activate / complete / abandon; CSV export |
| Log session | `/log/{session_id}` | Each prescribed exercise saved on its own: "✓ As prescribed" or edited; extras, delete, PR banner |
| Exercise history | `/history` | Per-exercise trend across all logged sessions |
| Generate | `/generate` | Background job via ARQ + Redis; HTMX polls every 3 s |
| Profile | `/profile` | Edit athlete fields, change password/username, download training log CSV |
| Admin | `/admin/jobs` | Generation job history — cost, session counts, errors per program (admin only) |

---

## Quick Start

```bash
make sync && make up && make migrate  # install deps, start Docker, apply migrations
make web                               # uvicorn on :8080
make worker                            # ARQ worker (separate terminal)
```

Full setup guide, ingestion instructions, CLI usage, and backup/restore: **[docs/SETUP.md](docs/SETUP.md)**

```bash
make test     # no-key test suites for both subsystems (the Makefile lists are the source of truth)
make coverage # coverage report
```

> Full service and deployment architecture: [ARCHITECTURE.md](ARCHITECTURE.md)

---

## Roadmap

The system is production-capable as a single-user app. These are the extensions that would make it genuinely deployable and architecturally interesting:

| # | Area | Description |
|---|------|-------------|
| 1 | **Cloud deployment** | Stack is already containerised with Docker Compose, PgBouncer, Redis, and a `/health` endpoint. Next step is Fly.io / Railway for low-friction deploy, or ECS + RDS + ElastiCache for a stronger AWS infrastructure story. [`docs/design/SCALING.md`](docs/design/SCALING.md) tracks the remaining gaps. |
| 2 | **Multi-agent pipeline** | Current pipeline is a linear chain. Natural evolution: run all session generations in parallel, add a Validation Agent that acts as a critic and sends specific sessions back for targeted revision (rather than retrying with appended errors). LangGraph would fit cleanly on the current stack and produces visualisable agent graphs. |
| 3 | **Real-time autoregulation** | Feedback loop currently operates between programs. V2 would adjust within a running program: RPE consistently above target → reduce next session's intensity by 3–5% automatically, with a confirmation step before applying. Open design question around how much autonomy to grant vs. requiring athlete sign-off. |
| 4 | **Coach mode** | Multi-athlete dashboard showing progression, flagging declining make rates, missed sessions, and RPE drift across athletes. Data model already supports it (athletes table is normalised, auth is in place) — primarily a permissions layer and aggregate query work. |
| 5 | **Retrieval feedback loop** | `source_chunk_ids` and `source_principle_ids` on each session exercise capture which knowledge was used. Chunks cited in high-outcome programs (strong adherence, max improvements) could be boosted in future similarity searches — a lightweight RLHF loop on the RAG pipeline. |
| 6 | **Mobile PWA / API-first** | Athletes log training in the gym on their phones. Either a PWA with offline session logging (sync on reconnect) or an API-first refactor exposing REST endpoints for a React Native / Flutter frontend — both would demonstrate real-world UX thinking and enable integrations with existing training log tools. |
