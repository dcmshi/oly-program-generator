# extractors/ocr_cache.py
"""
On-disk cache of vision-OCR page text (ING-M5).

OCR is the one ingestion cost that a re-ingest pays again in full — Medvedev's
146 pages were transcribed three times on 2026-09-20 (≈ $0.75 and 20 min
each) while the chunking bug was being fixed. The cache stores the text per
page under `sources/.ocr_cache/<sha256 of the PDF>.json` (gitignored with the
sources), keyed by the OCR model, so a re-ingest of an unchanged file skips
the vision calls entirely and a model change re-OCRs.

`PDFExtractor._extract_with_vision` consults it page by page: cached pages
are reused, only the missing page groups go to the model, and the result is
written back before returning. `--no-ocr-cache` on pipeline.py bypasses it.
"""

import json
import logging
from pathlib import Path

from paths import OCR_CACHE_DIRNAME, ocr_cache_path

from shared.hashing import file_sha256
from shared.jsonio import write_json_atomic

__all__ = ["CACHE_DIRNAME", "OcrCache", "file_sha256"]

logger = logging.getLogger(__name__)

CACHE_DIRNAME = OCR_CACHE_DIRNAME


class OcrCache:
    def __init__(self, pdf_path: Path, model: str, cache_dir: Path | None = None):
        self.model = model
        self.path = ocr_cache_path(pdf_path, cache_dir or pdf_path.parent / CACHE_DIRNAME)
        self._data = self._load()

    def _load(self) -> dict:
        if not self.path.exists():
            return {"model": self.model, "pages": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            logger.warning(f"OCR cache unreadable ({e}) — starting fresh: {self.path}")
            return {"model": self.model, "pages": {}}
        if data.get("model") != self.model:
            logger.info(f"OCR cache was made by {data.get('model')!r}, now {self.model!r} — re-OCR")
            return {"model": self.model, "pages": {}}
        return data

    def get(self, page_index: int) -> str | None:
        return self._data["pages"].get(str(page_index))

    def has(self, page_index: int) -> bool:
        return str(page_index) in self._data["pages"]

    def put(self, page_index: int, text: str, turned: bool | None = None) -> None:
        self._data["pages"][str(page_index)] = text
        if turned is not None:
            self._data.setdefault("turned", {})[str(page_index)] = turned

    # OCR-FLIP: whether a page's text was read from the page turned 180°
    # (`--flip-pages`, or the gate's flipped views). None = transcribed before
    # orientation was recorded, so a page now listed as upside down is re-OCR'd.
    def turned(self, page_index: int) -> bool | None:
        return self._data.get("turned", {}).get(str(page_index))

    # The OCR-QA gate's extra views of a suspect page (RESUME-1): cached so a
    # re-ingest, or a run resumed after an abort, doesn't pay for them again.
    def get_view(self, page_index: int, view: int) -> str | None:
        return self._data.get("views", {}).get(f"{page_index}:{view}")

    def put_view(self, page_index: int, view: int, text: str) -> None:
        self._data.setdefault("views", {})[f"{page_index}:{view}"] = text

    def save(self) -> None:
        """Replace the cache file in one step (UTIL-2): a kill mid-save used to
        truncate it, and `_load` then started fresh and paid for the book again.
        Called from the extractor's main thread only, like every `put`."""
        write_json_atomic(self.path, self._data)

    def __len__(self) -> int:
        return len(self._data["pages"])
