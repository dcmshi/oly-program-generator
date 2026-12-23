# extractors/pdf_extractor.py
"""
Extracts text from PDF files.

Fallback chain:
  1. PyMuPDF (fitz)     — fast, handles most text-layer PDFs
  2. pdfplumber         — better layout handling for complex PDFs
  3. vision OCR         — for image-only / scanned PDFs, through the vision model
                          role (`settings.vision_model`; no local OCR needed)

Most weightlifting programming books are text-based, so PyMuPDF handles the
majority of cases. The vision fallback is used for scanned Soviet-era books
(e.g. Laputin) where no text layer exists.
"""

import base64
import json
import logging
import re
from pathlib import Path

from shared.constants import (
    OCR_CONCURRENCY,
    OCR_FIRST_VIEW_DPI,
    OCR_GARBLED_RATIO_MAX,
    OCR_MAX_TOKENS,
    OCR_MIN_PAGE_CHARS,
    OCR_PAGES_PER_REQUEST,
    OCR_POSTCORRECT_MAX_TOKENS,
    OCR_REQUEST_ATTEMPTS,
    OCR_REQUEST_TIMEOUT_S,
    OCR_SECOND_VIEW_DPI,
    OCR_VIEW_ROTATIONS_DEG,
    PDF_TEXT_LAYER_MIN_CHARS,
)
from shared.llm import (
    BatchRequestFailed,
    LLMRefusal,
    create_message_growing,
    create_message_with_retries,
    is_refusal,
    message_text,
    run_message_batch,
    thinking_kwargs,
)

logger = logging.getLogger(__name__)

# OCR-FLIP: gate views at or above this id render the page rotated 180° (plus
# the usual slight rotation of view id − _FLIPPED_VIEW), for a page that came
# back reading upside down. Distinct ids keep them apart in the OCR cache.
_FLIPPED_VIEW = 10


