# tests/test_classifier.py
"""
Tests for the ContentClassifier.

Run: python -m pytest tests/test_classifier.py -v
"""

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from config import Settings
from processors.classifier import ContentClassifier, ContentType

# The _llm_classify tests call the real light model (they check its judgement,
# which a mock can't): gated like the repo's other live-API tests. Without the
# gate they ran — and were paid for — in every local "no-key" run, and passed
# vacuously in CI, where the missing key makes _llm_classify return (PROSE, 0.5).
_live_llm = pytest.mark.skipif("1" not in (os.environ.get("INTEGRATION_TESTS"), os.environ.get("INTEGRATION_PAID")),
                               reason="calls the real classifier LLM — set INTEGRATION_PAID=1 or INTEGRATION_TESTS=1")


def make_classifier() -> ContentClassifier:
    return ContentClassifier(Settings())


# ── Prose classification ──────────────────────────────────────

def test_prose_classification():
    clf = make_classifier()
    text = (
        "The accumulation phase is characterized by high volume and moderate intensity. "
        "During this period, the athlete builds a broad aerobic base and reinforces "
        "technical patterns across a variety of exercises. The goal is to increase "
        "work capacity without pushing intensity to levels that create excessive fatigue."
    )
    sections = clf.classify_sections(text)
    assert len(sections) > 0
    assert sections[0].content_type == ContentType.PROSE


# ── Program template classification ──────────────────────────

def test_program_template_classification():
    clf = make_classifier()
    text = (
        "Monday:\n"
        "  Snatch 5x3 @ 72%\n"
        "  Back Squat 4x5 @ 75%\n"
        "  Snatch Pull 3x4 @ 90%\n"
    )
    sections = clf.classify_sections(text)
    assert len(sections) > 0
    assert sections[0].content_type == ContentType.PROGRAM_TEMPLATE


def test_week_program_template():
    clf = make_classifier()
    text = (
        "Week 1:\n"
        "  Day 1: Snatch work\n"
        "  Day 2: Clean and jerk\n"
        "  Day 3: Squat focus\n"
        "  Day 4: Competition lifts\n"
    )
    sections = clf.classify_sections(text)
    types = [s.content_type for s in sections]
    assert ContentType.PROGRAM_TEMPLATE in types


# ── Table classification ──────────────────────────────────────

def test_table_classification():
    clf = make_classifier()
    text = (
        "Intensity | Sets | Reps | Total\n"
        "70%       | 3    | 6    | 18\n"
        "80%       | 3    | 4    | 12\n"
        "90%       | 2    | 2    | 4\n"
    )
    sections = clf.classify_sections(text)
    assert any(s.content_type == ContentType.TABLE for s in sections)


# ── Mixed content classification ──────────────────────────────

def test_mixed_classification():
    clf = make_classifier()
    text = (
        "During the intensification phase, intensity should never exceed 95% "
        "and volume should always be reduced by at least 25% relative to accumulation. "
        "The athlete should maintain no more than 20 total reps above 80% per session. "
        "This allows sufficient neural recovery while maintaining peak strength expression. "
        "Athletes at the intermediate level typically respond well to 3-4 sessions per week "
        "with at least 48 hours between heavy snatch sessions."
    )
    sections = clf.classify_sections(text)
    types = {s.content_type for s in sections}
    # Should detect MIXED or PRINCIPLE due to the "never exceed", "always be reduced" patterns
    assert ContentType.MIXED in types or ContentType.PRINCIPLE in types or ContentType.PROSE in types


# ── Section splitting ─────────────────────────────────────────

def test_chapter_split():
    clf = make_classifier()
    text = (
        "Some intro text.\n\n"
        "Chapter 1 The Snatch\n\n"
        "The snatch is the first of two competition lifts.\n\n"
        "Chapter 2 The Clean and Jerk\n\n"
        "The clean and jerk is the second competition lift.\n"
    )
    sections = clf.classify_sections(text)
    # Should have at least 2 sections (one per chapter body)
    assert len(sections) >= 2


