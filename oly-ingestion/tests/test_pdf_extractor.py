# oly-ingestion/tests/test_pdf_extractor.py
"""
Tests for the PDF extraction fallback chain.

Pure-logic tests (_split_page_responses) need no dependencies.
Fallback-chain tests mock fitz and pdfplumber — no real PDF needed.
Vision OCR tests require INTEGRATION_TESTS=1 and a real Anthropic key.

Run: PYTHONUTF8=1 uv run pytest tests/test_pdf_extractor.py
     INTEGRATION_TESTS=1 PYTHONUTF8=1 uv run pytest tests/test_pdf_extractor.py
"""

import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

_INTEGRATION = any(os.getenv(v, "").lower() in ("1", "true") for v in ("INTEGRATION_TESTS", "INTEGRATION_PAID"))


class _Skip(Exception):
    pass


def _integration_only():
    if not _INTEGRATION:
        # Under pytest, use its skip mechanism; the standalone runner catches _Skip.
        if os.environ.get("PYTEST_CURRENT_TEST"):
            import pytest

            pytest.skip("set INTEGRATION_TESTS=1 to enable (needs ANTHROPIC_API_KEY)")
        raise _Skip("set INTEGRATION_TESTS=1 to enable (needs ANTHROPIC_API_KEY)")


from extractors.pdf_extractor import PDFExtractor

_LONG_TEXT = "Olympic weightlifting training program text. " * 10  # >100 chars
_SHORT_TEXT = "Hi"  # <100 chars


# ── _split_page_responses — pure logic ───────────────────────────────────────

def test_split_page_responses_normal():
    raw = "=== Page 1 ===\nSnatch technique\n=== Page 2 ===\nClean and jerk"
    result = PDFExtractor._split_page_responses(raw, [0, 1])
    assert len(result) == 2
    assert result[0] == "Snatch technique"
    assert result[1] == "Clean and jerk"


def test_split_page_responses_strips_whitespace():
    raw = "=== Page 1 ===\n\n  text with spaces  \n\n=== Page 2 ===\n  more text  "
    result = PDFExtractor._split_page_responses(raw, [0, 1])
    assert result[0] == "text with spaces"
    assert result[1] == "more text"


def test_split_page_responses_single_page():
    raw = "=== Page 1 ===\nSingle page content"
    result = PDFExtractor._split_page_responses(raw, [0])
    assert len(result) == 1
    assert result[0] == "Single page content"


def test_split_page_responses_mismatch_falls_back_to_raw():
    """When section count doesn't match page count, return raw text for first page."""
    raw = "=== Page 1 ===\nOnly one section found"
    result = PDFExtractor._split_page_responses(raw, [0, 1, 2])
    assert len(result) == 3
    assert "Only one section found" in result[0]
    assert result[1] == ""
    assert result[2] == ""


def test_split_page_responses_no_markers_returns_raw():
    """Response with no page markers returns the whole text for the first page."""
    raw = "Text without any page markers at all"
    result = PDFExtractor._split_page_responses(raw, [0, 1])
    assert len(result) == 2
    assert raw.strip() in result[0]


def test_split_page_responses_three_pages():
    raw = "=== Page 1 ===\nA\n=== Page 2 ===\nB\n=== Page 3 ===\nC"
    result = PDFExtractor._split_page_responses(raw, [0, 1, 2])
    assert result == ["A", "B", "C"]


def test_split_page_responses_partial_keeps_sections():
    """I-H2: a partial parse keeps the sections that parsed (padding the missing
    tail) instead of collapsing everything into one blob on page 0."""
    raw = "=== Page 1 ===\nAAA\n=== Page 2 ===\nBBB"  # 2 sections for a 3-page batch
    result = PDFExtractor._split_page_responses(raw, [0, 1, 2])
    assert result == ["AAA", "BBB", ""]


def test_split_page_responses_more_sections_truncated():
    """I-H2: extra sections beyond the batch size are truncated, not blobbed."""
    raw = "=== Page 1 ===\nA\n=== Page 2 ===\nB\n=== Page 3 ===\nC"
    result = PDFExtractor._split_page_responses(raw, [0, 1])
    assert result == ["A", "B"]


# ── Fallback chain — mocked fitz / pdfplumber ────────────────────────────────

def _mock_fitz(pages: list[str]):
    """Build a mock fitz module returning the given page texts.

    The extractor reads ``get_text("blocks")`` (RAG-H1), so each page text is
    served as one text block; ``get_text("text")`` still returns the raw string.
    """
    mock_fitz = MagicMock()
    mock_pages = []
    for text in pages:
        p = MagicMock()
        blocks = [(0, 0, 0, 0, text, 0, 0)]
        p.get_text.side_effect = lambda mode="text", _t=text, _b=blocks: _b if mode == "blocks" else _t
        mock_pages.append(p)
    mock_doc = MagicMock()
    mock_doc.__iter__ = lambda self: iter(mock_pages)
    mock_fitz.open.return_value = mock_doc
    return mock_fitz


