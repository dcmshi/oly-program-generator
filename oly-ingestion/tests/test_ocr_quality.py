"""processors/ocr_quality — no-reference OCR page checks (OCR-QA)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from processors.ocr_quality import (
    assess_pages,
    choose_view,
    garbled_ratio,
    reads_upside_down,
    reversed_pairs,
    summarize,
    view_agreement,
)

PAGE = ("The snatch is performed in one continuous movement from the floor to arms length overhead. "
        "The lifter pulls the bar, drops under it and recovers. ") * 12


def test_assess_pages_flags_blank_short_echo_and_garbled_but_not_captions():
    pages = [
        "A Textbook on\n\nWEIGHTLIFTING",            # title page: under OCR_MIN_PAGE_CHARS → blank
        PAGE, PAGE.replace("snatch", "clean").replace("pulls", "racks"),
        "",                                          # blank with ink → blank
        "Diag. 12. The Split-style Clean",           # caption page → not flagged
        PAGE,
        PAGE,                                        # identical to previous → echo
        "xq tbxrq vvvvvvv zzzzzz qkrt " * 40,         # garbled
        PAGE,
        "",                                          # blank page with no ink → fine
    ]
    ink = [True] * 9 + [False]
    q = assess_pages(pages, ink)
    reasons = {p.index + 1: p.reasons for p in q if p.suspect}
    assert set(reasons) == {1, 4, 7, 8}
    assert reasons[1] == ["blank"]                 # 28-char title page counts as blank (gets a second view)
    assert reasons[4] == ["blank"]
    assert reasons[7][0].startswith("echoes previous page")
    assert reasons[8][0].startswith("garbled")
    assert summarize(q)["suspect_pages"] == [1, 4, 7, 8]


def test_garbled_ratio_is_low_on_prose_and_numbers():
    assert garbled_ratio(PAGE) < 0.02
    assert garbled_ratio("Snatch 70% x 3 x 5, 80% x 2 x 3, 85% x 1 x 2 (kg) 32.5 (55) ——— 1 4") < 0.15


def test_choose_view_recovers_blank_and_flags_disagreement():
    text, agreement, verdict = choose_view("", PAGE)
    assert verdict == "recovered" and text == PAGE
    text, agreement, verdict = choose_view(PAGE, PAGE + " Extra sentence at the end.")
    assert verdict == "agree" and agreement > 0.8 and text.endswith("end.")
    other = "Completely different transcription of an unrelated page about the jerk dip and drive. " * 10
    text, agreement, verdict = choose_view(PAGE, other)
    assert verdict == "disagree" and agreement < 0.1
    assert view_agreement("", "") == 1.0


def test_resolve_views_keeps_the_agreeing_pair():
    from processors.ocr_quality import resolve_views
    other = "Completely different transcription of an unrelated page about the jerk dip and drive. " * 10
    text, agreement, verdict = resolve_views([other, PAGE, PAGE + " tail."])
    assert verdict == "agree" and text.endswith("tail.") and agreement > 0.8
    text, agreement, verdict = resolve_views(["", "", ""])
    assert verdict == "disagree" and text == ""


def test_a_page_read_upside_down_is_flagged_and_forward_prose_is_not():
    """OCR-FLIP: Vorobyev p. 181 came back as real words in reverse order —
    no garble or non-ASCII signal fires, but "the of" pairs outnumber "of the"."""
    flipped = ("on load of volume year a had lifters all ago, years 7-8 that shows\n"
               "world the of lifters strongest the of loads the of Analysis\n"
               ". sport of types all in rule the become has training year the round")
    forward = ("Analysis of the loads of the strongest lifters of the world shows that 7-8 years ago, "
               "all lifters had a year volume of load on the order of 2000 tons and more.")
    assert reversed_pairs(flipped)[0] >= 3 and reads_upside_down(flipped)
    assert not reads_upside_down(forward)
    pages = [forward * 3, flipped * 3]
    reasons = assess_pages(pages)[1].reasons
    assert any(r.startswith("reads upside down") for r in reasons)
    assert not assess_pages(pages)[0].reasons
