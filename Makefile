# Makefile — common development tasks
#
# Works in Git Bash on Windows and bash/zsh on Unix.
# Requires: docker, uv
#
# Usage: make <target>
#   make up          start Postgres + PgBouncer + Redis
#   make web         run the FastAPI web server (port 8080)
#   make test        run all no-key/no-DB tests

# Set once — propagates to every recipe shell.
# Avoids the PYTHONUTF8=1 prefix on every invocation on Windows.
export PYTHONUTF8 := 1

.PHONY: help up down reset migrate sync backup restore web worker \
        test test-agent test-ingestion test-integration \
        lint typecheck typecheck-agent typecheck-ingestion check eval clean \
        css fonts \
        coverage coverage-agent coverage-ingestion

# ── Help ──────────────────────────────────────────────────────────────────────

help:
	@echo ""
	@echo "  Infrastructure"
	@echo "    make up               docker compose up -d (Postgres + PgBouncer + Redis)"
	@echo "    make down             docker compose down"
	@echo "    make reset            down -v, up, migrate (full wipe + rebuild)"
	@echo "    make migrate          alembic upgrade head"
	@echo "    make sync             uv sync for both subsystems"
	@echo "    make backup           pg_dump to backups/oly_programming_<date>.dump"
	@echo "    make restore FILE=backups/x.dump CONFIRM=yes   replace the database with a dump"
	@echo ""
	@echo "  Web (run 'make up' first)"
	@echo "    make web              uvicorn on :8080 (--reload)"
	@echo "    make worker           ARQ background worker"
	@echo ""
	@echo "  Tests (no DB or API keys needed)"
	@echo "    make test             run both test suites"
	@echo "    make test-agent       oly-agent unit + web router tests"
	@echo "    make test-ingestion   oly-ingestion unit tests"
	@echo "    make lint             ruff check (config in ruff.toml)"
	@echo "    make typecheck        ty check, both subsystems (run make sync first)"
	@echo "    make check            repo rules: sys.path, LLM client, test lists, tailwind.css"
	@echo "    make clean            delete Python / pytest / ruff caches and coverage files"
	@echo ""
	@echo "  Tests that need more"
	@echo "    make test-integration DB suites, paid APIs stubbed; DATABASE_URL must be a throwaway DB"
	@echo "    make eval             retrieval gate against baseline.json (corpus DB + OPENAI_API_KEY)"
	@echo ""
	@echo "  Frontend assets (output is committed — only rerun after changes)"
	@echo "    make css              compile web/static/tailwind.css (needs npm)"
	@echo "    make fonts            refetch the self-hosted woff2 files"
	@echo ""
	@echo "  Coverage"
	@echo "    make coverage         both suites under coverage, with the floors in coverage-floor.ini"
	@echo "    make coverage-agent"
	@echo "    make coverage-ingestion"
	@echo ""

# ── Infrastructure ────────────────────────────────────────────────────────────

up:
	docker compose -f oly-ingestion/docker-compose.yml up -d --wait

down:
	docker compose -f oly-ingestion/docker-compose.yml down

reset:
	docker compose -f oly-ingestion/docker-compose.yml down -v
	docker compose -f oly-ingestion/docker-compose.yml up -d --wait
	cd oly-agent && uv run alembic upgrade head

migrate:
	cd oly-agent && uv run alembic upgrade head

sync:
	cd oly-ingestion && uv sync --extra dev
	cd oly-agent && uv sync --extra dev --extra web

backup:
	uv run --no-project python tools/db_dump.py backup

# Replaces the database's contents: asks for both FILE and CONFIRM=yes.
FILE ?=
CONFIRM ?=
restore:
	uv run --no-project python tools/db_dump.py restore --file="$(FILE)" --confirm="$(CONFIRM)"

# ── Web───────────────────────────────────────────────────────────────────────

web:
	cd oly-agent && uv run uvicorn web.app:app --reload --port 8080

worker:
	cd oly-agent && uv run arq web.worker.WorkerSettings