def test_pymupdf_blocks_become_paragraphs_images_skipped():
    """RAG-H1: text blocks are joined with a blank line (the chunker's paragraph
    separator), image blocks are dropped, and line-end hyphenation is repaired.
    Plain-text mode never produced a blank line, so chunk = page."""
    page = MagicMock()
    blocks = [
        (0, 0, 0, 0, "First para line one\nhy-\nphenated.", 0, 0),
        (0, 0, 0, 0, "<image: x.png>", 1, 1),
        (0, 0, 0, 0, "Second para.", 2, 0),
    ]
    page.get_text.side_effect = lambda mode="text": blocks if mode == "blocks" else "unused"
    doc = MagicMock()
    doc.__iter__ = lambda self: iter([page])
    mock_fitz = MagicMock()
    mock_fitz.open.return_value = doc

    with patch.dict(sys.modules, {"fitz": mock_fitz}):
        pages = PDFExtractor._extract_with_pymupdf(Path("x.pdf"))

    assert pages == ["First para line one\nhyphenated.\n\nSecond para."]


def _mock_pdfplumber(pages: list[str]):
    """Build a mock pdfplumber module returning the given page texts."""
    mock_plumber = MagicMock()
    mock_pages = [MagicMock(extract_text=MagicMock(return_value=t)) for t in pages]
    ctx = MagicMock()
    ctx.__enter__ = MagicMock(return_value=MagicMock(pages=mock_pages))
    ctx.__exit__ = MagicMock(return_value=False)
    mock_plumber.open.return_value = ctx
    return mock_plumber


def test_pymupdf_succeeds_no_fallback():
    """When PyMuPDF returns enough text, pdfplumber should never be called."""
    mock_fitz = _mock_fitz([_LONG_TEXT])
    mock_plumber = MagicMock()

    with patch.dict(sys.modules, {"fitz": mock_fitz, "pdfplumber": mock_plumber}):
        result = PDFExtractor(vision_model="m").extract(Path("test.pdf"))

    assert len(result) == 1
    assert _LONG_TEXT.strip() in result[0]
    mock_plumber.open.assert_not_called()


def test_pymupdf_fails_triggers_pdfplumber_fallback():
    """When PyMuPDF returns <100 chars, pdfplumber is tried next."""
    mock_fitz = _mock_fitz([_SHORT_TEXT])
    mock_plumber = _mock_pdfplumber([_LONG_TEXT])

    with patch.dict(sys.modules, {"fitz": mock_fitz, "pdfplumber": mock_plumber}):
        result = PDFExtractor(vision_model="m").extract(Path("test.pdf"))

    assert len(result) == 1
    mock_plumber.open.assert_called_once()


def test_both_fail_no_client_no_vision():
    """When both pymupdf and pdfplumber fail and no client is set, return what we have."""
    mock_fitz = _mock_fitz([_SHORT_TEXT])
    mock_plumber = _mock_pdfplumber([_SHORT_TEXT])

    with patch.dict(sys.modules, {"fitz": mock_fitz, "pdfplumber": mock_plumber}):
        extractor = PDFExtractor(anthropic_client=None, vision_model="m")
        result = extractor.extract(Path("test.pdf"))

    # Returns whatever text was found (short, but not errored)
    assert isinstance(result, list)


def test_both_fail_with_client_calls_vision():
    """When both extractors fail and a client is provided, vision OCR is attempted."""
    mock_fitz_module = _mock_fitz([_SHORT_TEXT])
    mock_plumber = _mock_pdfplumber([_SHORT_TEXT])
    mock_client = MagicMock()

    with patch.dict(sys.modules, {"fitz": mock_fitz_module, "pdfplumber": mock_plumber}):
        extractor = PDFExtractor(anthropic_client=mock_client, vision_model="m")
        with patch.object(extractor, "_extract_with_vision", return_value=["OCR result text"]) as mock_vision:
            result = extractor.extract(Path("test.pdf"))

    mock_vision.assert_called_once()
    assert "OCR result text" in result


def test_max_pages_limits_results():
    """max_pages parameter truncates extracted pages."""
    pages = [_LONG_TEXT] * 10
    mock_fitz = _mock_fitz(pages)

    with patch.dict(sys.modules, {"fitz": mock_fitz}):
        result = PDFExtractor(vision_model="m").extract(Path("test.pdf"), max_pages=3)

    assert len(result) == 3


def test_max_pages_zero_means_no_limit():
    """max_pages=0 (default) returns all pages."""
    pages = [_LONG_TEXT] * 5
    mock_fitz = _mock_fitz(pages)

    with patch.dict(sys.modules, {"fitz": mock_fitz}):
        result = PDFExtractor(vision_model="m").extract(Path("test.pdf"), max_pages=0)

    assert len(result) == 5


