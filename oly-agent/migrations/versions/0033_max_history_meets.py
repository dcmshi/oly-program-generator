"""Max history and meet results (FEAT-12, FEAT-13).

- `athlete_max_history`: every value a max has had. `athlete_maxes` keeps only
  the current row per lift, so there was nothing to draw a timeline from. The
  web layer appends in `queries.program._write_athlete_max`, the one writer of
  `athlete_maxes`; one row per lift, day and source (a correction on the same
  day replaces the value). `source` ∈ manual (typed in the maxes or setup form),
  max_test (promoted from a logged max attempt), meet, estimated.
- `competition_results`: one row per athlete and meet date: six attempts (kg +
  made; both NULL = not taken), and the best lifts and total as generated
  columns, so they can't disagree with the attempts. The goal's targets are
  copied in (`target_*`) because the goal row is edited in place for the next
  meet.

The upgrade seeds the history with one row per existing max, dated as the max
is, so the charts have a first point. The downgrade drops both tables and
leaves `athlete_maxes` alone; history recorded since is lost with them.

Revision ID: 0033_max_history_meets
Revises: 0032_coach_presets
Create Date: 2026-12-22
"""
from alembic import op

revision = "0033_max_history_meets"
down_revision = "0032_coach_presets"
branch_labels = None
depends_on = None

LIFTS = ("snatch", "cj")


def _attempt_columns() -> str:
    return ",\n".join(
        f"            {lift}_{n}_kg NUMERIC(5,1) CHECK ({lift}_{n}_kg > 0),\n"
        f"            {lift}_{n}_made BOOLEAN,\n"
        f"            CHECK (({lift}_{n}_kg IS NULL) = ({lift}_{n}_made IS NULL))"
        for lift in LIFTS for n in (1, 2, 3))


def _best(lift: str) -> str:
    """The heaviest made attempt; NULL when none was made (GREATEST skips NULLs)."""
    return "GREATEST(" + ", ".join(f"CASE WHEN {lift}_{n}_made THEN {lift}_{n}_kg END" for n in (1, 2, 3)) + ")"


def upgrade():
    op.execute("""
        CREATE TABLE athlete_max_history (
            id          SERIAL PRIMARY KEY,
            athlete_id  INT NOT NULL REFERENCES athletes(id) ON DELETE CASCADE,
            exercise_id INT NOT NULL REFERENCES exercises(id),
            weight_kg   NUMERIC(6,1) NOT NULL CHECK (weight_kg > 0),
            set_on      DATE NOT NULL,
            source      TEXT NOT NULL CHECK (source IN ('manual', 'max_test', 'meet', 'estimated')),
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE (athlete_id, exercise_id, set_on, source)
        )
    """)
    op.execute("""
        INSERT INTO athlete_max_history (athlete_id, exercise_id, weight_kg, set_on, source)
        SELECT athlete_id, exercise_id, weight_kg, date_achieved,
               CASE WHEN is_competition_result THEN 'meet'
                    WHEN max_type = 'estimated' OR notes ILIKE 'estimated%' THEN 'estimated'
                    WHEN notes ILIKE 'auto-promoted from max test%' THEN 'max_test'
                    ELSE 'manual' END
        FROM athlete_maxes
        WHERE weight_kg > 0
        ORDER BY (max_type = 'current') DESC, id
        ON CONFLICT DO NOTHING
    """)
    op.execute(f"""
        CREATE TABLE competition_results (
            id               SERIAL PRIMARY KEY,
            athlete_id       INT NOT NULL REFERENCES athletes(id) ON DELETE CASCADE,
            meet_date        DATE NOT NULL,
            name             VARCHAR(200) NOT NULL,
            bodyweight_kg    NUMERIC(5,1),
            weight_class     VARCHAR(20),
{_attempt_columns()},
            best_snatch_kg   NUMERIC(5,1) GENERATED ALWAYS AS ({_best('snatch')}) STORED,
            best_cj_kg       NUMERIC(5,1) GENERATED ALWAYS AS ({_best('cj')}) STORED,
            total_kg         NUMERIC(6,1) GENERATED ALWAYS AS ({_best('snatch')} + {_best('cj')}) STORED,
            target_snatch_kg NUMERIC(6,1),
            target_cj_kg     NUMERIC(6,1),
            target_total_kg  NUMERIC(6,1),
            notes            TEXT,
            created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE (athlete_id, meet_date)
        )
    """)


def downgrade():
    op.execute("DROP TABLE IF EXISTS competition_results")
    op.execute("DROP TABLE IF EXISTS athlete_max_history")
