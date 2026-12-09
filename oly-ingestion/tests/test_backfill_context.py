"""backfill_context (RAGX-2, BUG-16): rebuilding a source's headings, locating
stored chunks in it, the context windows and the rewritten row. No DB, no LLM."""

import backfill_context as b


def _chunk(cid, raw, content=None, chapter="", section=""):
    return b.ChunkRow(cid, 1, content if content is not None else f"[Source: S | Author: A]\n\n{raw}",
                      raw, chapter, section)


def test_paper_headings_are_section_names_and_dotted_numbers_not_table_rows():
    text = ("Abstract\nWe tapered.\n\n1. Introduction\nTapering is old.\n\n"
            "61 NCAA Division I athletes trained twice\n\n5.2 Methods\nTwelve lifters.\n")
    segs = b.text_segments(text, markdown=False)
    assert [s.section for s in segs] == ["Abstract", "1. Introduction", "5.2 Methods"]
    assert "61 NCAA" in segs[1].text                  # a table row stays in the body


def test_markdown_headings_from_jats_text():
    segs = b.text_segments("# Results\nA.\n\n## Squat\nB.\n", markdown=True)
    assert [s.section for s in segs] == ["Results", "Squat"]
    assert segs[1].text.startswith("## Squat")        # heading kept in the text, as at ingest


def test_chunks_are_located_by_probe_and_unmatched_ones_inherit():
    segs = [b.Segment(0, "Ch 1", "Pulls", "The clean pull is done at 90 to 110 percent of the clean " * 3),
            b.Segment(0, "Ch 1", "Squats", "Front squats build the recovery from the clean, twice weekly " * 3)]
    chunks = [_chunk(1, "THE CLEAN PULL is done at 90 to 110 percent of the clean " * 2),
              _chunk(2, "Front   squats build the recovery from the clean, twice weekly " * 2),
              _chunk(3, "text that was rewritten after ingest and appears nowhere in the file at all, really")]
    b.locate_chunks(segs, chunks)
    assert [c.segment for c in chunks] == [0, 1, 1]
    assert chunks[2].found_by == "inherited"
    plan = b.SourcePlan(1, "S", "A", None, segs, chunks)
    assert b.chunk_heading(plan, chunks[0]) == ("Ch 1", "Pulls")
    stored = _chunk(4, "x", chapter="Kept", section="")
    stored.segment = 1
    assert b.chunk_heading(plan, stored) == ("Kept", "Squats")   # a stored value wins


def test_windows_tile_a_unit_and_never_cross_it(monkeypatch):
    monkeypatch.setattr(b, "WINDOW_CHARS", 100)
    segs = [b.Segment(0, "", "", "a" * 60) for _ in range(4)] + [b.Segment(1, "", "", "b" * 10)]
    assert [b.window_for(segs, i) for i in range(5)] == [(0, 1), (1, 2), (2, 3), (3, 4), (4, 5)]
    segs = [b.Segment(0, "", "", "a" * 40) for _ in range(5)]
    assert {b.window_for(segs, i) for i in range(5)} == {(0, 2), (2, 4), (4, 5)}


def test_new_content_keeps_the_source_line_and_adds_heading_and_context():
    c = _chunk(1, "The body.", content="[Source: S | Author: A]\n\nThe body.")
    assert b.new_content(c, "Context sentence.", "Ch 2", "Jerk") == (
        "[Source: S | Author: A]\n[Chapter: Ch 2 | Section: Jerk]\n\nContext sentence.\n\nThe body.")
    assert b.new_content(c, "Ctx.", "Jerk", "jerk") == "[Source: S | Author: A]\n[Chapter: Jerk]\n\nCtx.\n\nThe body."
    assert b.new_content(c, "Ctx.", "", "") == "[Source: S | Author: A]\n\nCtx.\n\nThe body."


def test_a_web_source_never_borrows_a_file_by_title():
    assert b.resolve_path("https://example.com/tapering-and-peaking", "Tapering and Peaking: Why and How") is None
    assert b.resolve_path(None, "Tapering and Peaking in the Weight Lifting Sports") is None