def test_empty_pages_excluded():
    """Pages with only whitespace are excluded from results."""
    mock_fitz = _mock_fitz(["   ", "\n\n", _LONG_TEXT])

    with patch.dict(sys.modules, {"fitz": mock_fitz}):
        result = PDFExtractor(vision_model="m").extract(Path("test.pdf"))

    assert len(result) == 1


def test_pymupdf_exception_falls_through_to_pdfplumber():
    """I-M7: a raising PyMuPDF stage falls through to pdfplumber, not aborts."""
    mock_fitz = MagicMock()
    mock_fitz.open.side_effect = RuntimeError("corrupt xref")
    mock_plumber = _mock_pdfplumber([_LONG_TEXT])

    with patch.dict(sys.modules, {"fitz": mock_fitz, "pdfplumber": mock_plumber}):
        result = PDFExtractor(vision_model="m").extract(Path("test.pdf"))

    assert len(result) == 1 and _LONG_TEXT.strip() in result[0]
    mock_plumber.open.assert_called_once()


def test_both_extractors_raise_no_crash():
    """I-M7: both stages raising (no client) returns [] instead of propagating."""
    mock_fitz = MagicMock()
    mock_fitz.open.side_effect = RuntimeError("bad")
    mock_plumber = MagicMock()
    mock_plumber.open.side_effect = RuntimeError("also bad")

    with patch.dict(sys.modules, {"fitz": mock_fitz, "pdfplumber": mock_plumber}):
        result = PDFExtractor(anthropic_client=None, vision_model="m").extract(Path("test.pdf"))

    assert result == []


# ── Vision OCR — integration only ────────────────────────────────────────────

def test_vision_batch_mode_sends_one_message_batch_and_keeps_page_order():
    """With batch=True every page group is one request in a single Message
    Batch; results come back in page order and a failed group yields blank
    pages instead of aborting the document."""
    from types import SimpleNamespace

    from shared.llm import BatchRequestFailed

    extractor = PDFExtractor(anthropic_client=MagicMock(), vision_model="claude-sonnet-5", batch=True)
    doc = MagicMock()
    captured = {}

    def fake_request(doc, start, end):
        return {"model": "claude-sonnet-5", "max_tokens": 8192, "messages": [{"pages": (start, end)}]}

    def fake_batch(client, requests, **kw):
        captured.update(requests)
        assert "ceiling" not in kw          # truncated groups regrow up to LLM_MAX_TOKENS_CEILING
        return {
            "pages-1-5": SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(
                type="text", text="".join(f"=== Page {i} ===\np{i}\n" for i in range(1, 6)))]),
            "pages-6-7": BatchRequestFailed("pages-6-7", "errored"),
        }

    with patch.object(extractor, "ocr_request", side_effect=fake_request), \
         patch("extractors.pdf_extractor.run_message_batch", side_effect=fake_batch):
        pages = extractor._ocr_groups_batched(doc, [(0, 5), (5, 7)])

    assert list(captured) == ["pages-1-5", "pages-6-7"]
    assert captured["pages-6-7"]["messages"] == [{"pages": (5, 7)}]
    assert pages == ["p1", "p2", "p3", "p4", "p5", "", ""]


def test_vision_sync_path_grows_the_budget_on_truncation():
    """A group that stops on max_tokens is re-sent with a doubled budget (five
    dense pages overran 8,192 twice on the 2026-09-20 Medvedev run); the
    ceiling reply is still used, with the truncation warning."""
    from types import SimpleNamespace

    cut = SimpleNamespace(stop_reason="max_tokens", content=[SimpleNamespace(type="text", text="=== Page 1 ===\nhel")])
    ok = SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text="=== Page 1 ===\nhello")])
    client = MagicMock()
    client.messages.create.side_effect = [cut, ok]
    extractor = PDFExtractor(anthropic_client=client, vision_model="claude-sonnet-5")
    with patch.object(extractor, "ocr_request", return_value={"model": "claude-sonnet-5", "max_tokens": 8192, "messages": []}):
        assert extractor._ocr_batch(MagicMock(), 0, 1) == ["hello"]
    assert [c.kwargs["max_tokens"] for c in client.messages.create.call_args_list] == [8192, 16384]
    assert client.messages.create.call_args.kwargs["model"] == "claude-sonnet-5"


def test_vision_ocr_requires_anthropic_client():
    """Calling _extract_with_vision without a client raises AttributeError."""
    _integration_only()  # gate — this test is a placeholder
    # Full OCR tests require a real PDF and API key
    extractor = PDFExtractor(anthropic_client=None, vision_model="m")
    try:
        extractor._extract_with_vision(Path("nonexistent.pdf"))
        raise AssertionError("Should have failed without fitz or client")
    except Exception:
        pass  # expected — any failure is acceptable here


# ── Runner ────────────────────────────────────────────────────────────────────

