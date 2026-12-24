# tests/test_lift_ratios.py
"""shared/lift_ratios.py: every range cited, and one table behind all three readers."""

import asyncio
import re

import pytest
from session_prompt import _ratios_section
from web.emphasis import suggest_emphasis
from web.queries.dashboard import get_lift_ratios

from shared.lift_ratios import LIFT_RATIOS, evaluate_ratios

_NAMES = {"snatch": "Snatch", "clean_and_jerk": "Clean & Jerk", "back_squat": "Back Squat", "front_squat": "Front Squat"}
BALANCED = {"snatch": 80.0, "clean_and_jerk": 100.0, "back_squat": 130.0, "front_squat": 113.0}


def _dashboard(maxes):
    rows = [{"exercise_name": _NAMES[k], "weight_kg": v} for k, v in maxes.items()]
    return asyncio.run(get_lift_ratios(None, 1, rows))


def _verdict(key, value):
    ratio = next(r for r in LIFT_RATIOS if r.key == key)
    return evaluate_ratios({ratio.numerator: value * 100, ratio.denominator: 100.0})[0].verdict


@pytest.mark.parametrize("ratio", LIFT_RATIOS, ids=lambda r: r.key)
def test_every_row_is_cited_and_ordered(ratio):
    assert ratio.sources
    for c in ratio.sources:
        assert c.author and c.title and c.chunk_id > 0 and 0 < len(c.quote.split()) <= 25
    bounds = [b for b in (ratio.clear_low, ratio.low, ratio.high, ratio.clear_high) if b is not None]
    assert bounds == sorted(set(bounds))
    for bound, reading in ((ratio.clear_low, ratio.low_means), (ratio.clear_high, ratio.high_means)):
        assert (bound is None) == (reading is None)         # advice only past a sourced second threshold
        for part in (reading or "").split("; ") if reading else []:
            assert part.split(":")[0] in {c.author for c in ratio.sources}, part


@pytest.mark.parametrize(("key", "value", "verdict"), [
    ("snatch_cj", 0.74, "low"), ("snatch_cj", 0.75, "below"), ("snatch_cj", 0.78, "ok"), ("snatch_cj", 0.83, "ok"),
    ("snatch_cj", 0.85, "above"), ("snatch_cj", 0.86, "high"),
    ("snatch_back_squat", 0.57, "low"), ("snatch_back_squat", 0.62, "ok"), ("snatch_back_squat", 0.71, "high"),
    ("front_squat_cj", 1.04, "low"), ("front_squat_cj", 1.06, "below"), ("front_squat_cj", 1.40, "above"),
    ("back_squat_cj", 1.19, "low"), ("back_squat_cj", 1.20, "below"), ("back_squat_cj", 1.41, "high"),
])
def test_verdicts(key, value, verdict):
    assert _verdict(key, value) == verdict


@pytest.mark.parametrize("maxes", [
    BALANCED,
    {**BALANCED, "snatch": 72.0},
    {**BALANCED, "snatch": 90.0, "back_squat": 118.0, "front_squat": 103.0},
    {**BALANCED, "back_squat": 150.0, "front_squat": 125.0},
])
def test_the_three_readers_agree(maxes):
    results = evaluate_ratios(maxes)
    panel = _dashboard(maxes)
    assert [(p["key"], p["value"], p["target_low"], p["target_high"], p["status"], p["message"]) for p in panel] == [
        (r.ratio.key, r.value, r.ratio.low, r.ratio.high, r.verdict, r.message) for r in results]
    lines = _ratios_section(maxes).splitlines()[1:]
    assert len(lines) == len(results) == len(LIFT_RATIOS)
    for line, r in zip(lines, results, strict=True):
        assert line.startswith(f"  {r.ratio.label}: {r.value:.0%} (typical {r.ratio.low:.0%}–{r.ratio.high:.0%})")
        assert (r.message in line) == (r.verdict in ("low", "high"))
    lifts = results[0].verdict
    suggestion = suggest_emphasis(panel)
    assert (suggestion and suggestion["emphasis"]) == {"low": "snatch_biased", "high": "cj_biased"}.get(lifts)


def test_the_prompt_leaves_estimated_maxes_out():
    """An estimated back squat is 1.30 x the C&J by construction, so it proves nothing."""
    text = _ratios_section(BALANCED, recorded={"snatch": 80.0, "clean_and_jerk": 100.0})
    assert "Snatch / C&J" in text and "Squat" not in text
    assert _ratios_section(BALANCED, recorded={"snatch": 80.0}) == ""


def test_the_gauge_stays_on_its_track():
    for p in _dashboard({"snatch": 60.0, "clean_and_jerk": 100.0, "back_squat": 200.0, "front_squat": 80.0}):
        assert 0 <= p["value_pct"] <= 100 and 0 < p["target_low_pct"] < p["target_low_pct"] + p["target_width_pct"] < 100


@pytest.mark.live_db
def test_every_quote_is_in_its_chunk():
    """A re-ingest renumbers chunks: fix the citation then."""
    from shared.config import Settings
    from shared.db import fetch_all, get_connection

    def flat(text):
        return re.sub(r"\s+", " ", text)
    conn = get_connection(Settings().database_url)
    try:
        # `make test-integration` runs on a throwaway database: the migrations
        # seed the source rows, but no book is ingested
        titles = list({c.title for r in LIFT_RATIOS for c in r.sources})
        if not fetch_all(conn, "SELECT 1 FROM knowledge_chunks k JOIN sources s ON s.id = k.source_id "
                               "WHERE s.title = ANY(%s) LIMIT 1", (titles,)):
            pytest.skip("none of the cited sources are ingested in this database")
        rows = {r["id"]: r for r in fetch_all(
            conn, "SELECT k.id, k.raw_content, s.title FROM knowledge_chunks k JOIN sources s ON s.id = k.source_id "
                  "WHERE k.id = ANY(%s)", ([c.chunk_id for r in LIFT_RATIOS for c in r.sources],))}
    finally:
        conn.close()
    wrong = [(c.chunk_id, c.quote) for r in LIFT_RATIOS for c in r.sources
             if c.chunk_id not in rows or c.title != rows[c.chunk_id]["title"]
             or c.quote not in flat(rows[c.chunk_id]["raw_content"])]
    assert not wrong
