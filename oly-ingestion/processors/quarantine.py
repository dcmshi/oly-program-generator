# processors/quarantine.py
"""
The Jev junk pass (JEV-1a) as a library: score chunks, plan the flags, write them.

`quarantine_chunks.py` is the CLI over this module (its docstring has the
background and the measurements); `section_processor.run_quarantine_pass` runs
`quarantine_source` at the end of every ingest. Importing this module configures
no logging and needs no SDK (REFAC-16).
"""

import logging

import psycopg2

from processors.jev_judge import ask_many
from shared.constants import JEV_CONCURRENCY, JUNK_PASSAGE_CHARS, JUNK_QUARANTINE_THRESHOLD

logger = logging.getLogger(__name__)

PASSAGE_CHARS = JUNK_PASSAGE_CHARS
REASON = "jev_junk"
JUNK_INSTRUCTIONS = (
    "Is this passage NOT usable coaching content — e.g. a table of contents, index or reference list, "
    "a title/copyright page, a bare list of URLs or figure captions, navigation boilerplate, or otherwise "
    "fragments with no instructional meaning?"
)


def score_chunks(passages: dict[int, str], concurrency: int = JEV_CONCURRENCY) -> dict[int, float]:
    """{id: passage} → {id: P(junk)}; a failed call is logged and left out."""
    from typesafe_sdk import Noul

    replies = ask_many({cid: {"passage": text} for cid, text in passages.items()},
                       {"junk": Noul(instructions=JUNK_INSTRUCTIONS)}, concurrency=concurrency, role="jev_junk")
    return {cid: float(r.nouls["junk"].noul) for cid, r in replies.items()}


def plan(probabilities: dict[int, float], current: dict[int, bool], threshold: float) -> tuple[list[int], list[int]]:
    """(ids to quarantine, ids to release) so the table matches `probability >= threshold`."""
    quarantine = [cid for cid, p in probabilities.items() if p >= threshold and not current.get(cid, False)]
    release = [cid for cid, p in probabilities.items() if p < threshold and current.get(cid, False)]
    return quarantine, release


def apply_plan(cur, probabilities: dict[int, float], to_q: list[int], to_r: list[int]) -> None:
    """Write a `plan`: store the fresh probabilities, quarantine `to_q`, release
    `to_r`. The caller commits."""
    if probabilities:
        cur.executemany("UPDATE knowledge_chunks SET junk_probability = %s WHERE id = %s",
                        [(p, cid) for cid, p in probabilities.items()])
    if to_q:
        cur.execute("UPDATE knowledge_chunks SET quarantined = TRUE, quarantine_reason = %s WHERE id = ANY(%s)", (REASON, to_q))
    if to_r:
        cur.execute("UPDATE knowledge_chunks SET quarantined = FALSE, quarantine_reason = NULL WHERE id = ANY(%s)", (to_r,))


def quarantine_source(source_id: int, settings, threshold: float = JUNK_QUARANTINE_THRESHOLD) -> int:
    """Score one source's chunks with Jev and quarantine those at/above the
    threshold — what every ingest runs at its end. Returns the number quarantined."""
    conn = psycopg2.connect(settings.database_url)
    try:
        cur = conn.cursor()
        cur.execute("SELECT id, left(raw_content, %s), quarantined FROM knowledge_chunks WHERE source_id = %s ORDER BY id",
                    (PASSAGE_CHARS, source_id))
        rows = cur.fetchall()
        if not rows:
            return 0
        probabilities = score_chunks({r[0]: r[1] for r in rows})
        to_q, to_r = plan(probabilities, {r[0]: bool(r[2]) for r in rows}, threshold)
        apply_plan(cur, probabilities, to_q, to_r)
        conn.commit()
        logger.info(f"Quarantine pass: source {source_id}: {len(rows)} chunks scored, {len(to_q)} quarantined, {len(to_r)} released")
        return len(to_q)
    finally:
        conn.close()
