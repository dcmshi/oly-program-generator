# Database Schema Documentation

Postgres 16 + pgvector. **30 tables** (plus Alembic's own `alembic_version`), all created by the Alembic chain in `oly-agent/migrations/versions/` — head `0034_keep_grades` (0018 moves the `knowledge_chunks.embedding_model` default to `text-embedding-3-large`; 0019 dedupes `exercise_complexes`, adds `UNIQUE(name)`, `movement_family`, `complexity_level` and seeds 9 complexes; 0020 adds `macrocycles` and `generated_programs.macrocycle_id` / `macrocycle_block_index`; 0021 adds `coach_athletes`; 0022 adds `athletes.olympic_lifting_experience`; 0023 seeds 24 accessory exercises — presses, upper back, hinge, single-leg, core, carries; 0024 adds `coach_labels`; 0025 adds `sources.population` — female / youth / masters / NULL, the population a source is written for, RAGX-7; 0026 adds `athletes.session_version`, SEC-1; 0027 replaces the program and generation-log indexes and makes one active program per athlete a unique index, PERF-14 / PERF-21 / BUG-45; 0028–0034 are in the table below).

**The Alembic migrations are the source of truth.** This page summarises them; where it and a migration disagree, the migration wins (`cd oly-agent && uv run alembic history`). The pre-Alembic `schema.sql` files were deleted on 2026-11-06 (CLEAN-10); `0000_ingestion_schema` holds what the ingestion one created.

| Migration | Tables created | Purpose |
|-----------|---------------:|---------|
| `0000_ingestion_schema` | 11 | Ingestion pipeline — knowledge base, exercises, Prilepin chart (+ seed data) |
| `0001_baseline` | 9 | Programming agent — athletes, programs, sessions, logs |
| `0012_chunk_sources` | 1 | Chunk provenance across sources |
| `0020_macrocycles` | 1 | Macrocycle block sequences (PLAN-3e) |
| `0021_coach_athletes` | 1 | Coach ↔ athlete links (COACH-2) |
| `0024_coach_labels` | 1 | Pairwise coach grades (FEAT-6) |
| `0028_generation_trace` | 0 | `generation_log.stage` / `duration_ms` / `provider` (FEAT-36) |
| `0029_training_log_sets` | 1 | Per-set logging, with the `miss_type` enum (FEAT-9) |
| `0030_eval_runs` | 1 | One row per finished eval run, for `/admin/eval` (FEAT-37) |
| `0031_llm_spend` | 1 | What paid jobs cost, plus `athletes.monthly_budget_usd` (FEAT-40) |
| `0032_coach_presets` | 1 | Saved coach briefs (FEAT-21) |
| `0033_max_history_meets` | 2 | `athlete_max_history` (seeded from the existing maxes) and `competition_results` (FEAT-12 / FEAT-13) |
| `0034_keep_grades` | 0 | `coach_labels` references nullable and ON DELETE SET NULL, plus `compared` (FEAT-17). Its downgrade deletes grades that lost a reference |
| the other 22 | — | Column, index, constraint and seed changes, noted per table below |

Connection: `postgresql://oly:oly@localhost:5432/oly_programming`

---

## Ingestion Schema

Populated by `oly-ingestion/`. Read by `oly-agent/retrieve.py`.

```mermaid
erDiagram
    sources {
        int id PK
        varchar title
        varchar author
        source_type source_type
        int credibility_score
        text population
        timestamp created_at
    }

    prilepin_chart {
        int id PK
        numeric intensity_range_low
        numeric intensity_range_high
        int reps_per_set_low
        int reps_per_set_high
        int optimal_total_reps
        int total_reps_range_low
        int total_reps_range_high
        movement_applicability movement_type
    }

    exercises {
        int id PK
        varchar name
        exercise_category category
        movement_family movement_family
        start_position start_position
        bool is_power
        bool is_muscle
        bool has_pause
        int complexity_level
        text primary_purpose
        text[] faults_addressed
        int parent_exercise_id FK
        int source_id FK
    }

    exercise_substitutions {
        int id PK
        int exercise_id FK
        int substitute_exercise_id FK
        varchar substitution_context
        text preserves_stimulus
    }

    exercise_complexes {
        int id PK
        varchar name
        jsonb exercises_ordered
        int total_reps_per_set
        text primary_purpose
        int source_id FK
    }

    percentage_schemes {
        int id PK
        varchar scheme_name
        training_phase phase
        int week_number
        int day_number
        int exercise_id FK
        int sets
        int reps
        numeric intensity_pct
        int source_id FK
    }

    programming_principles {
        int id PK
        varchar principle_name
        principle_category category
        rule_type rule_type
        jsonb condition
        jsonb recommendation
        int priority
        int source_id FK
        int duplicate_of FK
        real duplicate_probability
    }

    program_templates {
        int id PK
        varchar name
        varchar athlete_level
        varchar goal
        int duration_weeks
        int sessions_per_week
        jsonb program_structure
        int source_id FK
    }

    knowledge_chunks {
        int id PK
        text content
        text raw_content
        vector embedding
        chunk_type chunk_type
        text[] topics
        varchar content_hash
        text embedding_model
        text context_prefix
        tsvector tsv
        bool quarantined
        real junk_probability
        int source_id FK
    }

    chunk_sources {
        int chunk_id FK
        int source_id FK
    }

    ingestion_runs {
        int id PK
        int source_id FK
        ingestion_status status
        varchar file_path
        int chunks_created
        int principles_extracted
        jsonb result
        timestamp started_at
        timestamp completed_at
    }

    ingestion_chunk_log {
        int id PK
        int ingestion_run_id FK
        int chunk_id FK
        int page_number
        varchar section_title
    }

    sources ||--o{ exercises : "source_id"
    sources ||--o{ exercise_complexes : "source_id"
    sources ||--o{ percentage_schemes : "source_id"
    sources ||--o{ programming_principles : "source_id"
    sources ||--o{ program_templates : "source_id"
    sources ||--o{ knowledge_chunks : "source_id"
    sources ||--o{ ingestion_runs : "source_id"
    sources ||--o{ chunk_sources : "source_id"
    knowledge_chunks ||--o{ chunk_sources : "chunk_id"
    programming_principles |o--o{ programming_principles : "duplicate_of"

    exercises ||--o{ exercises : "parent_exercise_id"
    exercises ||--o{ exercise_substitutions : "exercise_id"
    exercises ||--o{ exercise_substitutions : "substitute_exercise_id"
    exercises ||--o{ percentage_schemes : "exercise_id"

    ingestion_runs ||--o{ ingestion_chunk_log : "ingestion_run_id"
    knowledge_chunks ||--o{ ingestion_chunk_log : "chunk_id"
```

### Ingestion Table Reference

| Table | Rows | Description |
|-------|------|-------------|
| `sources` | 732 | Source books, papers and web articles (one row per article). Seed: 6 canonical texts. `population` (0025) marks a source written for female / youth / masters athletes: a session search penalises it for an athlete outside that population (RAGX-7). Set from the title at insert; `tag_source_population.py --apply` backfills. |
| `prilepin_chart` | 4 | Prilepin's intensity zones (55–65, 70–80, 80–90, 90–100%; seed data). The runtime source of truth is `shared/prilepin.py`'s in-memory table, which additionally covers the 65–70 transition band — nothing reads this table at runtime. |
| `exercises` | 70+ | Full exercise taxonomy: competition lifts, variants, pulls, strength, accessory, plyometrics. Self-referencing hierarchy via `parent_exercise_id`. 45 rows from the 0000 seed; 27 coach-block variants (deficit / block / extension / pull-to-hip lifts, jumps, rows, split squats …) from migration 0014 (DOG-1f). Rows the structured loader adds from books are filtered by `pipeline._parse_exercise` (no all-caps or bare-movement chapter headings). |
| `exercise_substitutions` | 10+ | Injury/equipment/fatigue substitution pairs with context. |
| `exercise_complexes` | 15 | Named multi-exercise complexes with ordered JSONB structure. |
| `percentage_schemes` | varies | Extracted percentage programs from source books (week/day/sets/reps/intensity). |
| `programming_principles` | see `docs/CORPUS.md` | LLM-extracted if/then rules from prose. JSONB `condition` (8 schema keys, evaluated per session by `principle_matcher`) + `recommendation` fields. Restated rules are marked, not deleted: `duplicate_of` (FK to the canonical twin — the lowest id — `ON DELETE SET NULL`) and `duplicate_probability` (migration 0016) are set by `oly-ingestion/dedupe_principles.py`, and every query that feeds principles to a prompt filters `duplicate_of IS NULL` (`plan._load_principles`). |
| `program_templates` | 47 | LLM-parsed program structures from books. |
| `knowledge_chunks` | see `docs/CORPUS.md` | Prose chunks with `vector(1536)` embeddings. `embedding_model` + `embedded_at` (migration 0008) record which model produced each row; `similarity_search` only ranks rows in the query's model space and `reembed.py` migrates rows between models. HNSW index for cosine similarity search. SHA-256 dedup via `content_hash`. `context_prefix` (migration 0009, written by `--contextualize`) and the generated `tsv` column feed the lexical leg of hybrid search. `quarantined` (bool, default false), `junk_probability` and `quarantine_reason` (migration 0015) are set by `oly-ingestion/quarantine_chunks.py` for non-content — indexes, reference lists, TOCs, title pages; `similarity_search` excludes quarantined rows from both legs, and the rows stay for dedup and provenance. |
| `ingestion_runs` | per run | Pipeline execution record per source. Tracks progress, timing, and error state; `result` (JSONB, migration 0017) holds the full stats dict including the OCR-QA verdicts (`ocr_pages_unresolved`, `ocr_verdicts`, `chunks_quarantined_jev`), `sections_failed` and `spend` (COST-2: USD, calls and tokens by role and by model; on a failed run it is under `error_details.result`). `checkpoint_data` (JSONB) holds `heartbeat_at`, stamped at every checkpoint, which tells a crashed `processing` run from a live one (BUG-4); `config_snapshot` must match for a run to be resumed. |
| `ingestion_chunk_log` | per chunk | Links chunks to the ingestion run that created them. Enables rollback. |
| `chunk_sources` | per (chunk, source) | Every source a chunk's text appeared in (migration 0012). Dedup is global by content hash, so `knowledge_chunks.source_id` is only "first seen in"; this table keeps provenance for the other sources. |

---

## Agent Schema

Populated and queried by `oly-agent/`.

```mermaid
erDiagram
    athletes {
        int id PK
        varchar name
        athlete_level level
        numeric bodyweight_kg
        int sessions_per_week
        int session_duration_minutes
        text[] technical_faults
        text[] injuries
        int session_version
        numeric monthly_budget_usd
        timestamp created_at
    }

    athlete_maxes {
        int id PK
        int athlete_id FK
        int exercise_id FK
        numeric weight_kg
        varchar max_type
        bool is_competition_result
        date date_achieved
    }

    athlete_goals {
        int id PK
        int athlete_id FK
        goal_type goal
        date competition_date
        numeric target_snatch_kg
        numeric target_cj_kg
        bool is_active
    }

    generated_programs {
        int id PK
        int athlete_id FK
        int goal_id FK
        program_status status
        training_phase phase
        int duration_weeks
        int sessions_per_week
        jsonb athlete_snapshot
        jsonb maxes_snapshot
        jsonb generation_params
        text rationale
        jsonb outcome_summary
        int macrocycle_id FK
        int macrocycle_block_index
        timestamp created_at
    }

    coach_athletes {
        int coach_id PK,FK
        int athlete_id PK,FK
        text origin
        timestamp created_at
    }

    macrocycles {
        int id PK
        int athlete_id FK
        date competition_date
        date start_date
        jsonb blocks
        text status
        timestamp created_at
        timestamp updated_at
    }

    program_sessions {
        int id PK
        int program_id FK
        int week_number
        int day_number
        varchar session_label
        int estimated_duration_minutes
    }

    session_exercises {
        int id PK
        int session_id FK
        int exercise_id FK
        int complex_id FK
        int exercise_order
        int sets
        int reps
        numeric intensity_pct
        numeric absolute_weight_kg
        int[] source_chunk_ids
        int[] source_principle_ids
    }

    training_logs {
        int id PK
        int athlete_id FK
        int session_id FK
        date log_date
        numeric overall_rpe
        int session_duration_minutes
    }

    training_log_exercises {
        int id PK
        int log_id FK
        int session_exercise_id FK
        int exercise_id FK
        varchar exercise_name
        numeric weight_kg
        numeric rpe
        numeric make_rate
        numeric prescribed_weight_kg
        numeric rpe_deviation
        varchar video_url
    }

    training_log_sets {
        int id PK
        int log_exercise_id FK
        int set_number
        numeric weight_kg
        int reps
        int makes
        miss_type miss_type
    }

    athlete_max_history {
        int id PK
        int athlete_id FK
        int exercise_id FK
        numeric weight_kg
        date set_on
        text source
    }

    competition_results {
        int id PK
        int athlete_id FK
        date meet_date
        varchar name
        numeric snatch_1_kg
        bool snatch_1_made
        numeric best_snatch_kg
        numeric best_cj_kg
        numeric total_kg
        numeric target_total_kg
    }

    coach_presets {
        int id PK
        int account_id FK
        text name
        jsonb constraints
    }

    coach_labels {
        int id PK
        int coach_account_id FK
        int program_a_id FK
        int program_b_id FK
        text preferred
        jsonb criteria
        jsonb compared
    }

    llm_spend {
        int id PK
        timestamptz at
        int account_id FK
        int athlete_id FK
        int program_id FK
        text job_id
        text role
        text model
        numeric usd
        bool billed
    }

    eval_runs {
        int id PK
        text kind
        timestamptz finished_at
        jsonb config
        jsonb metrics
        text git_sha
        numeric cost_usd
    }

    generation_log {
        int id PK
        int program_id FK
        int session_id FK
        int week_number
        int day_number
        int attempt_number
        varchar model
        int input_tokens
        int output_tokens
        numeric estimated_cost_usd
        varchar status
        text[] validation_errors
        text stage
        int duration_ms
        text provider
    }

    athletes ||--o{ athlete_maxes : "athlete_id"
    athletes ||--o{ athlete_goals : "athlete_id"
    athletes ||--o{ generated_programs : "athlete_id"
    athletes ||--o{ macrocycles : "athlete_id"
    athletes ||--o{ coach_athletes : "coach_id / athlete_id"
    macrocycles ||--o{ generated_programs : "macrocycle_id"
    athletes ||--o{ training_logs : "athlete_id"
    athletes ||--o{ athlete_max_history : "athlete_id"
    athletes ||--o{ competition_results : "athlete_id"
    athletes ||--o{ coach_presets : "account_id"
    athletes |o--o{ coach_labels : "coach_account_id"
    athletes |o--o{ llm_spend : "account_id / athlete_id"
    generated_programs |o--o{ llm_spend : "program_id"
    generated_programs |o--o{ coach_labels : "program_a_id / program_b_id"

    athlete_goals ||--o{ generated_programs : "goal_id"

    generated_programs ||--o{ program_sessions : "program_id"
    generated_programs ||--o{ generation_log : "program_id"

    program_sessions ||--o{ session_exercises : "session_id"
    program_sessions ||--o{ training_logs : "session_id"
    program_sessions ||--o{ generation_log : "session_id"

    training_logs ||--o{ training_log_exercises : "log_id"
    training_log_exercises ||--o{ training_log_sets : "log_exercise_id"
    session_exercises ||--o{ training_log_exercises : "session_exercise_id"
```

### Agent Table Reference

| Table | Description |
|-------|-------------|
| `athletes` | Athlete profile. Technical faults and injuries drive exercise selection and substitutions; `olympic_lifting_experience` (0022) lifts the novice "avoid the competition lifts" principles off a beginner who has already trained them. `session_version` (0026) makes web sessions revocable: a login copies it into the cookie, a password change or a logout raises it, and `web.auth` refuses a cookie below the stored value. `monthly_budget_usd` (0031) caps what a login's paid jobs may cost in its calendar month: NULL = no cap, 0 = nothing may start. |
| `athlete_maxes` | One `current` max per athlete per exercise (partial unique index). Historical and estimated maxes also stored. The web app writes it only through `queries.program._write_athlete_max`, which also appends to `athlete_max_history`. |
| `athlete_goals` | Active goal drives phase selection in PLAN step. Stores competition date, target totals, and faults to address. |
| `generated_programs` | Mesocycle output. Snapshots athlete state at generation time. At most one `active` program per athlete (`uq_programs_one_active`, 0027). `outcome_summary` JSONB populated after program completion via `feedback.py`. `macrocycle_id` / `macrocycle_block_index` (migration 0020) say which macrocycle block it realises. |
| `macrocycles` | PLAN-3e block sequence: `blocks` JSONB `[{phase, weeks, note}]`, re-flowed when a block completes; `status` active / completed / abandoned (a new plan abandons the old). Block status is derived from the programs pointing at it. |
| `coach_athletes` | COACH-2 coach ↔ athlete links, one row per pair, `CHECK (coach_id <> athlete_id)`. `origin` = `granted` (the athlete gave a coach's username access) or `created` (the coach added an athlete with no login). A coach acts as one linked athlete at a time (session `acting_athlete_id`); the link is re-checked on every request. Deleting either account removes the row. |
| `program_sessions` | One row per training day in the program (week × day). |
| `session_exercises` | Individual exercise prescriptions within a session. `source_chunk_ids` and `source_principle_ids` trace which retrieved knowledge informed each exercise. |
| `athlete_max_history` | Migration 0033 (FEAT-13). Every value a max has had, one row per athlete, lift, day and `source` (`manual` / `max_test` / `meet` / `estimated`; a correction on the same day replaces the value). Read by the PR timeline, the projection and the dashboard sparklines. |
| `competition_results` | Migration 0033 (FEAT-12). One row per athlete and meet date: six attempts (`snatch_1_kg` / `snatch_1_made` … `cj_3_kg` / `cj_3_made`; both NULL = not taken), bodyweight, class, and the goal's targets copied in. `best_snatch_kg`, `best_cj_kg` and `total_kg` are generated columns. |
| `training_logs` | Athlete's actual session record. Links to `program_sessions` for adherence tracking. |
| `training_log_exercises` | Actual sets/reps/weight logged. `make_rate`, `rpe`, and `weight_deviation_kg` drive feedback loop in `feedback.py`. `rpe` and `make_rate` are NULL when the athlete didn't state them ("✓ As prescribed" on the log page stores neither), and every reader skips a NULL. When the entry was logged set by set, its sets, reps, weight (the top made set) and make rate are derived from `training_log_sets`. `video_url` is an optional link. |
| `training_log_sets` | Migration 0029 (FEAT-9). One row per logged set, `UNIQUE (log_exercise_id, set_number)`: `reps` attempted, `makes` (NULL = not marked) and an optional `miss_type`, allowed only on a set with a miss. Absent for an entry logged as a whole. Deleted with its exercise row. |
| `generation_log` | LLM call audit trail. Token counts, cost, retry attempts, validation errors, and `retrieval_set` (JSONB, migration 0010: the labelled knowledge chunks the prompt showed — id, type, source, similarity, score, session query, and `population` on a RAGX-8 population chunk) per attempt. `parsed_response._superseded = true` marks an attempt behind a session that was replaced (FEAT-1 regenerate, GEN-2 repair) or a rejected repair candidate; the final-attempt reader skips it, while its cost still counts. Every paid attempt also carries `_cache_read_tokens` / `_cache_creation_tokens` there, for the prompt-cache hit rate (PERF-5). `stage` (`generate` / `repair` / `regenerate`), `duration_ms` and `provider` (0028) are NULL on older rows; the steps without a row here are timed in `generated_programs.generation_params.trace` (FEAT-36). |
| `coach_labels` | Migration 0024. FEAT-6 pairwise grades: one row per (coach account, program pair), stored in id order (`CHECK (program_a_id < program_b_id)`), with `preferred` a / b / tie, `criteria` JSONB keyed by `coach_rubric.COACH_RUBRIC_KEYS`, a note, and `shown_a_left` (the page shuffles the sides). Exported for AGENT-0c by `eval/export_coach_labels.py`. Since 0034 the three references are nullable and ON DELETE SET NULL, so a grade outlives a deleted account; `compared` (`{"a": {phase, duration_weeks, model}, "b": …}`) says what was graded. Deleting a single program still deletes its grades (`shared/program_sql.DELETE_GRADES`). |
| `coach_presets` | Migration 0032 (FEAT-21). A login's saved coach briefs, `UNIQUE (account_id, name)`: `constraints` in the shape of `generation_params.coach`, without injuries. |
| `llm_spend` | Migration 0031 (FEAT-40). What each finished worker job paid, one row per role and model. `account_id` is the login that started it (whose budget it counts against), `athlete_id` who it was for; all references are ON DELETE SET NULL, so deleting a draft gives no money back. `billed` is false when any call in the row was priced from a rate table. `python -m web.backfill_spend` fills it from older `generation_log` rows (`job_id` = `genlog:<id>`). |
| `eval_runs` | Migration 0030 (FEAT-37). One row per finished eval run (`kind`, `config`, `metrics`, `git_sha`, `models`, `cost_usd`), written by `eval/runs.record_run` and shown on `/admin/eval`. No foreign keys: a run outlives the programs it scored. |

---

## Cross-Schema Foreign Keys

`athlete_maxes.exercise_id` → `exercises.id` (ingestion schema)
`athlete_max_history.exercise_id` → `exercises.id` (ingestion schema)
`session_exercises.exercise_id` → `exercises.id` (ingestion schema)
`session_exercises.complex_id` → `exercise_complexes.id` (ingestion schema)
`training_log_exercises.exercise_id` → `exercises.id` (ingestion schema)

---

## Enum Types

**Ingestion schema (migration `0000`):**

| Enum | Values |
|------|--------|
| `source_type` | `book`, `article`, `website`, `video`, `research_paper`, `manual` |
| `exercise_category` | `competition`, `competition_variant`, `strength`, `pull`, `accessory`, `positional`, `complex` |
| `movement_family` | `snatch`, `clean`, `jerk`, `squat`, `pull`, `press`, `hinge`, `row`, `carry`, `core`, `plyometric` |
| `start_position` | `floor`, `hang_above_knee`, `hang_at_knee`, `hang_below_knee`, `blocks_above_knee`, `blocks_at_knee`, `blocks_below_knee`, `behind_neck`, `rack` |
| `training_phase` | `general_prep`, `accumulation`, `transmutation`, `intensification`, `realization`, `competition`, `deload`, `transition` |
| `chunk_type` | `concept`, `methodology`, `periodization`, `programming_rationale`, `biomechanics`, `case_study`, `fault_correction`, `recovery_adaptation`, `competition_strategy`, `nutrition_bodyweight` |
| `principle_category` | `volume`, `intensity`, `frequency`, `exercise_selection`, `periodization`, `peaking`, `recovery`, `technique`, `load_progression`, `deload` |
| `rule_type` | `hard_constraint`, `guideline`, `heuristic` |
| `ingestion_status` | `started`, `extracting`, `classifying`, `processing`, `loading`, `completed`, `failed`, `partial` |
| `movement_applicability` | `competition_lifts`, `squats`, `pulls`, `all` |

**Agent schema (migration `0001`):**

| Enum | Values |
|------|--------|
| `athlete_level` | `beginner`, `intermediate`, `advanced`, `elite` |
| `biological_sex` | `male`, `female` |
| `goal_type` | `competition_prep`, `general_strength`, `technique_focus`, `pr_attempt`, `return_to_sport`, `work_capacity` |
| `program_status` | `draft`, `active`, `completed`, `abandoned`, `superseded` |
| `miss_type` (migration `0029`) | `pressed_out`, `forward`, `behind`, `no_pull_under`, `not_recovered`, `missed_clean`, `missed_jerk` |

---

## Key Indexes

| Table | Index | Type | Purpose |
|-------|-------|------|---------|
| `knowledge_chunks` | `idx_chunks_embedding` | HNSW (cosine) | Vector similarity search |
| `knowledge_chunks` | `idx_chunks_topics` | GIN | Topic filtering in retrieval |
| `knowledge_chunks` | `knowledge_chunks_content_hash_key` | unique | SHA-256 dedup on re-ingestion (the duplicate `idx_chunks_hash` was dropped in migration 0013) |
| `knowledge_chunks` | `idx_chunks_embedding_model` | btree | Restrict ranking to one embedding space (RAG-M8) |
| `knowledge_chunks` | `idx_chunks_quarantined` | partial btree | The quarantined rows, for audits and re-runs (migration 0015) |
| `knowledge_chunks` | `idx_chunks_tsv` | GIN | Lexical leg of hybrid retrieval over the generated `tsv` column (`context_prefix` + `raw_content`; RAG-M1) |
| `exercises` | `idx_exercises_faults` | GIN | Fault-to-exercise lookup |
| `programming_principles` | `idx_principles_condition` | GIN | JSONB condition filtering |
| `programming_principles` | `idx_principles_duplicate_of` | partial btree | Rows marked as duplicates (migration 0016) |
| `program_templates` | `idx_templates_tags` | GIN | Tag-based template search |
| `athlete_maxes` | `idx_maxes_unique_current` | unique partial | One current max per athlete per exercise |
| `athlete_goals` | `idx_goals_active` | partial | Active goal lookup |
| `generated_programs` | `uq_programs_one_active` | unique partial | One active program per athlete, and its lookup (migration 0027; replaced the non-unique `idx_programs_active`) |
| `generated_programs` | `idx_programs_athlete_created` | btree | An athlete's programs, newest first (migration 0027) |
| `generation_log` | `idx_generation_log_program_session` | btree | `(program_id, week_number, day_number, id DESC)`: a program's attempts, and each session's newest (migration 0027) |
| `training_log_sets` | `idx_log_sets_misses` | partial btree | The missed sets alone, by exercise row and `miss_type`, including `reps` and `makes` (migration 0029) |
| `eval_runs` | `idx_eval_runs_kind_finished` | btree | The newest runs of each kind (migration 0030) |
| `llm_spend` | `idx_llm_spend_account_at` | btree | The budget check: one account's current month (migration 0031) |
| `llm_spend` | `idx_llm_spend_at`, `idx_llm_spend_program` | btree | Reports over a date range; the foreign key to a program (migration 0031) |

---

## Ad-hoc Snapshot Tables (not migrations)

None remain. One-off corpus operations used to leave hand-made backup tables in the dev database (`emb_backup_small_20260922` and `emb_snapshot_openai` — `text-embedding-3-small` vectors from before EMBED-1 — and `chunk_type_snapshot_20260920_haiku` / `_jev`, the label sets from the 2026-09-20 chunk-type relabel A/B); all four were dropped on 2026-10-12, so the database holds exactly the tables the Alembic chain creates. A future one-off backup should be listed here until it is dropped.