# ── audit5-M2: genuinely ambiguous sections must be able to reach the LLM ─────

def test_ambiguous_weaksignal_section_reaches_llm_threshold():
    """The default-prose branch returned a flat 0.80, so `confidence < 0.6` was
    never true and the LLM fallback was dead code. A mid-length section with a
    weak/partial signal (a stray percentage, no principle language) must now
    score below the 0.6 threshold so _llm_classify can adjudicate."""
    clf = make_classifier()
    text = (
        "The competition day warm-up requires careful calibration and a good deal "
        "of feel. An athlete who opens too heavy risks missing, while one who opens "
        "too light may not peak at the right moment. On a good day the bar moves at "
        "around 90% of what it did in the last session, but that number matters far "
        "less than how the weight feels in the hands during the final approaches."
    )
    _, confidence = clf._classify_single(text)
    assert confidence < 0.6, f"weak-signal ambiguous section scored {confidence} — LLM fallback stays dead"


def test_signal_free_narrative_stays_confident_no_llm():
    """Cost guard: plain narrative (the common case in a book ingest) must NOT
    drop below threshold, or every prose paragraph fires a paid LLM call."""
    clf = make_classifier()
    text = (
        "The gymnasium was quiet that morning as the athletes filtered in one by "
        "one, each carrying the weight of expectation from the season before. "
        "Nobody spoke much. The chalk dust hung in the light from the high windows "
        "and the old platform boards creaked underfoot the way they always had, a "
        "familiar sound that settled the nerves of everyone who had trained here."
    )
    ctype, confidence = clf._classify_single(text)
    assert ctype == ContentType.PROSE and confidence >= 0.6, \
        f"signal-free narrative must stay confident (no paid LLM), got {confidence}"


# ── LLM fallback tests (require ANTHROPIC_API_KEY) ───────────
# These passages are deliberately ambiguous so heuristics score < 0.6
# and fall through to the LLM path.

@_live_llm
def test_llm_classifies_ambiguous_principle():
    """Short principle-like text that heuristics underscore."""
    clf = make_classifier()
    # Short, no percentage sign → heuristic scores PROSE at 0.60 (< threshold triggers LLM)
    # But under 50 words → heuristic scores 0.60 exactly which doesn't trigger LLM
    # Force it: pass directly to _llm_classify
    content_type, confidence = clf._llm_classify(
        "When an athlete misses two consecutive attempts at the same weight, "
        "the coach should drop 5 to 10 kilos and rebuild confidence before "
        "attempting that weight again.",
        source_title="Test",
    )
    assert content_type in (ContentType.PRINCIPLE, ContentType.PROSE, ContentType.MIXED), \
        f"Unexpected type: {content_type}"
    assert 0.0 <= confidence <= 1.0
    print(f"  LLM ambiguous principle: classified as {content_type.value} (conf={confidence:.2f})")


@_live_llm
def test_llm_classifies_prose():
    """Pure narrative text should come back as prose."""
    clf = make_classifier()
    content_type, confidence = clf._llm_classify(
        "Soviet coaches of the 1970s developed many of the periodization models "
        "still in use today. Coaches like Medvedev studied hundreds of athletes "
        "over multi-year cycles to derive general training laws.",
        source_title="Test",
    )
    assert content_type == ContentType.PROSE, \
        f"Expected PROSE for narrative text, got {content_type.value}"
    assert confidence >= 0.5
    print(f"  LLM prose passage: {content_type.value} (conf={confidence:.2f})")


@_live_llm
def test_llm_classifies_exercise_description():
    """Exercise execution description should be classified correctly."""
    clf = make_classifier()
    content_type, confidence = clf._llm_classify(
        "The hang snatch is performed by starting with the bar at mid-thigh. "
        "The athlete maintains a neutral spine, then drives through the hips "
        "explosively, pulling themselves under the bar into a full squat overhead position.",
        source_title="Test",
    )
    assert content_type in (ContentType.EXERCISE_DESCRIPTION, ContentType.PROSE), \
        f"Unexpected type: {content_type}"
    assert confidence >= 0.5
    print(f"  LLM exercise description: {content_type.value} (conf={confidence:.2f})")


