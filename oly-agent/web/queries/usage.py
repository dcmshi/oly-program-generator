# web/queries/usage.py
"""Spend and monthly budgets (FEAT-40, migration 0031).

An account is a login. Its spend is every `llm_spend` row it started, for
itself or for an athlete it coaches, and its budget month is the calendar month
in its own timezone.
"""

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from web.async_db import async_execute_returning, async_fetch_all, async_fetch_one

from shared.timeutil import today_in_tz

_SUMS = "COALESCE(SUM(usd), 0) AS usd, COALESCE(SUM(calls), 0) AS calls"
_TOKENS = ("COALESCE(SUM(input_tokens + cache_read_tokens + cache_creation_tokens), 0) AS tokens_in, "
           "COALESCE(SUM(output_tokens), 0) AS tokens_out")


def _zone(tz_name: str | None):
    """`today_in_tz`'s rule: UTC for a missing or unknown zone."""
    try:
        return ZoneInfo(tz_name) if tz_name else UTC
    except (ZoneInfoNotFoundError, ValueError):
        return UTC


def _month_before(first: date, months: int) -> date:
    years, month = divmod(first.year * 12 + first.month - 1 - months, 12)
    return date(years, month + 1, 1)


def month_start(tz_name: str | None, months_back: int = 0) -> datetime:
    """The instant the account's current month (or an earlier one) began."""
    first = _month_before(today_in_tz(tz_name).replace(day=1), months_back)
    return datetime(first.year, first.month, 1, tzinfo=_zone(tz_name))


async def get_budget(conn, account_id: int) -> dict | None:
    """{"monthly_budget_usd", "timezone"}; a budget of None is no cap."""
    return await async_fetch_one(
        conn, "SELECT monthly_budget_usd, timezone FROM athletes WHERE id = $1", account_id)


async def spent_since(conn, account_id: int, since: datetime) -> float:
    row = await async_fetch_one(
        conn, "SELECT COALESCE(SUM(usd), 0) AS usd FROM llm_spend WHERE account_id = $1 AND at >= $2",
        account_id, since)
    return float(row["usd"]) if row else 0.0


async def spend_by_program(conn, account_id: int, since: datetime) -> list[dict]:
    """One row per program (one per athlete for spend with no program left)."""
    return await async_fetch_all(conn, f"""
        SELECT s.program_id, s.athlete_id, a.name AS athlete_name, g.phase, g.status,
               {_SUMS}, MAX(s.at) AS last_at
          FROM llm_spend s
          LEFT JOIN athletes a ON a.id = s.athlete_id
          LEFT JOIN generated_programs g ON g.id = s.program_id
         WHERE s.account_id = $1 AND s.at >= $2
         GROUP BY s.program_id, s.athlete_id, a.name, g.phase, g.status
         ORDER BY MAX(s.at) DESC
    """, account_id, since)


async def spend_by_role(conn, account_id: int, since: datetime) -> list[dict]:
    return await async_fetch_all(conn, f"""
        SELECT role, {_SUMS}, {_TOKENS} FROM llm_spend
         WHERE account_id = $1 AND at >= $2 GROUP BY role ORDER BY SUM(usd) DESC, role
    """, account_id, since)


async def spend_by_month(conn, account_id: int, tz_name: str | None, months: int = 12) -> list[dict]:
    """The last `months` months, newest first, months without spend included."""
    zone = getattr(_zone(tz_name), "key", "UTC")
    rows = await async_fetch_all(conn, f"""
        SELECT to_char(at AT TIME ZONE $3::text, 'YYYY-MM') AS month, {_SUMS} FROM llm_spend
         WHERE account_id = $1 AND at >= $2 GROUP BY 1
    """, account_id, month_start(tz_name, months - 1), zone)
    found = {r["month"]: r for r in rows}
    first = today_in_tz(tz_name).replace(day=1)
    out = []
    for back in range(months):
        month = _month_before(first, back)
        row = found.get(f"{month:%Y-%m}")
        out.append({"month": month, "usd": float(row["usd"]) if row else 0.0, "calls": row["calls"] if row else 0})
    return out


# ── Admin: every account ─────────────────────────────────────────────────────

async def spend_by_day(conn, since: datetime) -> list[dict]:
    """UTC days with any spend, newest first."""
    return await async_fetch_all(conn, f"""
        SELECT (at AT TIME ZONE 'UTC')::date AS day, {_SUMS}, COUNT(DISTINCT account_id) AS accounts
          FROM llm_spend WHERE at >= $1 GROUP BY 1 ORDER BY 1 DESC
    """, since)


async def spend_by_role_and_model(conn, since: datetime) -> list[dict]:
    return await async_fetch_all(conn, f"""
        SELECT role, model, provider, {_SUMS}, {_TOKENS}, BOOL_AND(billed) AS billed
          FROM llm_spend WHERE at >= $1 GROUP BY role, model, provider ORDER BY SUM(usd) DESC, role, model
    """, since)


async def list_accounts(conn) -> list[dict]:
    """Every login with its budget and what it spent in its own current month."""
    accounts = await async_fetch_all(conn, """
        SELECT id, name, username, is_admin, timezone, monthly_budget_usd
          FROM athletes WHERE username IS NOT NULL ORDER BY lower(name), id
    """)
    spent = await async_fetch_all(conn, """
        SELECT m.id, SUM(s.usd) AS usd
          FROM unnest($1::int[], $2::timestamptz[]) AS m(id, since)
          JOIN llm_spend s ON s.account_id = m.id AND s.at >= m.since
         GROUP BY m.id
    """, [a["id"] for a in accounts], [month_start(a["timezone"]) for a in accounts])
    by_id = {r["id"]: float(r["usd"]) for r in spent}
    return [{**a, "spent": by_id.get(a["id"], 0.0)} for a in accounts]


async def set_budget(conn, account_id: int, budget_usd: float | None) -> bool:
    """False when there is no such login."""
    return await async_execute_returning(conn, """
        UPDATE athletes SET monthly_budget_usd = $2::numeric WHERE id = $1 AND username IS NOT NULL RETURNING id
    """, account_id, budget_usd) is not None
