"""training_log_sets — one row per logged set, with the kind of miss (FEAT-9).

A `training_log_exercises` row stays the unit everything downstream reads
(`feedback`, `phase_progression`, the re-dose): its `sets_completed`,
`reps_per_set`, `weight_kg` and `make_rate` are derived from these rows when the
athlete logs set by set (`oly-agent/web/set_log.py`). Without per-set rows the
exercise row is what the athlete typed, as before; nothing is backfilled.

- `reps` is what was attempted and `makes` how many were good, so a double with
  the second rep missed is 2 / 1. `makes` NULL means the athlete marked neither.
- `miss_type` mirrors `shared.schema_enums.MISS_TYPES`; it is optional, and only
  a set with a miss can carry one.
- `idx_log_sets_misses` holds the missed sets alone, keyed by exercise row, so
  counting an athlete's misses per lift and type (FEAT-25) reads it by itself:
  `… JOIN training_log_sets s ON s.log_exercise_id = tle.id AND s.makes < s.reps`.
  The UNIQUE constraint's index serves "the sets of this exercise, in order".

Revision ID: 0029_training_log_sets
Revises: 0028_generation_trace
Create Date: 2026-12-22
"""
from alembic import op

revision = "0029_training_log_sets"
down_revision = "0028_generation_trace"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TYPE miss_type AS ENUM (
            'pressed_out', 'forward', 'behind', 'no_pull_under', 'not_recovered',
            'missed_clean', 'missed_jerk'
        )
    """)
    op.execute("""
        CREATE TABLE training_log_sets (
            id               SERIAL PRIMARY KEY,
            log_exercise_id  INT NOT NULL REFERENCES training_log_exercises(id) ON DELETE CASCADE,
            set_number       INT NOT NULL CHECK (set_number >= 1),
            weight_kg        NUMERIC(6,1) NOT NULL CHECK (weight_kg >= 0),
            reps             INT NOT NULL CHECK (reps >= 1),
            makes            INT CHECK (makes BETWEEN 0 AND reps),
            miss_type        miss_type,
            created_at       TIMESTAMP DEFAULT NOW(),
            UNIQUE (log_exercise_id, set_number),
            CONSTRAINT miss_type_needs_a_miss
                CHECK (miss_type IS NULL OR (makes IS NOT NULL AND makes < reps))
        )
    """)
    op.execute("CREATE INDEX idx_log_sets_misses ON training_log_sets (log_exercise_id, miss_type) "
               "INCLUDE (reps, makes) WHERE makes < reps")


def downgrade():
    op.execute("DROP TABLE training_log_sets")
    op.execute("DROP TYPE miss_type")