# ── Tests (no DB or API keys) ─────────────────────────────────────────────────

AGENT_TESTS := \
	tests/test_validate.py \
	tests/test_phase_profiles.py \
	tests/test_dosing.py \
	tests/test_weight_resolver.py \
	tests/test_exercise_rows.py \
	tests/test_generate_utils.py \
	tests/test_assess.py \
	tests/test_plan.py \
	tests/test_redose.py \
	tests/test_units.py \
	tests/test_competition_day.py \
	tests/test_max_history.py \
	tests/test_coach_labels.py \
	tests/test_program_import.py \
	tests/test_audit_repair.py \
	tests/test_session_regen.py \
	tests/test_retrieve.py \
	tests/test_explain.py \
	tests/test_program_audit.py \
	tests/test_program_judge.py \
	tests/test_program_sql.py \
	tests/test_exercise_aliases.py \
	tests/test_orchestrator.py \
	tests/test_rationale_markers.py \
	tests/test_web_routers.py \
	tests/test_log_page.py \
	tests/test_set_log.py \
	tests/test_training_days.py \
	tests/test_web_ux.py \
	tests/test_web_queries.py \
	tests/test_schemas.py \
	tests/test_config.py \
	tests/test_formulas.py \
	tests/test_phase_progression.py \
	tests/test_log.py \
	tests/test_principle_matcher.py \
	tests/test_eval_harness.py \
	tests/test_judge_v2.py \
	tests/test_judge_holdout.py \
	tests/test_eval_runs.py \
	tests/test_model_baseline.py \
	tests/test_openrouter_prices.py \
	tests/test_coach.py \
	tests/test_import_program_csv.py \
	tests/test_import_program_md.py \
	tests/test_coach_web.py \
	tests/test_coach_roster.py \
	tests/test_coach_presets.py \
	tests/test_block_report.py \
	tests/test_excerpt.py \
	tests/test_checkpoint.py \
	tests/test_demographics.py \
	tests/test_feedback.py \
	tests/test_log_commands.py \
	tests/test_eval_cli.py \
	tests/test_complexes.py \
	tests/test_strength_curve.py \
	tests/test_lift_ratios.py \
	tests/test_volume_tables.py \
	tests/test_macrocycle.py \
	tests/test_macrocycle_properties.py \
	tests/test_dosing_properties.py \
	tests/test_units_properties.py \
	tests/test_prompt_structure.py \
	tests/test_concurrency.py \
	tests/test_web_wiring.py \
	tests/test_invariants_static.py \
	tests/test_tasks.py \
	tests/test_doctor.py \
	tests/test_tools.py \
	tests/test_web_adapt.py \
	tests/test_web_sessions.py \
	tests/test_web_jobs.py \
	tests/test_usage.py \
	tests/test_web_program_queries.py \
	tests/test_web_health_export.py \
	tests/test_account.py \
	tests/test_program_calendar.py \
	tests/test_plan_compare.py \
	tests/test_web_sql.py \
	tests/test_admin_trace.py \
	tests/test_clock_boundaries.py \
	tests/test_offline_eval.py \
	tests/test_eval_resume.py

