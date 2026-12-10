"""source_population — the athlete population a source is written for (RAGX-7).

`sources.population` is 'female', 'youth', 'masters' or NULL (written for
everyone). A session search penalises a chunk whose source is written for a
population the athlete is not in (`POPULATION_SOURCE_MISMATCH_PENALTY`), so a
masters book stops filling a 25-year-old's session context. New sources get it
from their title at insert (`source_profiles.infer_source_population`); existing
rows are tagged by `oly-ingestion/tag_source_population.py --apply`.

Revision ID: 0025_source_population
Revises: 0024_coach_labels
Create Date: 2026-12-10
"""
from alembic import op

revision = "0025_source_population"
down_revision = "0024_coach_labels"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE sources ADD COLUMN population TEXT
            CHECK (population IN ('female', 'youth', 'masters'))
    """)


def downgrade():
    op.execute("ALTER TABLE sources DROP COLUMN population")
