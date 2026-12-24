"""eval_runs — one row per finished eval run, for /admin/eval (FEAT-37).

Written by `eval.runs.record_run` when a harness finishes (run_eval,
judge_holdout check, model_baseline, program_judge, dosing_report). `config` is
what the run was asked to do and `metrics` what it found; the full reports stay
in the harnesses' own JSON files. No foreign keys: a run outlives the programs
it scored.

Revision ID: 0030_eval_runs
Revises: 0029_training_log_sets
Create Date: 2026-12-22
"""
from alembic import op

revision = "0030_eval_runs"
down_revision = "0029_training_log_sets"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE eval_runs (
            id           SERIAL PRIMARY KEY,
            kind         TEXT NOT NULL,
            started_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
            finished_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            config       JSONB NOT NULL DEFAULT '{}'::jsonb,
            metrics      JSONB NOT NULL DEFAULT '{}'::jsonb,
            git_sha      TEXT,
            models       TEXT[] NOT NULL DEFAULT '{}',
            cost_usd     NUMERIC(10, 4),
            notes        TEXT
        )
    """)
    op.execute("CREATE INDEX idx_eval_runs_kind_finished ON eval_runs (kind, finished_at DESC, id DESC)")


def downgrade():
    op.execute("DROP TABLE IF EXISTS eval_runs")
