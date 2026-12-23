"""Export the coach's pairwise grades (FEAT-6) to `eval/coach_labels.json` (AGENT-0c).

    cd oly-agent && PYTHONUTF8=1 uv run python -m eval.export_coach_labels [--out eval/coach_labels.json]

One entry per graded pair, keyed "A-B" (A < B): the overall preference and
the per-criterion choices (`coach_rubric.COACH_RUBRIC`), each "a" / "b" /
"tie", plus the note, the grader's account id, which side A was shown on and
what was compared (phase, weeks, model). A grade kept from a deleted account
has lost its programs: it is keyed "deleted-<grade id>". Read-only on the
database.
"""

import argparse
import json
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent

from coach_rubric import COACH_RUBRIC_KEYS

from shared.config import Settings
from shared.db import fetch_all, get_connection


def labels_json(rows: list[dict]) -> dict:
    out = {}
    for r in rows:
        crit = r.get("criteria") or {}
        if isinstance(crit, str):
            crit = json.loads(crit)
        pair = (r["program_a_id"], r["program_b_id"])
        out[f"deleted-{r['id']}" if None in pair else f"{pair[0]}-{pair[1]}"] = {
            "program_a_id": r["program_a_id"], "program_b_id": r["program_b_id"],
            "preferred": r["preferred"],
            "criteria": {k: crit.get(k, "tie") for k in COACH_RUBRIC_KEYS},
            "note": r.get("note"), "coach_account_id": r["coach_account_id"],
            "shown_a_left": r.get("shown_a_left"), "updated_at": str(r.get("updated_at")),
            "compared": r.get("compared"),
        }
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=_HERE / "coach_labels.json")
    args = ap.parse_args(argv)
    conn = get_connection(Settings().database_url)
    try:
        # a pair's last row wins its key: a present coach's over a deleted one's
        rows = fetch_all(conn, "SELECT * FROM coach_labels "
                               "ORDER BY program_a_id, program_b_id, coach_account_id NULLS FIRST, id")
    finally:
        conn.rollback()
        conn.close()
    data = labels_json(rows)
    args.out.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    print(f"{len(data)} graded pair(s) → {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