@_live_llm
def test_llm_fallback_triggers_in_classify_sections():
    """A section that scores below 0.6 on heuristics should trigger LLM and return a valid type."""
    clf = make_classifier()
    # Construct text that is ambiguous: looks partly like a principle but has no %,
    # short enough that heuristics return PROSE at 0.60 (word_count < 50 → 0.60)
    # We craft something just below threshold: > 50 words, no strong signals
    text = (
        "The competition day warm-up requires careful calibration. "
        "An athlete who opens too heavy risks missing their opener, while "
        "one who opens too light may not peak at the right moment. "
        "The warm-up should mirror competition conditions as closely as possible. "
        "Bar speed and feel matter more than hitting specific percentages on the day."
    )
    sections = clf.classify_sections(text)
    assert len(sections) > 0
    for s in sections:
        assert isinstance(s.content_type, ContentType)
        assert 0.0 <= s.confidence <= 1.0
    print(f"  LLM fallback in classify_sections: {sections[0].content_type.value} (conf={sections[0].confidence:.2f})")


if __name__ == "__main__":
    import sys
    llm_tests = [
        test_llm_classifies_ambiguous_principle,
        test_llm_classifies_prose,
        test_llm_classifies_exercise_description,
        test_llm_fallback_triggers_in_classify_sections,
    ]
    heuristic_tests = [v for k, v in globals().items()
                       if k.startswith("test_") and v not in llm_tests]

    run_llm = "--llm" in sys.argv
    tests = heuristic_tests + (llm_tests if run_llm else [])

    passed = 0
    failed = 0
    for test in tests:
        try:
            test()
            print(f"  PASS  {test.__name__}")
            passed += 1
        except Exception as e:
            print(f"  FAIL  {test.__name__}: {e}")
            import traceback

            traceback.print_exc()
            failed += 1
    if not run_llm:
        print(f"\n{passed} passed, {failed} failed  (LLM tests skipped — run with --llm to include)")
    else:
        print(f"\n{passed} passed, {failed} failed")


# ── RAG-H1: section merge + cap ───────────────────────────────────────────────

def test_over_split_table_rows_merge_back_with_text_restored():
    r"""'\d+.\d+ Title' matches table rows ("1.1 Snatch"); each row used to become
    its own one-line section with the row text lost into the title. Fragments now
    fold into the previous section with the row restored."""
    clf = make_classifier()
    body = "The preparatory period builds volume before intensity. " * 10
    text = (
        "Chapter 4 Loading\n\n" + body
        + "\n\n1.1 Snatch\n70% 3x3\n\n1.2 Clean\n75% 3x2\n\n1.3 Jerk\n80% 2x2\n"
    )
    sections = clf._split_into_sections(text)
    assert len(sections) == 1, [s[0][:40] for s in sections]
    merged_text, meta = sections[0]
    for row in ("1.1 Snatch", "70% 3x3", "1.2 Clean", "75% 3x2", "1.3 Jerk", "80% 2x2"):
        assert row in merged_text, row
    assert meta["chapter"] == "Chapter 4 Loading"


def test_strong_headings_are_never_merged_even_when_short():
    """Chapter/PART/markdown headings are reliable — a short chapter stays its own section."""
    clf = make_classifier()
    sections = clf._split_into_sections("Chapter 1 A\n\nShort.\n\nChapter 2 B\n\nAlso short.\n")
    assert len(sections) == 2


def test_oversized_section_split_at_paragraph_boundaries():
    """A page-joined chapter is classified in <= CLASSIFY_SECTION_MAX_CHARS pieces,
    cut only between paragraphs, each carrying the chapter's title + a part index."""
    from shared.constants import CLASSIFY_SECTION_MAX_CHARS

    clf = make_classifier()
    para = "Volume rises through the block while intensity holds steady. " * 4
    text = "Chapter 5 Waves\n\n" + "\n\n".join([para.strip()] * 60)  # ~15k chars
    sections = clf._split_into_sections(text)

    assert len(sections) >= 2
    assert all(len(s[0]) <= CLASSIFY_SECTION_MAX_CHARS for s in sections)
    assert all(s[1]["title"] == "Chapter 5 Waves" for s in sections)
    assert [s[1]["part"] for s in sections] == list(range(1, len(sections) + 1))
    for sec_text, _meta in sections:
        assert all(p == para.strip() for p in sec_text.split("\n\n")), "a paragraph was cut"