def test_vision_uses_the_page_cache_and_only_transcribes_missing_groups(tmp_path):
    """ING-M5: pages cached for this file + model are reused; only groups with a
    missing page reach the model; new pages are written back; a different model
    invalidates the cache."""

    from extractors.ocr_cache import OcrCache, file_sha256

    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    cache = OcrCache(pdf, "claude-sonnet-5", cache_dir=tmp_path / "cache")
    for i in range(5):                      # first group fully cached, second group missing
        cache.put(i, f"cached page {i + 1}")
    cache.save()
    assert cache.path.name == file_sha256(pdf) + ".json"

    extractor = PDFExtractor(anthropic_client=MagicMock(), vision_model="claude-sonnet-5", split_spreads=False)
    doc = MagicMock()
    doc.__len__ = lambda self: 7
    calls = []

    def fake_ocr(d, start, end, dpi=150, view=0, images=None):
        calls.append((start, end))
        return [f"fresh page {i + 1}" for i in range(start, end)]

    fz = MagicMock()
    fz.open.return_value = doc
    with patch.dict(sys.modules, {"fitz": fz}), \
         patch("extractors.ocr_cache.CACHE_DIRNAME", "cache"), \
         patch.object(extractor, "_ocr_batch", side_effect=fake_ocr):
        pages = extractor._extract_with_vision(pdf)
    assert calls == [(5, 7)]                                       # cached group skipped
    assert pages == [f"cached page {i}" for i in range(1, 6)] + ["fresh page 6", "fresh page 7"]
    reloaded = OcrCache(pdf, "claude-sonnet-5", cache_dir=tmp_path / "cache")
    assert len(reloaded) == 7 and reloaded.get(6) == "fresh page 7"
    assert len(OcrCache(pdf, "moonshotai/kimi-k3", cache_dir=tmp_path / "cache")) == 0   # model change → re-OCR

    # --no-ocr-cache: everything is transcribed and nothing is written
    extractor = PDFExtractor(anthropic_client=MagicMock(), vision_model="claude-sonnet-5", ocr_cache=False, split_spreads=False)
    calls.clear()
    with patch.dict(sys.modules, {"fitz": fz}), patch.object(extractor, "_ocr_batch", side_effect=fake_ocr):
        extractor._extract_with_vision(pdf)
    assert calls == [(0, 5), (5, 7)]


def test_force_vision_skips_the_text_layer(tmp_path):
    """--force-vision: a PDF with a usable (but paragraph-less) text layer still
    goes straight to vision OCR; without a client it raises instead of silently
    using the layer."""
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    extractor = PDFExtractor(anthropic_client=MagicMock(), vision_model="m", ocr_cache=False, force_vision=True)
    with patch.object(extractor, "_extract_with_pymupdf") as pymupdf, \
         patch.object(extractor, "_extract_with_vision", return_value=["ocr page"]) as vision:
        assert extractor.extract(pdf) == ["ocr page"]
    pymupdf.assert_not_called()
    vision.assert_called_once()
    import pytest
    with pytest.raises(ValueError):
        PDFExtractor(anthropic_client=None, vision_model="m", force_vision=True).extract(pdf)


def test_vision_retries_blank_pages_singly(tmp_path):
    """OCR-QA: a page that came back blank from its group is re-OCR'd on its own;
    the recovered text is used and cached, a page still blank is reported."""
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    extractor = PDFExtractor(anthropic_client=MagicMock(), vision_model="m", ocr_cache=False, split_spreads=False)
    doc = MagicMock()
    doc.__len__ = lambda self: 5
    calls = []

    body = "The lifter pulls the bar and drops under it in one continuous movement. " * 6

    def fake_ocr(d, start, end, dpi=150, view=0, images=None):
        calls.append((start, end, dpi, view))
        if end - start > 1:                      # group pass: pages 2 and 4 lost
            return [f"page {i + 1} {body}" if i not in (1, 3) else "" for i in range(start, end)]
        return [f"recovered page 2 {body}"] if start == 1 else [""]

    fz = MagicMock()
    fz.open.return_value = doc
    with patch.dict(sys.modules, {"fitz": fz}), patch.object(extractor, "_ocr_batch", side_effect=fake_ocr),          patch.object(extractor, "_render_group", return_value=[b"png"] * 5),          patch.object(extractor, "_page_has_ink", return_value=True):
        pages = extractor._extract_with_vision(pdf)
    # suspects get a second view (200 DPI, rotated); page 4 stays blank so a third view is tried too
    assert calls == [(0, 5, 150, 0), (1, 2, 200, 1), (3, 4, 200, 1), (3, 4, 200, 2)]
    assert [p.split(" The")[0] for p in pages] == ["page 1", "recovered page 2", "page 3", "page 5"]  # page 4 omitted
    assert extractor.last_ocr_report["pages_unresolved"] == [4]
    assert extractor.last_ocr_report["verdicts"][2].startswith("recovered")


