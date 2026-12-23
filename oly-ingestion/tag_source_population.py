#!/usr/bin/env python3
"""
Tag existing sources with the athlete population they are written for (RAGX-7).

`sources.population` (migration 0025) is set from the title at insert
(`source_profiles.infer_source_population`); this script backfills the rows
that predate it and re-applies the patterns after they change. A session
search penalises a chunk whose source population the athlete is not in
(`POPULATION_SOURCE_MISMATCH_PENALTY`).

Usage:
    uv run python tag_source_population.py           # dry run: list the changes
    uv run python tag_source_population.py --apply   # write them

Every row whose inferred value differs from the stored one is changed,
including a hand-set value the patterns don't produce: fix the patterns, not
the row.
"""
import argparse
import sys
from pathlib import Path

import psycopg2

sys.path.insert(0, str(Path(__file__).parent))
from cli_mode import print_mode
from config import Settings
from processors.source_profiles import infer_source_population


def changes(rows: list[tuple[int, str, str | None]]) -> list[tuple[int, str, str | None, str | None]]:
    """(id, title, stored, inferred) for every source whose tag would change."""
    out = []
    for sid, title, stored in rows:
        inferred = infer_source_population(title)
        if inferred != stored:
            out.append((sid, title, stored, inferred))
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")
    args = parser.parse_args(argv)
    print_mode(args.apply, "sources.population", how="--apply to write")
    conn = psycopg2.connect(Settings().database_url)
    try:
        cur = conn.cursor()
        cur.execute("SELECT id, title, population FROM sources ORDER BY id")
        todo = changes(cur.fetchall())
        for sid, title, stored, inferred in todo:
            print(f"{sid:>5}  {stored or '-':>7} → {inferred or '-':<7}  {title[:90]}")
        if args.apply and todo:
            cur.executemany("UPDATE sources SET population = %s WHERE id = %s",
                            [(inferred, sid) for sid, _t, _s, inferred in todo])
            conn.commit()
        print(f"{len(todo)} source(s) {'updated' if args.apply else 'would change (dry run; --apply to write)'}")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
