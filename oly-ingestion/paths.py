# paths.py
"""Where the ingestion side keeps its files (UTIL-9).

Anchored to this directory, so a script writes to the same place whatever
directory it was started from. `sources/` and `logs/` are gitignored.
"""

from pathlib import Path

from shared.hashing import file_sha256

INGESTION_DIR = Path(__file__).resolve().parent
SOURCES_DIR = INGESTION_DIR / "sources"
LOGS_DIR = INGESTION_DIR / "logs"

OCR_CACHE_DIRNAME = ".ocr_cache"
OCR_CACHE_DIR = SOURCES_DIR / OCR_CACHE_DIRNAME
WEB_CACHE_DIR = SOURCES_DIR / ".web_cache"


def ocr_cache_path(pdf: Path, cache_dir: Path = OCR_CACHE_DIR) -> Path:
    """The OCR cache file of a PDF: named by the file's hash, so a renamed copy
    still finds it. The extractor keeps the cache beside the PDF
    (`pdf.parent / OCR_CACHE_DIRNAME`), which for a book in `sources/` is the default."""
    return cache_dir / f"{file_sha256(pdf)}.json"