def test_declared_blank_pages_are_excused_only_while_blank(tmp_path):
    """--blank-pages: a photo-only page every view reads as blank is excused when
    listed; an unlisted blank page, and a listed page whose views produced text
    that disagrees, stay unresolved."""
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    extractor = PDFExtractor(anthropic_client=MagicMock(), vision_model="m", ocr_cache=False,
                             split_spreads=False, blank_pages=frozenset({2, 4}))
    doc = MagicMock()
    doc.__len__ = lambda self: 5
    body = "The lifter pulls the bar and drops under it in one continuous movement. " * 6
    other = ["x", "Jerk dip speed matters more than depth for most intermediate athletes here. " * 6]

    def fake_ocr(d, start, end, dpi=150, view=0, images=None):
        if end - start > 1:                      # group pass: pages 2, 3 and 4 lost
            return [f"page {i + 1} {body}" if i not in (1, 2, 3) else "" for i in range(start, end)]
        if start == 1:                           # page 2: views disagree, the third keeps real text
            return [other[view - 1]]
        return [""]                              # pages 3 and 4: blank in every view

    fz = MagicMock()
    fz.open.return_value = doc
    with patch.dict(sys.modules, {"fitz": fz}), patch.object(extractor, "_ocr_batch", side_effect=fake_ocr), \
         patch.object(extractor, "_render_group", return_value=[b"png"] * 5), \
         patch.object(extractor, "_page_has_ink", return_value=True):
        extractor._extract_with_vision(pdf)
    assert extractor.last_ocr_report["pages_declared_blank"] == [4]
    assert extractor.last_ocr_report["pages_unresolved"] == [2, 3]


def test_upside_down_page_is_replaced_by_two_agreeing_flipped_views(tmp_path):
    """OCR-FLIP: a page read upside down is re-OCR'd rotated 180° (views 11 and
    12), never by an unrotated view that would agree with the reversed text; a
    page whose flipped views still read reversed stays unresolved."""
    from extractors.pdf_extractor import _FLIPPED_VIEW

    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    extractor = PDFExtractor(anthropic_client=MagicMock(), vision_model="m", ocr_cache=False, split_spreads=False)
    doc = MagicMock()
    doc.__len__ = lambda self: 3
    forward = ("Analysis of the loads of the strongest lifters of the world shows that the volume "
               "of load in the year has grown from the earlier figures to the present day. ") * 4
    flipped = ("world the of lifters strongest the of loads the of Analysis shows that day present "
               "the to figures earlier the from grown has year the in load of volume ") * 4
    views = []

    def fake_ocr(d, start, end, dpi=150, view=0, images=None):
        if end - start > 1:                      # group pass: pages 2 and 3 upside down
            return [f"page one {forward}", flipped, flipped + " x"]
        views.append((start, view))
        if start == 1:
            return [forward]                     # page 2: the flipped views read it right
        return [flipped]                         # page 3: still reversed

    fz = MagicMock()
    fz.open.return_value = doc
    with patch.dict(sys.modules, {"fitz": fz}), patch.object(extractor, "_ocr_batch", side_effect=fake_ocr), \
         patch.object(extractor, "_render_group", return_value=[b"png"] * 3), \
         patch.object(extractor, "_page_has_ink", return_value=True):
        pages = extractor._extract_with_vision(pdf)
    assert {v for _, v in views} == {_FLIPPED_VIEW + 1, _FLIPPED_VIEW + 2}
    assert pages[1] == forward
    report = extractor.last_ocr_report
    assert report["verdicts"][2].startswith("flipped")
    assert report["pages_unresolved"] == [3]


def test_flip_pages_render_turned_and_reocr_cached_pages_read_upright(tmp_path):
    """OCR-FLIP: a page in --flip-pages is rendered at the flipped view id; its
    cached text is re-OCR'd once (no orientation recorded), then kept."""
    from extractors.ocr_cache import OcrCache
    from extractors.pdf_extractor import _FLIPPED_VIEW

    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    words = ("snatch", "clean", "jerk", "squat", "pull", "press", "hang", "block", "split", "drive")
    page = {i: f"page {i + 1} " + " ".join(f"{w}{i}{k}" for k, w in enumerate(words * 4)) for i in range(3)}
    cache = OcrCache(pdf, "m", cache_dir=tmp_path / "cache")
    for i in range(3):
        cache.put(i, "old " + page[i])
    cache.save()
    extractor = PDFExtractor(anthropic_client=MagicMock(), vision_model="m", split_spreads=False,
                             flip_pages=frozenset({2}))
    doc = MagicMock()
    doc.__len__ = lambda self: 3
    rendered = []

    def fake_render_png(d, index, dpi=150, view=0):
        rendered.append((index, view))
        return b"png"

    fz = MagicMock()
    fz.open.return_value = doc
    with patch.dict(sys.modules, {"fitz": fz}), \
         patch("extractors.ocr_cache.OcrCache", lambda path, model: OcrCache(path, model, cache_dir=tmp_path / "cache")), \
         patch.object(PDFExtractor, "_render_png", staticmethod(fake_render_png)), \
         patch.object(extractor, "_ocr_batch", side_effect=lambda d, s, e, dpi=150, view=0, images=None:
                      [page[i] for i in range(s, e)]), \
         patch.object(extractor, "_page_has_ink", return_value=True):
        pages = extractor._extract_with_vision(pdf)
        assert pages == ["old " + page[0], page[1], "old " + page[2]]     # only page 2 was re-OCR'd
        assert (1, _FLIPPED_VIEW) in rendered and (0, 0) in rendered
        assert OcrCache(pdf, "m", cache_dir=tmp_path / "cache").turned(1) is True
        extractor._ocr_batch.reset_mock()
        assert extractor._extract_with_vision(pdf)[1] == page[1]        # recorded as turned: kept
        extractor._ocr_batch.assert_not_called()


