"""session_version — revocable web sessions (SEC-1).

The web session is a signed cookie, so nothing on the server could end one: a
logout cleared only that browser's copy, and a password change left every
other device signed in for the cookie's 14 days. A login now stores the
account's `athletes.session_version` in the cookie, a password change or a
logout raises it, and `web.auth` refuses a cookie below the stored value. A
cookie from before this migration carries none and reads as 0, the default, so
applying it signs nobody out.

Revision ID: 0026_session_version
Revises: 0025_source_population
Create Date: 2026-12-22
"""
from alembic import op

revision = "0026_session_version"
down_revision = "0025_source_population"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE athletes ADD COLUMN session_version INT NOT NULL DEFAULT 0")


def downgrade():
    op.execute("ALTER TABLE athletes DROP COLUMN session_version")
