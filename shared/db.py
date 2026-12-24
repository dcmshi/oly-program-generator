# shared/db.py
"""
Postgres connection helpers shared by the ingestion pipeline and agent.

`get_connection` opens a fresh connection (the caller commits and closes);
the web app uses asyncpg (`web/async_db.py`), not these helpers. The unused
psycopg2 pool and `connection()` context manager were removed (CLEAN-9).
"""

import logging
from collections.abc import Mapping
from datetime import date
from decimal import Decimal

import psycopg2
import psycopg2.extras

from shared.timeutil import today_in_tz

logger = logging.getLogger(__name__)


def plain_row(row: Mapping) -> dict:
    """`row` with every NUMERIC value as a float (REFAC-37).

    psycopg2 returns NUMERIC as Decimal, which `json.dumps` rejects and which
    raises when mixed with floats (BUG-11). Use this on rows that reach
    arithmetic or JSON. Not a connection-wide typecaster: that would also turn
    whole-number SUM()s into floats in the CLIs' output, change how `round`
    treats ties, and store numbers where athlete_snapshot has strings.
    """
    return {k: float(v) if isinstance(v, Decimal) else v for k, v in row.items()}


def get_connection(database_url: str):
    """Open a psycopg2 connection. Caller is responsible for closing."""
    conn = psycopg2.connect(database_url)
    conn.autocommit = False
    return conn


def fetch_one(conn, query: str, params=None) -> dict | None:
    """Execute a query and return a single row as a dict, or None."""
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(query, params)
        row = cur.fetchone()
        return dict(row) if row else None


def fetch_all(conn, query: str, params=None) -> list[dict]:
    """Execute a query and return all rows as a list of dicts."""
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(query, params)
        return [dict(row) for row in cur.fetchall()]


def athlete_today(conn, athlete_id: int) -> date:
    """Today in the athlete's timezone (`athletes.timezone`; UTC when unset)."""
    row = fetch_one(conn, "SELECT timezone FROM athletes WHERE id = %s", (athlete_id,))
    return today_in_tz(row["timezone"] if row else None)


def execute(conn, query: str, params=None) -> int:
    """Execute a DML statement. Returns rowcount."""
    with conn.cursor() as cur:
        cur.execute(query, params)
        return cur.rowcount


def execute_returning(conn, query: str, params=None):
    """Execute an INSERT ... RETURNING and return the first column of the first row."""
    with conn.cursor() as cur:
        cur.execute(query, params)
        row = cur.fetchone()
        return row[0] if row else None