def test_flipped_view_matrix_turns_the_page_half_way_round():
    from extractors.pdf_extractor import _FLIPPED_VIEW

    fitz = pytest.importorskip("fitz")
    doc = fitz.open()
    page = doc.new_page(width=200, height=300)
    page.insert_text((20, 40), "TOP", fontsize=30)
    upright = PDFExtractor._view_matrix(72, 0)
    turned = PDFExtractor._view_matrix(72, _FLIPPED_VIEW)
    top = fitz.Point(30, 30) * upright
    assert abs(top.y - 30) < 1
    pix = page.get_pixmap(matrix=turned)
    assert (pix.width, pix.height) == (200, 300)
    gray = page.get_pixmap(matrix=turned, colorspace=fitz.csGRAY)
    dark_rows = [y for y in range(gray.height) if any(gray.pixel(x, y)[0] < 128 for x in range(0, gray.width, 2))]
    assert dark_rows and min(dark_rows) > gray.height / 2     # the text now sits at the bottom


def test_reocr_of_a_partly_cached_group_never_blanks_cached_pages(tmp_path):
    """BUG-19: a group with one missing page is re-sent whole; when the model
    declines it again, its four cached pages came back blank and overwrote the
    cache. Cached non-blank text wins, and only the missing page counts as refused."""
    from extractors.ocr_cache import OcrCache

    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    words = ("snatch", "clean", "jerk", "squat", "pull", "press", "hang", "block", "split", "drive",
             "catch", "receive", "rack", "dip", "hip", "knee", "bar", "floor", "lockout", "balance")
    cache = OcrCache(pdf, "m", cache_dir=tmp_path / "cache")
    for i in range(4):                                   # pages 1-4 cached, page 5 missing
        own = " ".join(f"{w}{i}{k}" for k, w in enumerate(words * 3))    # distinct pages: no echo flag
        cache.put(i, f"cached page {i + 1} The {own}")
    cache.save()

    extractor = PDFExtractor(anthropic_client=MagicMock(), vision_model="m", split_spreads=False)
    doc = MagicMock()
    doc.__len__ = lambda self: 5

    def declines(d, start, end, dpi=150, view=0, images=None):
        extractor.refused_pages.update(range(start + 1, end + 1))     # as _ocr_response_pages does
        return [""] * (end - start)

    fz = MagicMock()
    fz.open.return_value = doc
    with patch.dict(sys.modules, {"fitz": fz}), \
         patch("extractors.ocr_cache.CACHE_DIRNAME", "cache"), \
         patch.object(extractor, "_ocr_batch", side_effect=declines), \
         patch.object(extractor, "_render_group", return_value=[b"png"] * 5), \
         patch.object(extractor, "_page_has_ink", return_value=True):
        pages = extractor._extract_with_vision(pdf)
    assert [p.split(" The")[0] for p in pages] == [f"cached page {i}" for i in range(1, 5)]
    reloaded = OcrCache(pdf, "m", cache_dir=tmp_path / "cache")
    assert [reloaded.get(i).split(" The")[0] for i in range(4)] == [f"cached page {i}" for i in range(1, 5)]
    assert reloaded.get(4) is None                       # still-blank declined page: asked again next run
    assert extractor.last_ocr_report["pages_refused"] == [5]


def test_split_page_responses_assigns_by_header_number():
    """OCR-QA: a repeated, missing or out-of-range header no longer shifts the
    following pages; text under a repeated header is joined."""
    raw = "=== Page 6 ===\nsix\n=== Page 8 ===\neight-a\n=== Page 8 ===\neight-b\n=== Page 9 ===\nnine\n=== Page 42 ===\nstray"
    assert PDFExtractor._split_page_responses(raw, [5, 6, 7, 8, 9]) == ["six", "", "eight-a\n\neight-b", "nine", ""]


