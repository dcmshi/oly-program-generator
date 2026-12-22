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

.PHONY: help up down reset migrate sync web worker \
        test test-agent test-ingestion lint typecheck \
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
	@echo ""
	@echo "  Frontend assets (output is committed — only rerun after changes)"
	@echo "    make css              compile web/static/tailwind.css (needs npm)"
	@echo "    make fonts            refetch the self-hosted woff2 files"
	@echo ""
	@echo "  Coverage"
	@echo "    make coverage         coverage for both subsystems"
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

# ── Web ───────────────────────────────────────────────────────────────────────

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
	tests/test_generate_utils.py \
	tests/test_assess.py \
	tests/test_plan.py \
	tests/test_redose.py \
	tests/test_units.py \
	tests/test_competition_day.py \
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
	tests/test_web_routers.py \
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
	tests/test_model_baseline.py \
	tests/test_openrouter_prices.py \
	tests/test_coach.py \
	tests/test_import_program_csv.py \
	tests/test_import_program_md.py \
	tests/test_coach_web.py \
	tests/test_excerpt.py \
	tests/test_checkpoint.py \
	tests/test_demographics.py \
	tests/test_feedback.py \
	tests/test_log_commands.py \
	tests/test_eval_cli.py \
	tests/test_complexes.py \
	tests/test_strength_curve.py \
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
	tests/test_doctor.py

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
	tests/test_jsonio.py

test: test-agent test-ingestion

# Pinned so a new ruff release can't break CI with zero repo changes (INF-L7)
RUFF_VERSION := 0.15.22

lint:
	uvx ruff@$(RUFF_VERSION) check .

# Pinned like ruff; keep in sync with the CI ty steps. Config is [tool.ty] in each
# subsystem's pyproject.toml, checked against that subsystem's venv.
TY_VERSION := 1.0.0

typecheck:
	cd oly-agent && uvx ty@$(TY_VERSION) check --python .venv
	cd oly-ingestion && uvx ty@$(TY_VERSION) check --python .venv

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
	cd oly-agent && python web/tailwind/build_fonts.py

# ── Coverage ──────────────────────────────────────────────────────────────────

coverage: coverage-agent coverage-ingestion

coverage-agent:
	cd oly-agent && uv run coverage run -m pytest $(AGENT_TESTS) -q && uv run coverage report

coverage-ingestion:
	cd oly-ingestion && uv run coverage run -m pytest $(INGESTION_TESTS) -q && uv run coverage report
