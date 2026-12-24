"""Indexes that match the program and generation-log queries (PERF-14, PERF-21, BUG-45).

- `generation_log`: every reader filters on program_id and most then want one
  session, or the sessions in (week, day) order with the newest row first. One
  composite index replaces both old ones: (week_number, day_number) had no
  program_id and was never scanned, and the planner kept choosing the bare
  (program_id) index over the composite while it existed.
- `generated_programs`: an athlete's programs are listed newest first, so
  (athlete_id, created_at DESC) replaces the bare (athlete_id) index. The
  status index went: five values over a table always filtered by athlete.
- One active program per athlete is now a constraint. Activation already locks
  the athlete's row (`shared.program_sql.LOCK_ATHLETE`); the unique index stops
  any other writer. The upgrade fails, naming the athlete, if one already has
  two active programs: supersede one, then run it again.

Revision ID: 0027_program_indexes
Revises: 0026_session_version
Create Date: 2026-12-22
"""
from alembic import op

revision = "0027_program_indexes"
down_revision = "0026_session_version"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("CREATE INDEX idx_generation_log_program_session "
               "ON generation_log (program_id, week_number, day_number, id DESC)")
    op.execute("DROP INDEX IF EXISTS idx_generation_log_session")
    op.execute("DROP INDEX IF EXISTS idx_generation_log_program")

    op.execute("CREATE INDEX idx_programs_athlete_created ON generated_programs (athlete_id, created_at DESC)")
    op.execute("DROP INDEX IF EXISTS idx_programs_athlete")
    op.execute("DROP INDEX IF EXISTS idx_programs_status")

    op.execute("CREATE UNIQUE INDEX uq_programs_one_active ON generated_programs (athlete_id) "
               "WHERE status = 'active'")
    op.execute("DROP INDEX IF EXISTS idx_programs_active")      # same rows, not unique


def downgrade():
    op.execute("CREATE INDEX idx_programs_active ON generated_programs (athlete_id, status) WHERE status = 'active'")
    op.execute("DROP INDEX uq_programs_one_active")

    op.execute("CREATE INDEX idx_programs_status ON generated_programs (status)")
    op.execute("CREATE INDEX idx_programs_athlete ON generated_programs (athlete_id)")
    op.execute("DROP INDEX idx_programs_athlete_created")

    op.execute("CREATE INDEX idx_generation_log_program ON generation_log (program_id)")
    op.execute("CREATE INDEX idx_generation_log_session ON generation_log (week_number, day_number)")
    op.execute("DROP INDEX idx_generation_log_program_session")