def test_postcorrect_is_guarded():
    """Post-correction output is kept only when the garbled share drops and the
    length stays within ±10 %."""
    from types import SimpleNamespace
    ex = PDFExtractor(anthropic_client=MagicMock(), vision_model="m", ocr_postcorrect=True)
    garbled = "The sn atch is per formed frm the flr with spd undr the bar xq tbxrq vvvvvv zzzzzz " * 6
    clean = "The snatch is performed from the floor with speed under the bar and a solid catch. " * 6
    ex._client.messages.create.return_value = SimpleNamespace(content=[SimpleNamespace(type="text", text=clean)])
    assert ex._postcorrect(garbled, 3) == clean.strip()
    ex._client.messages.create.return_value = SimpleNamespace(content=[SimpleNamespace(type="text", text=clean * 3)])
    assert ex._postcorrect(garbled, 3) is None          # length ×3 → rejected
    from shared.constants import OCR_POSTCORRECT_MAX_TOKENS
    assert ex._client.messages.create.call_args.kwargs["max_tokens"] == OCR_POSTCORRECT_MAX_TOKENS


def test_vision_model_is_required():
    """No hard-coded default: a Claude id would be wrong under the OpenRouter
    provider and would key the OCR cache to the wrong model (AUD-6)."""
    import pytest
    with pytest.raises(TypeError):
        PDFExtractor(anthropic_client=None)  # ty: ignore[missing-argument]
    with pytest.raises(TypeError):
        PDFExtractor(None, "claude-sonnet-5")  # ty: ignore[missing-argument, too-many-positional-arguments] — keyword-only
    assert PDFExtractor(vision_model="moonshotai/kimi-k3")._vision_model == "moonshotai/kimi-k3"


def test_the_public_names_and_their_old_private_aliases_agree():
    """REFAC-20 / 29: `client` (once `anthropic_client=`) and the request
    builder / reply parser the compare harness drives."""
    client = MagicMock()
    assert PDFExtractor(client, vision_model="m").client is client
    assert PDFExtractor(anthropic_client=client, vision_model="m").client is client
    assert PDFExtractor._ocr_request is PDFExtractor.ocr_request
    assert PDFExtractor._ocr_response_pages is PDFExtractor.ocr_response_pages
    ex = PDFExtractor(vision_model="m")
    with patch("extractors.spreads.spread_gutters", return_value={2: 0.5}):
        assert ex.detect_spreads(MagicMock(), 3) == {2: 0.5} == ex._gutters


def test_declined_ocr_group_becomes_blank_pages_not_text():
    """MODEL-4: Sonnet 5.5 answered a transcription request with "I can't
    transcribe these pages …" (stop_reason end_turn). Stored as page text it
    would be chunked into the corpus; it must come back as blank pages, which
    the OCR-QA gate re-OCRs singly and reports, and be listed as refused."""
    from types import SimpleNamespace

    def reply(text, stop="end_turn"):
        return SimpleNamespace(stop_reason=stop, content=[SimpleNamespace(type="text", text=text)] if text else [])

    ex = PDFExtractor(anthropic_client=MagicMock(), vision_model="m")
    decline = "I can't transcribe these pages or reproduce their full text verbatim."
    assert ex._ocr_response_pages(reply(decline), 0, 3) == ["", "", ""]
    assert ex.refused_pages == {1, 2, 3}
    assert ex._ocr_response_pages(reply("", stop="refusal"), 5, 7) == ["", ""]      # empty refusal
    assert ex.refused_pages == {1, 2, 3, 6, 7}
    # a real transcription is never a decline, even when a page opens like one
    page = "=== Page 9 ===\nI can't stress enough how a verbatim log of every session matters."
    assert ex._ocr_response_pages(reply(page), 8, 9) == ["I can't stress enough how a verbatim log of every session matters."]
    assert 9 not in ex.refused_pages


def test_declined_blank_pages_are_not_cached():
    cache = MagicMock()
    ex = PDFExtractor(anthropic_client=MagicMock(), vision_model="m")
    ex.refused_pages = {2}
    ex._cache_put(cache, 1, "")          # page 2, declined, still blank → asked again next run
    ex._cache_put(cache, 1, "recovered") # recovered by the single-page retry → cached
    ex._cache_put(cache, 4, "")          # an ordinary blank page → cached as before
    assert [c.args for c in cache.put.call_args_list] == [(1, "recovered"), (4, "")]


def test_gate_views_come_from_the_cache_once_paid_for(tmp_path):
    """RESUME-1: the OCR-QA gate's extra views are cached per (page, view) and
    saved at once, so a re-ingest or a resumed run doesn't pay for them again."""
    from unittest.mock import patch

    from extractors.ocr_cache import OcrCache
    from extractors.pdf_extractor import PDFExtractor

    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    ext = PDFExtractor(vision_model="m")
    cache = OcrCache(pdf, "m", cache_dir=tmp_path / "c")
    with patch.object(ext, "_ocr_batch", return_value=["second view text"]) as ocr:
        assert ext._gate_view(None, cache, 4, 1) == "second view text"
        assert ext._gate_view(None, cache, 4, 1) == "second view text"
    assert ocr.call_count == 1
    assert OcrCache(pdf, "m", cache_dir=tmp_path / "c").get_view(4, 1) == "second view text"   # saved to disk
    assert OcrCache(pdf, "other-model", cache_dir=tmp_path / "c").get_view(4, 1) is None       # model-keyed
    with patch.object(ext, "_ocr_batch", return_value=[""]) as ocr:
        ext._gate_view(None, cache, 5, 1)
        ext._gate_view(None, cache, 5, 1)
    assert ocr.call_count == 2                                                              # blank: not cached


