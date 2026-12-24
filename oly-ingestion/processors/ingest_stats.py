# processors/ingest_stats.py
"""
What one ingest did (REFAC-10): the counters and page lists stored as
`ingestion_runs.result`.

`IngestStats` is the one definition of the keys. `to_json()` gives the stored
form, and its key names are a contract: the run history and a resume's counters
(`checkpoint_data.counters`) are read back by them. Item access
(`stats["principles"] += 1`) works like the plain dict the web path still uses
(`new_section_stats`), except that a misspelt key raises KeyError.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from typing import Any

# Kept by SectionProcessor, so both entry points have them.
SECTION_COUNTER_KEYS: tuple[str, ...] = (
    "prose_chunks", "prose_chunks_valid", "chunks_loaded", "chunks_skipped_dedup", "principles",
)

# The counters a checkpoint carries, so a resumed run's totals cover the whole
# file (BUG-53).
RUN_COUNTER_KEYS: tuple[str, ...] = (*SECTION_COUNTER_KEYS, "programs", "exercises", "tables_parsed")

# A key the run never reached is absent from the stored JSON. That differs from
# None: `principle_audit: null` means the pass ran and failed.
_UNSET: Any = object()


def run_counters(stats: "Mapping[str, Any] | IngestStats") -> dict[str, int]:
    """The `RUN_COUNTER_KEYS` of a stats mapping as ints (missing / non-int → 0)."""
    out = {}
    for key in RUN_COUNTER_KEYS:
        value = stats.get(key, 0)
        out[key] = value if isinstance(value, int) and not isinstance(value, bool) else 0
    return out


def new_section_stats() -> dict:
    """The counters `SectionProcessor` maintains, as the plain dict the web path
    stores in `ingestion_runs.result`."""
    return dict.fromkeys(SECTION_COUNTER_KEYS, 0)


@dataclass
class IngestStats:
    source_id: int
    prose_chunks: int = 0
    prose_chunks_valid: int = 0
    chunks_loaded: int = 0
    chunks_skipped_dedup: int = 0
    principles: int = 0
    programs: int = 0
    exercises: int = 0
    tables_parsed: int = 0                  # rows stored from a JSON seed file
    sections_failed: list[dict] = field(default_factory=list)   # {index, title, error} per dropped section (BUG-3)
    resumed_from_section: int = _UNSET
    ocr_pages: int = _UNSET                 # OCR-QA: only for a document that went through vision OCR
    ocr_pages_suspect: Any = _UNSET
    ocr_pages_unresolved: list[int] = _UNSET
    ocr_pages_declared_blank: list[int] = _UNSET
    ocr_pages_refused: list[int] = _UNSET
    ocr_verdicts: dict = _UNSET
    principle_audit: dict | None = _UNSET   # None: the pass ran and failed
    chunks_quarantined_jev: int | None = _UNSET
    spend: dict = _UNSET

    def __getitem__(self, key: str) -> Any:
        value = getattr(self, key, _UNSET) if key in _FIELDS else _UNSET
        if value is _UNSET:
            raise KeyError(key)
        return value

    def __setitem__(self, key: str, value: Any) -> None:
        if key not in _FIELDS:
            raise KeyError(f"{key!r} is not an ingest stat")
        setattr(self, key, value)

    def __contains__(self, key: object) -> bool:
        return key in _FIELDS and getattr(self, str(key)) is not _UNSET

    def get(self, key: str, default: Any = None) -> Any:
        return self[key] if key in self else default

    def counters(self) -> dict[str, int]:
        return run_counters(self)

    def add_counters(self, counters: Mapping[str, Any]) -> None:
        """Add an earlier part of the run (a resumed checkpoint's counters)."""
        for key, value in run_counters(counters).items():
            self[key] += value

    def record_ocr(self, report: dict) -> None:
        """The page-level verdicts of `PDFExtractor.last_ocr_report`, so success
        and failure records both say which pages to check by hand (OCR-QA)."""
        self.ocr_pages = report["pages"]
        self.ocr_pages_suspect = report["pages_suspect"]
        self.ocr_pages_unresolved = report["pages_unresolved"]
        if report.get("pages_declared_blank"):
            self.ocr_pages_declared_blank = report["pages_declared_blank"]
        self.ocr_pages_refused = report.get("pages_refused", [])
        self.ocr_verdicts = report["verdicts"]

    def to_json(self) -> dict:
        """The stored form: every key the run set, in field order."""
        return {name: self[name] for name in _FIELDS if name in self}


_FIELDS: tuple[str, ...] = tuple(f.name for f in fields(IngestStats))
