"""Saved coach briefs (FEAT-21).

  * coach_presets: a named set of coach constraints, in the shape of
    `generation_params.coach` (`CoachConstraints.to_json`), that prefills the
    Generate form for any athlete. It belongs to the login (`account_id`), not
    to the athlete it was written on, and holds no `injuries`: those are the
    athlete's, and applying another athlete's would replace them.

Revision ID: 0032_coach_presets
Revises: 0031_llm_spend
Create Date: 2026-12-22
"""
from alembic import op

revision = "0032_coach_presets"
down_revision = "0031_llm_spend"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE coach_presets (
            id           SERIAL PRIMARY KEY,
            account_id   INTEGER NOT NULL REFERENCES athletes(id) ON DELETE CASCADE,
            name         TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 80),
            constraints  JSONB NOT NULL CHECK (jsonb_typeof(constraints) = 'object'),
            created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE (account_id, name)
        )
    """)


def downgrade():
    op.execute("DROP TABLE IF EXISTS coach_presets")
