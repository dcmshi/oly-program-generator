"""coach_labels — a coach's pairwise grade of two programs (FEAT-6, AGENT-0c).

One row per (coach account, pair): which program is better on each rubric
criterion (`coach_rubric.COACH_RUBRIC`) and overall, plus a note. The pair is
stored in id order (program_a_id < program_b_id) whatever side the page showed
each on, so a re-grade of the same pair updates the row. These are the labels
AGENT-0c's gates and any LLM reviewer are measured against
(`eval/export_coach_labels.py`).

Revision ID: 0024_coach_labels
Revises: 0023_seed_accessories
Create Date: 2026-12-08
"""
from alembic import op

revision = "0024_coach_labels"
down_revision = "0023_seed_accessories"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE coach_labels (
            id                SERIAL PRIMARY KEY,
            coach_account_id  INTEGER NOT NULL REFERENCES athletes(id) ON DELETE CASCADE,
            program_a_id      INTEGER NOT NULL REFERENCES generated_programs(id) ON DELETE CASCADE,
            program_b_id      INTEGER NOT NULL REFERENCES generated_programs(id) ON DELETE CASCADE,
            preferred         TEXT NOT NULL CHECK (preferred IN ('a', 'b', 'tie')),
            criteria          JSONB NOT NULL DEFAULT '{}'::jsonb,
            note              TEXT,
            shown_a_left      BOOLEAN,
            created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
            CHECK (program_a_id < program_b_id),
            UNIQUE (coach_account_id, program_a_id, program_b_id)
        )
    """)
    op.execute("CREATE INDEX idx_coach_labels_programs ON coach_labels (program_a_id, program_b_id)")


def downgrade():
    op.execute("DROP TABLE IF EXISTS coach_labels")