class PDFExtractor:
    """Extract text from PDFs with a three-stage fallback chain."""

    def __init__(self, client=None, *, vision_model: str, anthropic_client=None,
                 batch: bool = False, ocr_cache: bool = True, force_vision: bool = False,
                 ocr_postcorrect: bool = False, postcorrect_model: str | None = None,
                 split_spreads: bool = True, blank_pages: frozenset[int] = frozenset(),
                 flip_pages: frozenset[int] = frozenset()):
        """
        Args:
            client:           Optional LLM client (`shared.llm.create_llm_client`). When
                              provided, used as a last-resort OCR fallback for
                              image-only PDFs. `anthropic_client=` is its old name.
            vision_model:    Model id for vision OCR — required, pass
                              `settings.vision_model` (no hard-coded default: a
                              Claude id is wrong under the OpenRouter provider,
                              and it also keys the OCR cache).
            batch:            Send every page group of the document as one Message
                              Batch (half price, COST-1) instead of sequential calls.
            ocr_cache:        Reuse page text from sources/.ocr_cache/<sha256>.json
                              and write new pages back (ING-M5).
            force_vision:     Skip the text layer and OCR every page. For scans
                              whose embedded OCR is one block per line (paragraphs
                              lost) or full of spaced digits ("1 9 7 3").
            ocr_postcorrect:  After the views agree, send a page that is still
                              garbled to a text model for OCR error correction
                              (ICDAR 2026 HIPE-OCRepair setting). Guarded: the
                              corrected text is kept only if the garbled share
                              drops and the length stays within ±10 %. Off by
                              default — post-correction can also hallucinate.
            split_spreads:    In a scan of open-book spreads, send each page with
                              a gutter as a left and a right half image
                              (extractors/spreads.py, OCR-ROLE part 2b). Pages
                              already in the OCR cache are not re-OCR'd.
            blank_pages:      1-based pages a person has checked and found to carry
                              no text (photo plates, chapter-opener photos, a back
                              cover). The gate counts an inked page that every view
                              reads as blank as unresolved; a page listed here is
                              excused only when its final text is still under
                              OCR_MIN_PAGE_CHARS — a listed page that produced text
                              stays unresolved. Excused pages go to the report as
                              `pages_declared_blank`.
            flip_pages:       1-based pages scanned upside down (OCR-FLIP): rendered
                              turned 180° for every view. A cached page listed here
                              is re-OCR'd once unless the cache records it was read
                              turned. Vorobyev's scanner marked each such page
                              /Rotate 270 — the model read some of them reversed.
        """
        self._client = client if client is not None else anthropic_client
        self._vision_model = vision_model
        self._batch = batch
        self._ocr_cache = ocr_cache
        self._force_vision = force_vision
        self._ocr_postcorrect = ocr_postcorrect
        self._postcorrect_model = postcorrect_model
        self._split_spreads = split_spreads
        self._blank_pages = frozenset(blank_pages)
        self._flip = frozenset(p - 1 for p in flip_pages)      # 0-based
        self._gutters: dict[int, float] = {}       # page index → gutter fraction, for the current document
        self.heartbeat = None            # optional callable(pages_done, pages_total) — set by the pipeline per run
        self.last_ocr_report: dict | None = None   # OCR-QA report of the last _extract_with_vision
        self.refused_pages: set[int] = set()        # 1-based pages a model declined to transcribe
        self._failed_pages: set[int] = set()        # 1-based pages of batch groups that came back without a reply

    @property
    def client(self):
        """The LLM client vision OCR goes through, or None."""
        return self._client

    def extract(self, path: Path, max_pages: int = 0) -> list[str]:
        """Extract text from a PDF, returning a list of page texts.

        Returns one string per page (empty pages are omitted).
        Falls back through the chain until enough text is found.

        Args:
            max_pages: If > 0, only process the first N pages (useful for test runs).
        """
        if self._force_vision:
            if not self._client:
                raise ValueError("force_vision needs an LLM client (pass --vision)")
            logger.info("force_vision: skipping the text layer, OCR-ing every page")
            pages = self._extract_with_vision(path, max_pages=max_pages)
            logger.info(f"Extracted {len(pages)} pages, {sum(len(p) for p in pages):,} total characters")
            return pages
        # Each stage is guarded so a raised exception (corrupt xref, encrypted
        # PDF, …) falls THROUGH to the next stage instead of aborting the run —
        # the chain was previously only a low-yield chain, not an error chain (I-M7).
        try:
            pages = self._extract_with_pymupdf(path)
        except Exception as e:
            logger.warning(f"PyMuPDF extraction failed ({type(e).__name__}: {e}) — trying pdfplumber...")
            pages = []
        if max_pages:
            pages = pages[:max_pages]

        total_chars = sum(len(p) for p in pages)
        if total_chars < PDF_TEXT_LAYER_MIN_CHARS:
            logger.warning(
                f"PyMuPDF extracted only {total_chars} chars from {len(pages)} pages — "
                "trying pdfplumber..."
            )
            try:
                pages = self._extract_with_pdfplumber(path)
            except Exception as e:
                logger.warning(f"pdfplumber extraction failed ({type(e).__name__}: {e})")
                pages = []
            if max_pages:
                pages = pages[:max_pages]

        total_chars = sum(len(p) for p in pages)
        if total_chars < PDF_TEXT_LAYER_MIN_CHARS:
            if self._client:
                logger.warning(
                    f"pdfplumber also extracted only {total_chars} chars — "
                    f"falling back to vision OCR ({self._vision_model})..."
                )
                pages = self._extract_with_vision(path, max_pages=max_pages)
            else:
                logger.warning(
                    f"pdfplumber also extracted only {total_chars} chars. "
                    "This appears to be a scanned PDF. "
                    "Pass an LLM client to PDFExtractor (pipeline --vision) to enable vision OCR."
                )

        total_chars = sum(len(p) for p in pages)
        logger.info(f"Extracted {len(pages)} pages, {total_chars:,} total characters")
        return pages

    # ── Stage 1: PyMuPDF ─────────────────────────────────────

    @staticmethod
    def _extract_with_pymupdf(path: Path) -> list[str]:
        """Primary extraction using PyMuPDF (fast, handles most PDFs).

        Uses ``get_text("blocks")`` rather than ``"text"``: plain-text mode
        separates blocks with a single ``\\n``, so the chunker (which splits
        paragraphs on ``\\n\\n``) saw every page as one paragraph and chunk = page
        for all five PyMuPDF sources (RAG-H1). Text blocks (type 0) are joined
        with a blank line; image blocks are skipped; line-end hyphenation inside
        a block is repaired.
        """
        import fitz

        from extractors.page_text import dehyphenate
        doc = fitz.open(str(path))
        pages = []
        for page in doc:
            blocks = [
                dehyphenate(b[4].strip())
                for b in page.get_text("blocks")
                if len(b) > 6 and b[6] == 0 and str(b[4]).strip()
            ]
            text = "\n\n".join(blocks)
            if text.strip():
                pages.append(text)
        doc.close()
        return pages

    # ── Stage 2: pdfplumber ───────────────────────────────────

    @staticmethod
    def _extract_with_pdfplumber(path: Path) -> list[str]:
        """Fallback extraction using pdfplumber (better for complex layouts).

        ``layout=True`` keeps the vertical whitespace between paragraphs, which
        becomes the ``\\n\\n`` the chunker needs; the horizontal padding it adds
        is collapsed again.
        """
        import pdfplumber

        from extractors.page_text import dehyphenate
        pages = []
        with pdfplumber.open(str(path)) as pdf:
            for page in pdf.pages:
                text = page.extract_text(layout=True) or ""
                text = re.sub(r"[ \t]{2,}", " ", text)
                text = "\n".join(ln.strip() for ln in text.splitlines())
                text = re.sub(r"\n{3,}", "\n\n", text)
                if text.strip():
                    pages.append(dehyphenate(text.strip()))
        return pages

    # ── Stage 3: vision OCR ───────────────────────────────────

    def detect_spreads(self, doc, n_pages: int) -> dict[int, float]:
        """Find the two-page spreads among the first `n_pages` pages of `doc` and
        render those pages as a left and a right half from here on. Returns
        {page index: gutter fraction}."""
        from extractors.spreads import spread_gutters
        self._gutters = spread_gutters(doc, n_pages)
        return self._gutters

    def _extract_with_vision(self, path: Path, max_pages: int = 0) -> list[str]:
        """OCR through the vision model: renders each page as a PNG and sends
        groups of OCR_PAGES_PER_REQUEST pages, OCR_CONCURRENCY at a time.

        Args:
            max_pages: If > 0, only OCR the first N pages.
        """
        import fitz

        doc = fitz.open(str(path))
        n_pages = len(doc)
        if max_pages:
            n_pages = min(n_pages, max_pages)
        self._gutters = {}
        if self._split_spreads:
            if self.detect_spreads(doc, n_pages):
                logger.info(f"Vision OCR: {len(self._gutters)} of {n_pages} pages are two-page spreads — "
                            f"each is sent as a left and a right half")

        # ING-M5: pages already transcribed for this exact file + model come
        # from the cache; only page groups with a missing page go to the model.
        self.refused_pages = set()
        self._failed_pages = set()
        cache = None
        if self._ocr_cache:
            from extractors.ocr_cache import OcrCache
            cache = OcrCache(path, self._vision_model)
        pages: dict[int, str] = {i: text for i in range(n_pages) if cache and (text := cache.get(i)) is not None
                                 and (i not in self._flip or cache.turned(i) is not None)}
        if stale := sorted(i + 1 for i in self._flip if i < n_pages and cache and cache.get(i) is not None
                           and cache.turned(i) is None):
            logger.info(f"Vision OCR: {len(stale)} cached page(s) listed in --flip-pages were read upright — "
                        f"re-OCR'd turned 180°")
        # A group is re-sent whole when one of its pages is missing, so its
        # cached pages come back again — blank when the model declines or drops
        # them this time. A cached non-blank page always wins (BUG-19).
        cached_text = {i: t for i, t in pages.items() if t.strip()}

        def keep_cached(start: int, texts: list[str]) -> list[str]:
            kept = []
            for i, text in zip(range(start, start + len(texts)), texts, strict=True):
                if i in cached_text:
                    self.refused_pages.discard(i + 1)    # nothing lost on this page
                    text = cached_text[i]
                kept.append(text)
            return kept

        groups = [
            (start, min(start + OCR_PAGES_PER_REQUEST, n_pages))
            for start in range(0, n_pages, OCR_PAGES_PER_REQUEST)
            if any(i not in pages for i in range(start, min(start + OCR_PAGES_PER_REQUEST, n_pages)))
        ]
        logger.info(
            f"Vision OCR: {n_pages} pages, {len(pages)} from cache, "
            f"{len(groups)} group(s) of {OCR_PAGES_PER_REQUEST} to transcribe"
        )

        fresh: list[tuple[int, str]] = []
        if groups and self._batch:
            texts = self._ocr_groups_batched(doc, groups)
            offset = 0
            for start, end in groups:
                fresh.extend(zip(range(start, end), keep_cached(start, texts[offset:offset + end - start]),
                                 strict=True))
                offset += end - start
        elif groups:
            # OCR-PERF: groups are independent requests, so OCR_CONCURRENCY of
            # them are in flight at once (a 150-page scan went from ~25 min to
            # ~7). Pages are rendered on the main thread as each slot frees up
            # (PyMuPDF is not thread-safe); results are cached and reported as
            # they complete, in completion order.
            from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

            from processors.progress import Progress
            progress = Progress(n_pages, logger, label="OCR page", every=OCR_PAGES_PER_REQUEST)
            done_pages = len(pages)
            pending_groups = list(groups)
            in_flight = {}
            # A failed group ends the document, but only after the groups already
            # in flight are in and cached: they are paid for (BUG-62). No new
            # group is sent once one has failed.
            error: BaseException | None = None
            with ThreadPoolExecutor(max_workers=OCR_CONCURRENCY) as pool:
                def submit_next():
                    start, end = pending_groups.pop(0)
                    images = self._render_group(doc, start, end)
                    in_flight[pool.submit(self._ocr_batch, None, start, end, OCR_FIRST_VIEW_DPI, 0, images)] = (start, end)

                while pending_groups and len(in_flight) < OCR_CONCURRENCY:
                    submit_next()
                while in_flight:
                    finished, _ = wait(list(in_flight), return_when=FIRST_COMPLETED)
                    for fut in finished:
                        start, end = in_flight.pop(fut)
                        try:
                            texts = fut.result()         # raises after the group's own retries
                        except BaseException as e:       # an LLMRunStop (402, declined flex) too
                            logger.error(f"Vision OCR: pages {start + 1}–{end} failed ({type(e).__name__}: {e}) — "
                                         f"stopping once the {len(in_flight)} group(s) in flight are in")
                            # a run stop outranks an ordinary error: it must reach the caller as one
                            if error is None or (isinstance(error, Exception) and not isinstance(e, Exception)):
                                error = e
                            continue
                        batch_texts = keep_cached(start, texts)
                        fresh.extend(zip(range(start, end), batch_texts, strict=True))
                        done_pages += end - start
                        progress.tick(done_pages, f"({sum(len(t) for t in batch_texts):,} chars in pages {start + 1}–{end})")
                        if cache is not None:            # save per group: a killed run keeps its pages
                            for i, text in zip(range(start, end), batch_texts, strict=True):
                                self._cache_put(cache, i, text)
                            cache.save()
                        if self.heartbeat is not None:   # liveness in ingestion_runs without watching spend
                            try:
                                self.heartbeat(done_pages, n_pages)
                            except Exception as e:       # noqa: BLE001
                                logger.debug(f"heartbeat failed: {e}")
                        if pending_groups and error is None:
                            submit_next()
            if error is not None:
                raise error
        for i, text in fresh:
            pages[i] = text
            if cache is not None:
                self._cache_put(cache, i, text)
        if cache is not None and fresh:         # a paid batch is on disk before the gate can fail
            cache.save()

        # OCR quality gate (OCR-QA). No reference exists for a scan, so every
        # page is scored on signals that need none (processors/ocr_quality.py:
        # blank, short against neighbours, echo of the previous page, garbled
        # or non-ASCII share) and each suspect is re-OCR'd on its own as a second
        # view at another zoom; the two views are kept where they agree and the
        # page stays flagged where they don't. Roman pp. 86–90 were stored blank
        # on 2026-09-20 with only a warning — this is what turns that into a
        # recovery, and into a page list in the run stats when it can't recover.
        # The second-view calls are single synchronous requests, so the gate
        # runs for --batch documents too.
        self.last_ocr_report = None
        from processors.ocr_quality import (
            assess_pages,
            choose_view,
            garbled_ratio,
            reads_upside_down,
            resolve_views,
            summarize,
        )
        texts = [pages.get(i, "") for i in range(n_pages)]
        ink = [self._page_has_ink(doc, i) for i in range(n_pages)]
        qualities = assess_pages(texts, ink)
        suspects = [q for q in qualities if q.suspect]
        if suspects:
            logger.warning(f"Vision OCR: {len(suspects)} suspect page(s) after the group pass — "
                           f"second view at {OCR_SECOND_VIEW_DPI} DPI: "
                           f"{[(q.index + 1, q.reasons[0]) for q in suspects][:12]}")
        verdicts: dict[int, str] = {}
        for q in suspects:
            if reads_upside_down(texts[q.index]):
                # OCR-FLIP: the scan is upside down, so the first view is real
                # words in reverse order and any unrotated view would agree with
                # it. Two views rotated 180° replace it — only when they agree
                # with each other and no longer read reversed.
                turn = q.index not in self._flip           # a listed page read reversed was upright after all
                flipped = [self._gate_view(doc, cache, q.index, v + _FLIPPED_VIEW * turn) for v in (1, 2)]
                text, agreement, verdict = choose_view(*flipped)
                if verdict == "disagree" or reads_upside_down(text):
                    text, verdict = texts[q.index], "disagree"
                else:
                    verdict = "flipped"
                verdicts[q.index + 1] = f"{verdict} ({agreement:.2f})"
                if text != texts[q.index]:
                    pages[q.index] = text
                    fresh.append((q.index, text))
                    if cache is not None:
                        cache.put(q.index, text, turned=turn)
                continue
            second = self._gate_view(doc, cache, q.index, self._oriented(q.index, 1))
            text, agreement, verdict = choose_view(texts[q.index], second)
            if verdict == "disagree":
                # tie-break with a third independent view: keep the pair that agrees
                third = self._gate_view(doc, cache, q.index, self._oriented(q.index, 2))
                text, agreement, verdict = resolve_views([texts[q.index], second, third])
            if verdict != "disagree" and self._ocr_postcorrect and garbled_ratio(text) > OCR_GARBLED_RATIO_MAX:
                text = self._postcorrect(text, q.index) or text
            verdicts[q.index + 1] = f"{verdict} ({agreement:.2f})"
            if text != texts[q.index]:
                pages[q.index] = text
                fresh.append((q.index, text))
                if cache is not None:
                    cache.put(q.index, text, turned=True if q.index in self._flip else None)
        report = summarize(qualities)
        report["verdicts"] = verdicts
        report["pages_refused"] = sorted(self.refused_pages)
        unresolved = sorted(
            p for p, v in verdicts.items() if v.startswith("disagree") or not pages.get(p - 1, "").strip()
        )
        declared = [p for p in unresolved
                    if p in self._blank_pages and len(pages.get(p - 1, "").strip()) < OCR_MIN_PAGE_CHARS]
        report["pages_declared_blank"] = declared
        report["pages_unresolved"] = [p for p in unresolved if p not in declared]
        if declared:
            logger.info(f"Vision OCR: {len(declared)} page(s) declared blank (--blank-pages) and excused: {declared}")
        self.last_ocr_report = report
        if cache is not None:                       # sits beside the page cache for ocr_audit.py
            report_path = cache.path.with_suffix(".report.json")
            report_path.write_text(json.dumps(report, indent=1), encoding="utf-8")
        if report["pages_unresolved"]:
            logger.error(f"Vision OCR: {len(report['pages_unresolved'])} page(s) unresolved after the second view "
                         f"(blank or the views disagree) — check these in the scan: {report['pages_unresolved']}")
        elif suspects:
            logger.info(f"  Vision OCR: all {len(suspects)} suspect page(s) resolved by the second view")
        if cache is not None and fresh:
            cache.save()
            logger.info(f"  OCR cache: {len(cache)} page(s) stored at {cache.path}")

        doc.close()
        return [pages[i] for i in range(n_pages) if pages.get(i, "").strip()]

    def _gate_view(self, doc, cache, index: int, view: int) -> str:
        """One extra OCR view of a suspect page for the quality gate — from the
        cache when an earlier run already paid for it (RESUME-1). A non-blank
        view is cached and saved at once, so an abort mid-gate keeps it."""
        if cache is not None:
            hit = cache.get_view(index, view)
            if hit is not None:
                return hit
        text = self._ocr_batch(doc, index, index + 1, dpi=OCR_SECOND_VIEW_DPI, view=view)[0]
        if cache is not None and text.strip():
            cache.put_view(index, view, text)
            cache.save()
        return text

    def _cache_put(self, cache, index: int, text: str) -> None:
        """Cache a page — except a blank one the model declined or whose batch
        request failed (BUG-69), so the next run asks again."""
        if text.strip() or index + 1 not in self.refused_pages | self._failed_pages:
            cache.put(index, text, turned=True if index in self._flip else None)

    def _oriented(self, index: int, view: int) -> int:
        """The view id that renders `index` the right way up: a page listed in
        --flip-pages is turned 180° (view + _FLIPPED_VIEW)."""
        return view + _FLIPPED_VIEW if index in self._flip and view < _FLIPPED_VIEW else view

    def _ocr_groups_batched(self, doc, groups: list[tuple[int, int]]) -> list[str]:
        """OCR every page group through one Message Batch (COST-1).

        A group whose request failed yields empty pages and a warning — the
        same outcome as an unparseable synchronous reply — rather than
        aborting the document. Those pages go into `_failed_pages`, which
        `_cache_put` never stores as blank.
        """
        requests = {
            f"pages-{start + 1}-{end}": self.ocr_request(doc, start, end)
            for start, end in groups
        }
        # A group that stops on max_tokens is re-sent with a doubled budget
        # (up to LLM_MAX_TOKENS_CEILING) in a follow-up batch — five dense
        # pages overran 8,192 twice on the 2026-09-20 Medvedev run.
        responses = run_message_batch(self._client, requests, label="Vision OCR", spend_role="ocr")
        pages: list[str] = []
        for start, end in groups:
            response = responses.get(f"pages-{start + 1}-{end}")
            if isinstance(response, BatchRequestFailed) or response is None:
                logger.warning(f"Vision OCR: pages {start + 1}–{end} failed in batch: {response}")
                self._failed_pages.update(range(start + 1, end + 1))
                pages.extend([""] * (end - start))
                continue
            texts = self.ocr_response_pages(response, start, end)
            pages.extend(texts)
            logger.info(
                f"  Vision OCR: pages {start + 1}–{end} done ({sum(len(t) for t in texts):,} chars)"
            )
        return pages

    def _ocr_batch(self, doc, start: int, end: int, dpi: int = OCR_FIRST_VIEW_DPI, view: int = 0,
                   images: list[bytes | tuple[bytes, bytes]] | None = None) -> list[str]:
        """Send one page group to the vision model and return the text per page."""
        response = create_message_growing(
            self._client, spend_role="ocr", label=f"Vision OCR pages {start + 1}–{end}",
            max_attempts=OCR_REQUEST_ATTEMPTS, timeout=OCR_REQUEST_TIMEOUT_S,
            **self.ocr_request(doc, start, end, dpi=dpi, view=view, images=images),
        )
        return self.ocr_response_pages(response, start, end)

    def ocr_response_pages(self, response, start: int, end: int) -> list[str]:
        """Per-page texts from one reply to `ocr_request` — the one parser of the
        sync and batch paths and of `ocr_model_compare` (REFAC-29). Pages the
        model declined come back blank and go into `refused_pages`."""
        # Both paths already re-sent with a doubled budget up to the ceiling;
        # a reply still stopping on max_tokens has lost its tail pages —
        # surface it loudly rather than embedding partial/blank pages (I-H2).
        if getattr(response, "stop_reason", None) == "max_tokens":
            logger.warning(
                f"Vision OCR: response still hit max_tokens at the ceiling for "
                f"pages {start + 1}–{end}; text is truncated — use a smaller "
                f"OCR_PAGES_PER_REQUEST (currently {OCR_PAGES_PER_REQUEST})."
            )

        # A declined group (stop_reason 'refusal', or a decline written as the
        # answer — "I can't transcribe these pages …" with no page headers)
        # becomes blank pages, never page text: the OCR-QA gate then re-OCRs
        # each page alone and reports the ones still unresolved (MODEL-4).
        try:
            raw = message_text(response)
        except LLMRefusal:
            raw = None
        if raw is None or ("=== Page" not in raw and is_refusal(response, raw)):
            logger.warning(f"Vision OCR: the model declined pages {start + 1}–{end} "
                           f"({(raw or 'stop_reason=refusal').strip()[:120]!r}) — treated as blank")
            self.refused_pages.update(range(start + 1, end + 1))
            return [""] * (end - start)
        # A half-spread image keeps the printed line breaks, hyphenation
        # included ("dumb-\nbell" — 17 words on Kono p. 89); join_pages only
        # re-attaches words split across pages, so rejoin them here, as the
        # text-layer extractors do per block (OCR-ROLE 2b).
        from extractors.page_text import dehyphenate
        return [dehyphenate(t) for t in self._split_page_responses(raw, list(range(start, end)))]

    @staticmethod
    def _render_png(doc, index: int, dpi: int = OCR_FIRST_VIEW_DPI, view: int = 0) -> bytes:
        """Render one page. `view` > 0 applies a small geometric transform (a
        different zoom and a slight rotation) so a re-transcription is an
        independent probe of the same page, not a re-run of the same pixels
        (risk-controlled VLM OCR, arXiv 2603.19790)."""
        return doc[index].get_pixmap(matrix=PDFExtractor._view_matrix(dpi, view)).tobytes("png")

    @staticmethod
    def _view_matrix(dpi: int, view: int):
        """Render matrix for a view: zoom, plus a slight rotation for a gate
        view, plus a half turn for a flipped one (view ≥ _FLIPPED_VIEW)."""
        import fitz
        mat = fitz.Matrix(dpi / 72, dpi / 72)
        if view >= _FLIPPED_VIEW:
            mat = mat.prerotate(180)
            view -= _FLIPPED_VIEW
        if view:
            mat = mat.prerotate(OCR_VIEW_ROTATIONS_DEG[(view - 1) % len(OCR_VIEW_ROTATIONS_DEG)])
        return mat

    @staticmethod
    def _page_has_ink(doc, index: int) -> bool:
        """Cheap blank-page test on a 30-DPI grayscale render: any pixel darker
        than mid-grey on more than 0.2 % of the page."""
        import fitz
        pix = doc[index].get_pixmap(matrix=fitz.Matrix(30 / 72, 30 / 72), colorspace=fitz.csGRAY)
        dark = sum(1 for b in pix.samples if b < 128)
        return dark > 0.002 * len(pix.samples)

    def _postcorrect(self, text: str, index: int) -> str | None:
        """LLM OCR post-correction with an acceptance guard (see __init__)."""
        from processors.ocr_quality import garbled_ratio
        model = self._postcorrect_model or self._vision_model
        if self._client is None:   # only reached on the vision path, which needs a client
            return None
        try:
            response = create_message_with_retries(
                self._client, spend_role="ocr_postcorrect", max_attempts=1,      # optional step — one try
                model=model, max_tokens=OCR_POSTCORRECT_MAX_TOKENS,
                **thinking_kwargs(model, "disabled"),
                messages=[{"role": "user", "content": (
                    "The text below is OCR output from a scanned book page and contains recognition errors. "
                    "Correct ONLY obvious OCR errors (broken words, wrong characters, spaced digits). "
                    "Do not add, remove, reorder or paraphrase anything; keep all numbers and line breaks. "
                    "Return only the corrected text.\n\n" + text
                )}],
            )
            fixed = message_text(response).strip()
        except Exception as e:                       # noqa: BLE001 — never fail a page on post-correction (a run stop still propagates)
            logger.warning(f"Vision OCR: post-correction of page {index + 1} failed: {e}")
            return None
        before, after = garbled_ratio(text), garbled_ratio(fixed)
        ratio = len(fixed) / max(1, len(text))
        if after < before and 0.9 <= ratio <= 1.1:
            logger.info(f"  Vision OCR: page {index + 1} post-corrected (garbled {before:.0%} → {after:.0%})")
            return fixed
        logger.info(f"  Vision OCR: page {index + 1} post-correction rejected (garbled {before:.0%} → {after:.0%}, length ×{ratio:.2f})")
        return None

    def _render_group(self, doc, start: int, end: int, dpi: int = OCR_FIRST_VIEW_DPI,
                      view: int = 0) -> list[bytes | tuple[bytes, bytes]]:
        """PNGs for one page group — always on the main thread (PyMuPDF documents
        are not thread-safe); the request itself can then go to a worker. A
        two-page spread is a (left, right) pair split at its gutter."""
        views = {i: self._oriented(i, view) if view == 0 else view for i in range(start, end)}
        return [self._render_spread(doc, i, dpi, views[i]) if i in self._gutters
                else self._render_png(doc, i, dpi, views[i]) for i in range(start, end)]

    def _render_spread(self, doc, index: int, dpi: int, view: int) -> tuple[bytes, bytes]:
        """Left and right halves of a spread page, each at the full DPI."""
        import fitz
        page = doc[index]
        r = page.rect
        x = r.x0 + r.width * self._gutters[index]
        mat = self._view_matrix(dpi, view)
        halves = [page.get_pixmap(matrix=mat, clip=clip).tobytes("png")
                  for clip in (fitz.Rect(r.x0, r.y0, x, r.y1), fitz.Rect(x, r.y0, r.x1, r.y1))]
        if view >= _FLIPPED_VIEW:          # turned half way round, the right half reads first
            halves.reverse()
        return halves[0], halves[1]

    def ocr_request(self, doc, start: int, end: int, dpi: int = OCR_FIRST_VIEW_DPI, view: int = 0,
                    images: list[bytes | tuple[bytes, bytes]] | None = None) -> dict:
        """messages.create kwargs for pages `start`..`end` (0-based, end exclusive),
        rendered here unless `images` is given; `ocr_response_pages` reads the reply."""
        # Build the message content: alternating page-number labels and images
        content = []
        page_indices = list(range(start, end))
        images = images if images is not None else self._render_group(doc, start, end, dpi, view)

        def image_block(png: bytes) -> dict:
            return {"type": "image",
                    "source": {"type": "base64", "media_type": "image/png",
                               "data": base64.standard_b64encode(png).decode()}}

        has_spread = False
        for i, png in zip(page_indices, images, strict=True):
            if isinstance(png, tuple):        # a two-page spread, split at the gutter (OCR-ROLE 2b)
                has_spread = True
                content.append({"type": "text", "text": f"Page {i + 1} (two-page spread), left half:"})
                content.append(image_block(png[0]))
                content.append({"type": "text", "text": f"Page {i + 1} (two-page spread), right half:"})
                content.append(image_block(png[1]))
                continue
            content.append({"type": "text", "text": f"Page {i + 1}:"})
            content.append(image_block(png))

        content.append({
            "type": "text",
            "text": (
                "Extract all text from each page above exactly as it appears. "
                "Preserve paragraph breaks with blank lines. "
                "For each page, start with a line '=== Page N ===' then the text. "
                + ("A page shown as a left and a right half is one page: write its left half in full, "
                   "then its right half, under that page's single header. " if has_spread else "")
                + "Do not summarise, interpret, or add any commentary — only the raw text."
            ),
        })

        return dict(
            model=self._vision_model,
            max_tokens=OCR_MAX_TOKENS,
            messages=[{"role": "user", "content": content}],
            **thinking_kwargs(self._vision_model, "disabled"),   # transcription — no thinking
        )

    # Old private names (REFAC-29); only tests still use them
    _ocr_request = ocr_request
    _ocr_response_pages = ocr_response_pages

    @staticmethod
    def _split_page_responses(raw: str, page_indices: list[int]) -> list[str]:
        """Split the model's reply for a page group into per-page strings.

        Expects sections delimited by '=== Page N ===' headers.
        Falls back to returning the whole response as one page if parsing fails.
        """
        import re
        n = len(page_indices)
        # Assign text by the page NUMBER in each header, not by position: a
        # model that repeats a header, drops one or splits a page in two used
        # to shift every following page of the group (OCR-QA). Text under a
        # repeated header is concatenated; a number outside the group is ignored.
        by_number: dict[int, list[str]] = {}
        parts = re.split(r"===\s*Page\s+(\d+)\s*===", raw)
        for k in range(1, len(parts) - 1, 2):
            by_number.setdefault(int(parts[k]), []).append(parts[k + 1].strip())
        if by_number:
            wanted = {i + 1 for i in page_indices}
            hits = [num for num in by_number if num in wanted]
            if hits:
                if len(hits) < n or set(by_number) - wanted:
                    logger.warning(
                        f"Vision OCR: pages {page_indices[0] + 1}–{page_indices[-1] + 1}: headers for "
                        f"{sorted(by_number)} — assigning by page number, {n - len(hits)} page(s) blank"
                    )
                return ["\n\n".join(t for t in by_number.get(i + 1, []) if t) for i in page_indices]
        sections = re.split(r"===\s*Page\s+\d+\s*===", raw)
        # First element is any text before the first header — discard it
        sections = [s.strip() for s in sections[1:]]

        if len(sections) == n:
            return sections

        # No headers parsed at all — return the whole blob as the first page.
        if not sections:
            logger.warning(
                f"Vision OCR: no '=== Page N ===' headers found — returning raw "
                f"response as the first of {n} page(s)"
            )
            return [raw.strip()] + [""] * (n - 1)

        # Partial parse — KEEP the sections that parsed (pad/truncate to the batch
        # size) instead of discarding them into one blob (I-H2).
        logger.warning(
            f"Vision OCR: expected {n} page sections, got {len(sections)} — "
            f"keeping the {min(len(sections), n)} parsed section(s)"
        )
        if len(sections) < n:
            sections = sections + [""] * (n - len(sections))
        return sections[:n]
