"""generation_trace — what the trace viewer needs of each LLM attempt (FEAT-36).

Three nullable columns on `generation_log`; rows written before this migration
keep NULL, which the viewer shows as "not recorded":

- `stage`: which part of the pipeline asked for the attempt — `generate` (a new
  or resumed program), `repair` (the audit's repair round, GEN-2) or
  `regenerate` (one session replaced on request, FEAT-1). Only these write rows
  here. ASSESS / PLAN / RETRIEVE / the audit call no model, and EXPLAIN has no
  week or day (both NOT NULL), so those timings are in
  `generated_programs.generation_params.trace` (`run_trace.py`).
- `duration_ms`: wall time of the LLM call, its own retries and waits included.
- `provider`: the OpenRouter provider that served it; NULL on the first-party API
  and for a call that failed without a reply.

The pipeline writes all three on every attempt, so apply this before the worker
restarts on the new code.

Revision ID: 0028_generation_trace
Revises: 0027_program_indexes
Create Date: 2026-12-22
"""
from alembic import op

revision = "0028_generation_trace"
down_revision = "0027_program_indexes"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE generation_log
            ADD COLUMN stage TEXT CHECK (stage IN ('generate', 'repair', 'regenerate')),
            ADD COLUMN duration_ms INT,
            ADD COLUMN provider TEXT
    """)


def downgrade():
    op.execute("""
        ALTER TABLE generation_log
            DROP COLUMN stage,
            DROP COLUMN duration_ms,
            DROP COLUMN provider
    """)