def test_ocr_session_labels_are_not_markdown_headings():
    """MEDVEDEV: vision OCR renders the book's "#4" session labels as
    `# 4 - February (Monday)`, which the markdown-heading regex took as a
    heading — 639 sections, one per training session. A real `# Heading`
    still splits."""
    clf = make_classifier()
    session = "1. Cl. Sn.:  70 x 2 x 2, 80 x 2 x 3\n2. B. Sq.:  55 x 3, 85 x 3 x 6\nF. L. = 56"
    # every OCR variant seen on 2026-09-20: dash, no dash, dotted number, listing label
    labels = ("# 4 - February (Monday)", "# 8 February (Wednesday)", "# 4. - January (Friday)", "# 2 - 1. P. Cl. + Fr. Sq.")
    body = "\n\n".join(f"{label}\n{session}" for label in labels)
    text = "# Program of the Second Year\n\nWeek # 8\n" + body + "\n\n# Loading Dynamics\n\nThe volume rises across the block. " * 3
    sections = clf._split_into_sections(text)
    titles = [meta["title"] for _t, meta in sections]
    assert "# Program of the Second Year" in titles and "# Loading Dynamics" in titles
    assert not any(("February" in t or "January" in t or "P. Cl." in t) for t in titles), titles
    program = next(t for t, meta in sections if meta["title"] == "# Program of the Second Year")
    assert all(label in program for label in labels)   # labels kept in the text


def test_llm_classify_uses_the_light_model():
    """The 128-token label pick goes to settings.light_model, not the Sonnet-class llm_model."""
    from unittest.mock import MagicMock, patch

    clf = make_classifier()
    clf.settings.light_model = "claude-haiku-4-5-20251001"    # pin: the dev .env may point elsewhere
    clf.settings.llm_model = "claude-sonnet-5"
    clf._client = MagicMock()
    reply = MagicMock()
    reply.content = [MagicMock(text='{"content_type": "prose", "confidence": 0.8, "reason": "r"}')]
    with patch("processors.classifier.create_message_with_retries", return_value=reply) as call:
        clf._llm_classify("some ambiguous text " * 20, "Book")
    assert call.call_args.kwargs["model"] == clf.settings.light_model
    assert clf.settings.light_model != clf.settings.llm_model
    assert "thinking" not in call.call_args.kwargs      # Haiku 4.5 has no thinking field
    from shared.constants import CLASSIFIER_LLM_MAX_TOKENS
    assert call.call_args.kwargs["max_tokens"] == CLASSIFIER_LLM_MAX_TOKENS


def test_jev_classifier_overrides_heuristic_when_confident():
    """--classifier jev: a confident Jev Choice replaces the heuristic label; a
    low-confidence one leaves the heuristic (and its LLM fallback) in charge."""
    from unittest.mock import patch

    from shared.constants import JEV_CLASSIFY_MIN_CONFIDENCE

    clf = ContentClassifier(Settings(), classifier="jev")
    prose = "The preparatory period builds general capacity before the competition period sharpens it. " * 6
    text = prose + "\n\nChapter 2 Loading\n\n" + prose
    fake = {0: (ContentType.MIXED, 0.92), 1: (ContentType.TABLE, JEV_CLASSIFY_MIN_CONFIDENCE - 0.1)}
    with patch.object(clf, "_jev_classify", return_value=fake) as jev, \
         patch.object(clf, "_llm_classify", return_value=(ContentType.PROSE, 0.5)) as llm:
        sections = clf.classify_sections(text, "Book")
    assert jev.call_count == 1 and len(jev.call_args.args[0]) == len(sections)
    assert sections[0].content_type == ContentType.MIXED and sections[0].confidence == 0.92
    assert sections[1].content_type == ContentType.PROSE          # low-confidence Jev answer ignored
    assert llm.call_count == 0                                      # heuristic was confident on its own
    try:
        ContentClassifier(Settings(), classifier="bogus")
        raise AssertionError("expected ValueError")
    except ValueError:
        pass


