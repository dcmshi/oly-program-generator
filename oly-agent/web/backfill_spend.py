# web/backfill_spend.py
"""Fill `llm_spend` from the attempts already in `generation_log` (FEAT-40).

One-off and free, so the usage pages don't start empty. From oly-agent/:

    PYTHONUTF8=1 uv run python -m web.backfill_spend            # show what it would add
    PYTHONUTF8=1 uv run python -m web.backfill_spend --apply

Each paid attempt becomes one row: role "generation", its logged cost,
`billed` false (the log doesn't say whether the cost was a bill). It is charged
to the athlete when they have a login, else to the coach who created them. The
rationale and embedding calls were never logged and stay missing.

Attempts from jobs the worker recorded itself are left out: only those older
than the first live row, minus one job's length, are read. A second run adds
nothing (`job_id` = "genlog:<generation_log id>").
"""

import argparse

from web.worker import JOB_TIMEOUT_SECONDS

_ATTEMPTS = """
    FROM generation_log gl
    JOIN generated_programs gp ON gp.id = gl.program_id
    JOIN athletes a ON a.id = gp.athlete_id
   WHERE gl.estimated_cost_usd > 0
     AND gl.created_at::timestamptz < COALESCE(
           (SELECT MIN(at) FROM llm_spend WHERE job_id IS NULL OR job_id NOT LIKE 'genlog:%%')
           - make_interval(secs => %(job_seconds)s), 'infinity')
     AND NOT EXISTS (SELECT 1 FROM llm_spend s WHERE s.job_id = 'genlog:' || gl.id)
"""

_SUMMARY = f"SELECT COUNT(*) AS rows, COALESCE(SUM(gl.estimated_cost_usd), 0) AS usd {_ATTEMPTS}"

_INSERT = f"""
    INSERT INTO llm_spend (at, account_id, athlete_id, program_id, job_id, role, model, provider,
                           input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens, usd, billed)
    SELECT gl.created_at::timestamptz,
           CASE WHEN a.username IS NOT NULL THEN a.id ELSE COALESCE(
               (SELECT ca.coach_id FROM coach_athletes ca
                 WHERE ca.athlete_id = a.id AND ca.origin = 'created' ORDER BY ca.created_at LIMIT 1), a.id) END,
           a.id, gp.id, 'genlog:' || gl.id, 'generation', gl.model,
           CASE WHEN gl.model LIKE '%%/%%' THEN 'openrouter' ELSE 'anthropic' END,
           COALESCE(gl.input_tokens, 0), COALESCE(gl.output_tokens, 0),
           COALESCE((gl.parsed_response->>'_cache_read_tokens')::int, 0),
           COALESCE((gl.parsed_response->>'_cache_creation_tokens')::int, 0),
           gl.estimated_cost_usd, FALSE
    {_ATTEMPTS}
"""


def backfill(conn, *, apply: bool) -> dict:
    """{"rows", "usd"} added, or that would be. Commits only with `apply`."""
    from shared.db import fetch_one
    params = {"job_seconds": JOB_TIMEOUT_SECONDS}
    found = fetch_one(conn, _SUMMARY, params) or {"rows": 0, "usd": 0}
    if apply:
        with conn.cursor() as cur:
            cur.execute(_INSERT, params)
        conn.commit()
    else:
        conn.rollback()
    return found


def main() -> None:
    from shared.config import Settings
    from shared.db import get_connection
    parser = argparse.ArgumentParser(description="Fill llm_spend from generation_log (FEAT-40).")
    parser.add_argument("--apply", action="store_true", help="write the rows (default: only count them)")
    args = parser.parse_args()
    conn = get_connection(Settings().database_url)
    try:
        found = backfill(conn, apply=args.apply)
    finally:
        conn.close()
    print(f"{'Added' if args.apply else 'Would add'} {found['rows']} row(s), ${float(found['usd']):.2f}"
          + ("" if args.apply else " — run again with --apply to write them"))


if __name__ == "__main__":
    main()