INGESTION_TESTS := \
	tests/test_chunker.py \
	tests/test_classifier.py \
	tests/test_pdf_extractor.py \
	tests/test_spreads.py \
	tests/test_epub_extractor.py \
	tests/test_retag_chunks.py \
	tests/test_html_extractor.py \
	tests/test_parse_exercise.py \
	tests/test_pipeline_unit.py \
	tests/test_pipeline_ingest.py \
	tests/test_pipeline_cli.py \
	tests/test_section_loop.py \
	tests/test_structured_loader_unit.py \
	tests/test_structured_loader_rows.py \
	tests/test_source_population.py \
	tests/test_spend.py \
	tests/test_ingest_web.py \
	tests/test_template_model_compare.py \
	tests/test_ocr_model_compare.py \
	tests/test_section_processor.py \
	tests/test_rep_notation.py \
	tests/test_principle_audit.py \
	tests/test_llm_helpers.py \
	tests/test_backfill_context.py \
	tests/test_vector_loader_units.py \
	tests/test_page_text.py \
	tests/test_relabel_chunk_types.py \
	tests/test_mine_accessories.py \
	tests/test_reembed.py \
	tests/test_tokens.py \
	tests/test_jats_extractor.py \
	tests/test_progress.py \
	tests/test_ocr_quality.py \
	tests/test_contextualizer.py \
	tests/test_principle_schema.py \
	tests/test_schema_enums.py \
	tests/test_quarantine_chunks.py \
	tests/test_dedupe_principles.py \
	tests/test_ingestion_scripts.py \
	tests/test_model_compare_resume.py \
	tests/test_cli_mode.py \
	tests/test_jsonio.py \
	tests/test_stub_api.py

test: test-agent test-ingestion

# The only place the two tool versions are written (UTIL-15): CI and the
# pre-commit hooks run these targets. Pinned so a new release can't break CI
# with zero repo changes (INF-L7).
RUFF_VERSION := 0.15.22
TY_VERSION := 1.0.0

lint:
	uvx ruff@$(RUFF_VERSION) check .

# Config is [tool.ty] in each subsystem's pyproject.toml, checked against that
# subsystem's venv. CI sets TY_FLAGS for annotations on the pull request.
TY_FLAGS ?=

typecheck: typecheck-agent typecheck-ingestion

typecheck-agent:
	cd oly-agent && uvx ty@$(TY_VERSION) check --python .venv $(TY_FLAGS)

typecheck-ingestion:
	cd oly-ingestion && uvx ty@$(TY_VERSION) check --python .venv $(TY_FLAGS)

# The rules CLAUDE.md states in prose (tools/check_repo.py lists them).
check:
	uv run --no-project python tools/check_repo.py

# The suites that need Postgres, with the paid APIs replaced by a local stub
# (TEST-1). They write rows, so a database that holds a corpus is refused: point
# DATABASE_URL at a throwaway one, migrated to head.
DB_AGENT_TESTS := \
	tests/test_web_sql.py \
	tests/test_account.py \
	tests/test_lift_ratios.py \
	tests/test_exercise_aliases.py

DB_INGESTION_TESTS := \
	tests/test_structured_loader.py \
	tests/test_vector_loader.py \
	tests/test_pipeline.py \
	tests/test_retag_chunks.py

test-integration:
	cd oly-ingestion && INTEGRATION_DB=1 uv run pytest $(DB_INGESTION_TESTS) -q
	cd oly-agent && INTEGRATION_DB=1 uv run pytest $(DB_AGENT_TESTS) -q

eval:
	cd oly-agent && uv run python -m eval.run_eval

clean:
	uv run --no-project python tools/clean.py

test-agent:
	cd oly-agent && uv run pytest $(AGENT_TESTS) -q

test-ingestion:
	cd oly-ingestion && uv run pytest $(INGESTION_TESTS) -q

# ── Frontend assets ───────────────────────────────────────────────────────────
# tailwind.css, fonts.css and the woff2 files are committed, so neither target
# is needed to run, test, or deploy the app — only after changing templates
# (new utility classes) or the font families.

css:
	cd oly-agent/web/tailwind && npm install --silent && npm run build

fonts:
	cd oly-agent && uv run python web/tailwind/build_fonts.py

# ── Coverage ──────────────────────────────────────────────────────────────────

coverage: coverage-agent coverage-ingestion

coverage-agent:
	cd oly-agent && uv run coverage run -m pytest $(AGENT_TESTS) -q && uv run coverage report && uv run coverage report --rcfile=coverage-floor.ini

coverage-ingestion:
	cd oly-ingestion && uv run coverage run -m pytest $(INGESTION_TESTS) -q && uv run coverage report && uv run coverage report --rcfile=coverage-floor.ini
