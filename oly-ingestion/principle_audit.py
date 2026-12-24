#!/usr/bin/env python3
"""
Audit extracted principles for numbers the source never states (PRIN-AUDIT).

The command line over `processors/principle_audit.py`, which holds the rules
(what a claim is, when the text supports it), the source texts and the
end-of-ingest pass, and is re-exported here. `--apply` removes only unsupported
*recommendation* keys; a condition key is reported, never dropped (dropping one
would make a conditional rule unconditional).

Usage (from oly-ingestion/):
    PYTHONUTF8=1 uv run python principle_audit.py --report               # per-model summary, no writes
    PYTHONUTF8=1 uv run python principle_audit.py --report --source-id 808 --show
    PYTHONUTF8=1 uv run python principle_audit.py --report --fetch-web logs/prin_audit_web.json
    PYTHONUTF8=1 uv run python principle_audit.py --apply --fetch-web logs/prin_audit_web.json --backup logs/prin_audit_backup.json

Web sources: sections classified PRINCIPLE were never chunked, so chunk text
alone under-covers an article. `--fetch-web` re-fetches the flagged and
text-less articles (Catalyst live, Charniga from the Wayback Machine, the rest
generic) and judges them against the full page. A source with no text at all
is reported as unverifiable and never changed.
"""

import argparse
import logging
from pathlib import Path

from cli_mode import print_mode
from processors.principle_audit import (  # noqa: F401 — the library half (REFAC-16), re-exported
    COMPARISON_COND_KEYS,
    INGEST_BACKUP,
    NUMERIC_REC_KEYS,
    SOURCE_FILES,
    Claim,
    apply_changes,
    audit_principle,
    audit_source,
    claim_forms,
    evaluate,
    file_text,
    is_supported,
    load_source_texts,
    match_source_files,
    numeric_claims,
    principle_rows,
    resolve_source_files,
    resolve_source_ids,
    run_audit_pass,
    source_files,
    strip_unsupported,
    text_numbers,
)

from shared.jsonio import read_json, write_json_atomic

logger = logging.getLogger(__name__)


def fetch_web_article(url: str) -> tuple[str | None, bool]:
    """(article text, permanent) for a web source, through the same fetchers
    the ingest used (Catalyst selectors, Wayback for Charniga, generic WordPress
    for the rest). Text is None when the page can't be fetched; `permanent` is
    False when that was a transient failure (timeout, connection error) — the
    site itself may be unreachable."""
    import ingest_web as w
    if w.is_catalyst_url(url):
        article, permanent = w.fetch_article(url)
    elif w.CHARNIGA_DOMAIN in url:
        # Wayback resolves a year-only timestamp to the nearest capture
        article, permanent = w.fetch_charniga_snapshot(url, "2024")
    else:
        article, permanent = w.fetch_generic_article(url)
    return (article["text"], True) if article else (None, permanent)


def fetch_web_text(url: str) -> str | None:
    """The article text for a web source, or None when it can't be fetched."""
    return fetch_web_article(url)[0]


def add_web_texts(cur, texts: dict[int, str], source_ids: set[int], cache_path: Path) -> int:
    """Append the fetched article text for these web sources (cached on disk,
    so a re-run doesn't hit the sites again). Returns how many have text.

    "No text" (None) is cached only when the fetcher said the failure is
    permanent (404, robots disallow, too short to be an article). A transient
    failure — timeout, 5xx, a host marked down for this run, an exception — is
    not cached, so the next run tries again (BUG-21: it used to be cached as
    None forever, leaving that source unverifiable)."""
    cache = read_json(cache_path, default={})
    cur.execute("SELECT id, url FROM sources WHERE id = ANY(%s) AND url IS NOT NULL", (sorted(source_ids),))
    got = 0
    for sid, url in cur.fetchall():
        key = str(sid)
        if key not in cache:
            try:
                text, permanent = fetch_web_article(url)
            except Exception as e:                       # noqa: BLE001 — audit, keep going
                logger.warning(f"Fetch failed for source {sid} ({url}): {e}")
                text, permanent = None, False
            if text is None and not permanent:
                logger.warning(f"Transient fetch failure for source {sid} ({url}) — not cached, retried next run")
                continue
            cache[key] = text
            write_json_atomic(cache_path, cache)
        if cache[key]:
            texts[sid] = texts.get(sid, "") + "\n\n" + cache[key]
            got += 1
    return got


def main() -> None:
    import psycopg2
    from config import Settings

    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--report", action="store_true", help="summarise; write nothing")
    ap.add_argument("--apply", action="store_true", help="remove unsupported recommendation keys")
    ap.add_argument("--backup", type=Path, help="with --apply: JSON file for the pre-change recommendations")
    ap.add_argument("--source-id", type=int, action="append", help="limit to these sources (repeatable)")
    ap.add_argument("--show", action="store_true", help="list each unsupported claim")
    ap.add_argument("--fetch-web", type=Path, metavar="CACHE_JSON",
                    help="re-fetch flagged / text-less web articles (cached in this file) before judging them")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    import ingest_web
    ingest_web.configure_web_fetching()          # robots, throttle, page cache (WEB-POLITE)
    if args.apply == args.report:
        ap.error("pass exactly one of --report / --apply")
    if args.apply and not args.backup:
        ap.error("--apply needs --backup")
    print_mode(args.apply, "programming_principles.recommendation", how="--apply --backup FILE to write")

    settings = Settings()
    conn = psycopg2.connect(settings.database_url)
    cur = conn.cursor()
    texts = load_source_texts(cur, source_files(), args.source_id)

    rows = principle_rows(cur, args.source_id)

    stats, changes, flagged, lines = evaluate(rows, texts)
    if args.fetch_web:
        # Web sections classified PRINCIPLE were never chunked, so a web flag
        # may just be text the chunks don't hold — re-check against the article.
        cur.execute("SELECT id FROM sources WHERE source_type::text = 'website'")
        web = {r[0] for r in cur.fetchall()} & (flagged | {r[1] for r in rows if not texts.get(r[1], "").strip()})
        got = add_web_texts(cur, texts, web, args.fetch_web)
        logger.info(f"Fetched article text for {got} of {len(web)} flagged / text-less web sources")
        stats, changes, flagged, lines = evaluate(rows, texts)
    if args.show:
        print("\n".join(lines))

    print(f"\n{'model (last run) · source type':<44} {'princ':>6} {'unverif':>8} {'w/nums':>7} {'claims':>7} {'unsup':>6} {'rate':>6} {'princ w/ unsup':>15}")
    for model, s in sorted(stats.items(), key=lambda kv: -kv[1]["principles"]):
        rate = s["unsupported_claims"] / s["claims"] if s["claims"] else 0.0
        print(f"{model:<44} {s['principles']:>6} {s['unverifiable']:>8} {s['with_numbers']:>7} {s['claims']:>7} "
              f"{s['unsupported_claims']:>6} {rate:>6.1%} {s['principles_with_unsupported']:>15}")
    print(f"\nrecommendation rows that --apply would change: {len(changes)}")

    if args.apply and changes:
        write_json_atomic(args.backup, changes, indent=1)
        apply_changes(cur, changes)
        conn.commit()
        print(f"applied; backup of the previous values in {args.backup}")
    conn.close()


if __name__ == "__main__":
    main()