def test_markdown_heading_pattern_tells_labels_from_numbered_headings():
    """BUG-64: `\\d+` backtracked, so any heading opening with a multi-digit or
    dotted number read as an OCR session label. Every label shape Medvedev's
    OCR produced stays rejected; numbered headings are headings."""
    import re

    from processors.chunker import SemanticChunker
    from processors.sectioning import MARKDOWN_HEADING_RE_SRC

    heading = re.compile(rf"^{MARKDOWN_HEADING_RE_SRC}$", re.MULTILINE)
    for label in ("# 4 - February (Monday)", "# 8 February (Wednesday)", "# 4. - January (Friday)",
                  "# 2 - 1. P. Cl.", "# 2 - 1. P. Cl. + Fr. Sq.", "# 4 - March (Monday)", "# 12 - March (Monday)",
                  "# 12 February (Wednesday)", "# 10. - January (Friday)", "# 14 - 1. P. Sn.", "# 3 – July (Friday)",
                  "# 3 (Friday)", "# 11 (Friday)", "# 2-1. P. Cl.", "# 2 1. P. Cl."):
        assert not heading.search(label), label
    for title in ("# 12-Week Program", "## 2019 Results", "# 10 Rules", "## 2.1 Methods", "### 2.1. Participants",
                  "### 2.10. Data Analysis", "# 5 Rules", "# 3. Results", "# Loading Dynamics"):
        assert heading.search(title), title

    # both splitters use it: a JATS paper's subsections split and carry their title
    body = "Twelve lifters trained four times a week for eleven weeks. " * 8
    text = f"## 2. Methods\n\n{body}\n\n### 2.1. Participants\n\n{body}\n\n### 2.2. Training\n\n{body}"
    titles = ["## 2. Methods", "### 2.1. Participants", "### 2.2. Training"]
    assert [m["title"] for _t, m in make_classifier()._split_into_sections(text)] == titles
    assert [s["title"] for s in SemanticChunker()._split_on_sections(text)] == titles


def test_text_part_opening_with_an_indented_heading_lookalike_is_kept():
    """BUG-63: the part's first line, stripped, matched the heading pattern, so
    the whole part was taken for a heading and its body dropped."""
    body = "Load the bar so that the last set is hard but never missed. " * 8
    text = f"\n  1.2 Loading Parameters\n{body}\n# Real Heading\n\n{body}"
    sections = make_classifier()._split_into_sections(text)
    assert [m["title"] for _t, m in sections] == ["", "# Real Heading"]
    assert sections[0][0].startswith("1.2 Loading Parameters\n") and body.strip() in sections[0][0]
    # the same look-alike below a real heading
    sections = make_classifier()._split_into_sections(f"# First\n\n  1.2 Loading Parameters\n{body}")
    assert [m["title"] for _t, m in sections] == ["# First"] and body.strip() in sections[0][0]


def test_llm_classify_reads_the_type_in_any_case():
    """MODEL-17: enum casing isn't guaranteed; "Principle" fell back to prose."""
    from unittest.mock import MagicMock, patch

    clf = make_classifier()
    clf._client = MagicMock()
    for raw, want in (("Principle", ContentType.PRINCIPLE), ("PROGRAM_TEMPLATE", ContentType.PROGRAM_TEMPLATE),
                      ("nonsense", ContentType.PROSE)):
        reply = MagicMock()
        reply.content = [MagicMock(text=f'{{"content_type": "{raw}", "confidence": 0.9}}')]
        with patch("processors.classifier.create_message_with_retries", return_value=reply):
            assert clf._llm_classify("some ambiguous text", "Book") == (want, 0.9), raw
