"""llm_spend — what each account's paid jobs cost, and its monthly budget (FEAT-40).

- `llm_spend`: one row per finished worker job, role and model, written from the
  spend ledger (`shared/spend.py`, COST-2) when the job ends. `account_id` is the
  login that started the job, whose budget it counts against; `athlete_id` is who
  it was for. Every reference is ON DELETE SET NULL: deleting a draft or an
  athlete must not give the money back. `billed` is true when every call in the
  row carried the provider's bill, false when any was priced from a rate table.
- `athletes.monthly_budget_usd`: NULL = no cap, 0 = nothing may start. The
  per-program cap stays `cost_limit_usd`.

Reports by day, role or model all read a date range, so `(at)` serves them; the
budget check reads one account's current month.

Revision ID: 0031_llm_spend
Revises: 0030_eval_runs
Create Date: 2026-12-22
"""
from alembic import op

revision = "0031_llm_spend"
down_revision = "0030_eval_runs"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE llm_spend (
            id                     SERIAL PRIMARY KEY,
            at                     TIMESTAMPTZ NOT NULL DEFAULT now(),
            account_id             INTEGER REFERENCES athletes(id) ON DELETE SET NULL,
            athlete_id             INTEGER REFERENCES athletes(id) ON DELETE SET NULL,
            program_id             INTEGER REFERENCES generated_programs(id) ON DELETE SET NULL,
            job_id                 TEXT,
            role                   TEXT NOT NULL,
            model                  TEXT NOT NULL,
            provider               TEXT,
            calls                  INTEGER NOT NULL DEFAULT 1,
            input_tokens           INTEGER NOT NULL DEFAULT 0,
            output_tokens          INTEGER NOT NULL DEFAULT 0,
            cache_read_tokens      INTEGER NOT NULL DEFAULT 0,
            cache_creation_tokens  INTEGER NOT NULL DEFAULT 0,
            usd                    NUMERIC(12,6) NOT NULL CHECK (usd >= 0),
            billed                 BOOLEAN NOT NULL DEFAULT FALSE
        )
    """)
    op.execute("CREATE INDEX idx_llm_spend_account_at ON llm_spend (account_id, at)")
    op.execute("CREATE INDEX idx_llm_spend_at ON llm_spend (at)")
    op.execute("CREATE INDEX idx_llm_spend_program ON llm_spend (program_id)")
    op.execute("ALTER TABLE athletes ADD COLUMN monthly_budget_usd NUMERIC(8,2) DEFAULT NULL "
               "CHECK (monthly_budget_usd >= 0)")


def downgrade():
    op.execute("ALTER TABLE athletes DROP COLUMN IF EXISTS monthly_budget_usd")
    op.execute("DROP TABLE IF EXISTS llm_spend")