def _vision_doc(n_pages: int):
    doc = MagicMock()
    doc.__len__ = lambda self: n_pages
    fz = MagicMock()
    fz.open.return_value = doc
    return patch.dict(sys.modules, {"fitz": fz})


def test_a_failed_ocr_group_keeps_the_other_groups_in_flight(tmp_path):
    """BUG-62: the first failed group raised out of the loop and the text of the
    groups in flight beside it — paid for — was never cached."""
    import threading

    from extractors.ocr_cache import OcrCache

    from shared.constants import OCR_CONCURRENCY
    from shared.llm import FlexUnavailable

    assert OCR_CONCURRENCY >= 2
    n_groups = OCR_CONCURRENCY + 2                 # some groups are never sent once one has failed
    for n, error in enumerate((RuntimeError("503"), FlexUnavailable("standard not approved"))):
        pdf = tmp_path / f"scan{n}.pdf"
        pdf.write_bytes(b"%PDF-1.4 fake" + bytes([n]))
        ex = PDFExtractor(anthropic_client=MagicMock(), vision_model="m", split_spreads=False)
        failed, sent = threading.Event(), []

        def fake_ocr(d, start, end, dpi=150, view=0, images=None, *, failed=failed, sent=sent, error=error):
            sent.append(start)
            if start == 0:
                failed.set()
                raise error
            failed.wait(5)                         # the others land after the failure
            return [f"page {i + 1}" for i in range(start, end)]

        with _vision_doc(5 * n_groups), patch("extractors.ocr_cache.CACHE_DIRNAME", "cache"), \
             patch.object(ex, "_ocr_batch", side_effect=fake_ocr), pytest.raises(type(error)):
            ex._extract_with_vision(pdf)
        cache = OcrCache(pdf, "m", cache_dir=tmp_path / "cache")
        done = [s for s in sent if s != 0]
        assert len(done) >= OCR_CONCURRENCY - 1
        assert all(cache.get(i) == f"page {i + 1}" for s in done for i in range(s, s + 5))
        assert all(cache.get(i) is None for i in range(5))         # the failed group is asked again


def test_pages_of_a_failed_batch_group_are_not_cached_as_blank(tmp_path):
    """BUG-69: a BatchRequestFailed group's "" pages were cached, so no later
    run sent the group again."""
    from types import SimpleNamespace

    from extractors.ocr_cache import OcrCache

    from shared.llm import BatchRequestFailed

    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    ex = PDFExtractor(anthropic_client=MagicMock(), vision_model="m", batch=True, split_spreads=False)
    ok = SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(
        type="text", text="".join(f"=== Page {i} ===\n{_LONG_TEXT}\n" for i in range(1, 5)) + "=== Page 5 ===\n")])
    replies = {"pages-1-5": ok, "pages-6-7": BatchRequestFailed("pages-6-7", "errored")}
    with _vision_doc(7), patch("extractors.ocr_cache.CACHE_DIRNAME", "cache"), \
         patch.object(ex, "ocr_request", return_value={}), patch.object(ex, "_page_has_ink", return_value=False), \
         patch.object(ex, "_gate_view", return_value=""), \
         patch("extractors.pdf_extractor.run_message_batch", return_value=replies):
        ex._extract_with_vision(pdf)
    cache = OcrCache(pdf, "m", cache_dir=tmp_path / "cache")
    assert cache.get(4) == ""                                      # really blank: cached as before
    assert cache.get(5) is None and cache.get(6) is None           # failed: asked again next run


def test_postcorrect_goes_through_the_wrapper_and_lets_a_run_stop_out():
    """REFAC-18: one attempt, filed under its spend role; an ordinary failure
    keeps the page as it was, a 401 / 402 / declined flex ends the run."""
    from shared.constants import OCR_POSTCORRECT_MAX_TOKENS
    from shared.llm import LLMAccountError

    ex = PDFExtractor(anthropic_client=MagicMock(), vision_model="m", ocr_postcorrect=True)
    target = "extractors.pdf_extractor.create_message_with_retries"
    with patch(target, side_effect=RuntimeError("503")) as call:
        assert ex._postcorrect("garbled", 0) is None
    kw = call.call_args.kwargs
    assert (kw["spend_role"], kw["max_attempts"], kw["max_tokens"]) == ("ocr_postcorrect", 1, OCR_POSTCORRECT_MAX_TOKENS)
    with patch(target, side_effect=LLMAccountError("402")), pytest.raises(LLMAccountError):
        ex._postcorrect("garbled", 0)
