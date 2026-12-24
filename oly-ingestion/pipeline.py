# pipeline.py
"""
Main ingestion pipeline orchestrator.

Usage (from oly-ingestion/):
    PYTHONUTF8=1 uv run python pipeline.py --source ./sources/book.epub --title "Olympic Weightlifting" --author "Greg Everett" --type book
    PYTHONUTF8=1 uv run python pipeline.py --source ./sources/scan.pdf --title "A Textbook on Weightlifting" --vision
    PYTHONUTF8=1 uv run python pipeline.py --source ./sources/prilepin_data.json --title "Prilepin's Chart" --type structured
    PYTHONUTF8=1 uv run python pipeline.py --source ./sources/article.html --title "Peaking for Competition" --author "Greg Everett" --type article

Exits 1 when a section failed: the run is marked failed, and the same command
again resumes at that section.
"""

import argparse
import logging
import re
import threading
import time
import traceback
from collections import Counter
from collections.abc import Generator, Sequence
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from config import Settings
from extractors.pdf_extractor import PDFExtractor
from loaders.structured_loader import StructuredLoader
from loaders.vector_loader import VectorLoader
from processors.chunker import SemanticChunker, SourceProfile
from processors.classifier import ContentClassifier, ContentType
from processors.ingest_stats import RUN_COUNTER_KEYS, IngestStats
from processors.principle_audit import run_audit_pass
from processors.principle_extractor import PrincipleExtractor
from processors.progress import Progress, Stage, fmt_duration
from processors.section_processor import (  # noqa: F401 — CHUNK_TYPE_KEYWORDS re-exported
    CHUNK_TYPE_KEYWORDS,
    SectionProcessor,
    SectionTarget,
    infer_chunk_type,
    mark_run_failed,
    run_quarantine_pass,
)
from processors.windows import overlapping_windows

from shared import spend
from shared.constants import (
    EMBED_BATCH_SIZE,
    PRINCIPLE_CONCURRENCY,
    PRINCIPLE_FLUSH_SECTIONS,
    TEMPLATE_WINDOW_CHARS,
    TEMPLATE_WINDOW_OVERLAP_CHARS,
)
from shared.constants import INGEST_STALE_RUN_MINUTES as STALE_RUN_MINUTES
from shared.exercise_mapping import ACCESSORY_FAMILIES, infer_movement_family
from shared.hashing import file_sha256
from shared.llm import (
    LLMRunStop,
    create_llm_client,
    create_message_growing,
    json_schema_kwargs,
    light_model_for,
    message_text,
    parse_llm_json,
    supports_batches,
    thinking_kwargs,
)
from shared.schema_enums import ATHLETE_LEVELS

logger = logging.getLogger(__name__)


# Maps chunk_type enum values to keyword signals used to infer them from section content.
# Checked in order — first match wins. Extend this dict when adding new sources or
# noticing systematic mis-classification in the retrieval eval.
# Mirrors the pattern of KEYWORD_TO_TOPIC in processors/topic_tags.py.
# Movement family inference for exercise descriptions is
# shared.exercise_mapping.infer_movement_family (MOVEMENT_FAMILY_PATTERNS):
# the accessory families (hinge / row / core / carry / plyometric, DOG-2g)
# first, then snatch before pull so "Snatch Pull" maps to the snatch family.

# Name modifiers that mark an exercise as a variation of a competition lift.
EXERCISE_VARIATION_MODIFIERS: frozenset[str] = frozenset({
    "power", "muscle", "tall", "hang", "block",
    "pause", "deficit", "tempo", "no-feet", "no feet",
})

# Families that map to category="strength" rather than "competition_variant".
EXERCISE_STRENGTH_FAMILIES: frozenset[str] = frozenset({"squat", "press", "pull"})

# Top-level keys returned by the LLM for _parse_program_template that are
# stored as dedicated columns rather than inside program_structure JSONB.
PROGRAM_TEMPLATE_COLUMN_KEYS: frozenset[str] = frozenset({
    "athlete_level", "goal", "duration_weeks", "sessions_per_week",
})

# CHUNK_TYPE_KEYWORDS / infer_chunk_type moved to processors/section_processor.py
# (I-L11); re-exported here for existing imports.


_PROGRAM_PARSE_PROMPT = """\
You are parsing a weightlifting program template extracted from a coaching book.

Convert the following raw program text into structured JSON with this schema:
{{
  "duration_weeks": <int, 0 if unknown>,
  "sessions_per_week": <int, 0 if unknown>,
  "athlete_level": "<beginner|intermediate|advanced|elite|any>",
  "goal": "<general_strength|competition_prep|technique_focus|hypertrophy|work_capacity|peaking|return_to_sport>",
  "weeks": [
    {{
      "week_number": <int>,
      "sessions": [
        {{
          "day": "<Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday|Day N>",
          "exercises": [
            {{
              "name": "<exercise name>",
              "sets": <int>,
              "reps": <int or "1-3" range string>,
              "intensity_pct": <int, omit if not specified>,
              "notes": "<optional notes>"
            }}
          ]
        }}
      ]
    }}
  ]
}}

Rules:
- Only include weeks/sessions/exercises explicitly in the text.
- Use 0 for duration_weeks/sessions_per_week if not stated.
- If the text is not a parseable program, respond with {{}}.

TEXT:
{text}

Respond ONLY with valid JSON, no other text."""


# Output schemas for the two template prompts (STRUCT-1). Every key is optional
# so "not a parseable program" can still be `{}` / `{"weeks": []}`; `reps` keeps
# the "1-3" range-string form the prompt allows.
_TEMPLATE_EXERCISE_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "sets": {"type": "integer"},
        "reps": {"anyOf": [{"type": "integer"}, {"type": "string"}]},
        "intensity_pct": {"type": "integer"},
        "notes": {"type": "string"},
    },
    "required": ["name"],
    "additionalProperties": False,
}
_TEMPLATE_WEEKS_SCHEMA = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "week_number": {"type": "integer"},
            "sessions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "day": {"type": "string"},
                        "exercises": {"type": "array", "items": _TEMPLATE_EXERCISE_SCHEMA},
                    },
                    "required": ["day", "exercises"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["week_number", "sessions"],
        "additionalProperties": False,
    },
}
PROGRAM_TEMPLATE_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "duration_weeks": {"type": "integer"},
        "sessions_per_week": {"type": "integer"},
        "athlete_level": {"type": "string", "enum": [*ATHLETE_LEVELS, "any"]},
        "goal": {"type": "string", "enum": ["general_strength", "competition_prep", "technique_focus",
                                             "hypertrophy", "work_capacity", "peaking", "return_to_sport"]},
        "weeks": _TEMPLATE_WEEKS_SCHEMA,
    },
    "additionalProperties": False,
}
PROGRAM_CONTINUATION_SCHEMA: dict = {
    "type": "object",
    "properties": {"weeks": _TEMPLATE_WEEKS_SCHEMA},
    "required": ["weeks"],
    "additionalProperties": False,
}


_PROGRAM_CONTINUATION_PROMPT = """\
You are extracting additional weeks from a weightlifting program template.
The previous extraction already captured weeks 1\u2013{last_week}.

Extract ONLY the remaining weeks from the text below as JSON:
{{
  "weeks": [
    {{
      "week_number": <int>,
      "sessions": [
        {{
          "day": "<Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday|Day N>",
          "exercises": [
            {{
              "name": "<exercise name>",
              "sets": <int>,
              "reps": <int or "1-3" range string>,
              "intensity_pct": <int, omit if not specified>,
              "notes": "<optional notes>"
            }}
          ]
        }}
      ]
    }}
  ]
}}

Rules:
- Only include weeks explicitly present in the text.
- Only include weeks with week_number > {last_week}.
- If no additional weeks are present, respond with {{"weeks": []}}.

TEXT:
{text}

Respond ONLY with valid JSON, no other text."""


_TEMPLATE_MAX_EMPTY_WINDOWS = 2   # tolerate prose-only windows between week blocks

# BUG-4: a `started` / `processing` run whose last heartbeat is older than
# STALE_RUN_MINUTES (shared/constants.py) is resumed. A --batch principle flush
# polls without a heartbeat, so a second ingest of the same file started during
# a long flush would take the run over; chunks and principles are idempotent.
#
# config_snapshot keys that don't change what a section produces — a run may
# resume across them. Every other key must match, and a missing `max_pages`
# means 0 (a failed `--max-pages` test run must not donate its checkpoint to a
# full run: its section list is a different document).
RESUME_IGNORED_CONFIG_KEYS: frozenset[str] = frozenset({"batch", "batch_size"})

# What a key missing from a stored snapshot means: the flag's default, since a
# run made before the key was recorded most likely ran without the flag. These
# all change the page text and so the section list (BUG-55: the OCR flags
# joined `max_pages` here). A run made with one of them before it was recorded
# is therefore abandoned once, not resumed — its OCR is cached and its chunks
# dedupe, so the restart re-pays only principle / template calls.
RESUME_CONFIG_DEFAULTS: dict = {
    "max_pages": 0,
    "use_vision": False,
    "force_vision": False,
    "split_spreads": True,
    "ocr_postcorrect": False,
    "blank_pages": [],
}


class TemplateParseError(RuntimeError):
    """A program-template LLM call or its reply's parse failed (BUG-54)."""


def config_mismatch(stored: dict | None, current: dict) -> list[str]:
    """The config_snapshot keys whose values differ between a stored run and
    this one, as `key: old → new`. Keys absent from either side are ignored
    (older runs recorded fewer), except those in `RESUME_CONFIG_DEFAULTS`,
    which a stored snapshot without them holds at the default."""
    stored = {**RESUME_CONFIG_DEFAULTS, **(stored or {})}
    return [
        f"{k}: {stored[k]!r} → {v!r}"
        for k, v in current.items()
        if k not in RESUME_IGNORED_CONFIG_KEYS and k in stored and stored[k] != v
    ]


def resume_decision(run: dict | None, config_snapshot: dict) -> tuple[str, str]:
    """What to do with the newest unfinished run of this file (BUG-4).

    `run` is `{id, status, last_processed_page, config_snapshot, stale}` or None.
    Returns `(action, reason)`: `resume` it, `abandon` it (a stale or failed run
    whose config differs — a new run is created), or `new` (no run, or one that
    another process is still driving, which is left alone)."""
    if run is None:
        return "new", ""
    if run["status"] in ("started", "processing") and not run["stale"]:
        return "new", (f"run #{run['id']} for this file checkpointed under {STALE_RUN_MINUTES} min ago "
                       "and may still be running — starting a separate run")
    diff = config_mismatch(run.get("config_snapshot"), config_snapshot)
    if diff:
        return "abandon", f"run #{run['id']} was made with other settings ({'; '.join(diff)})"
    return "resume", ""


def _merge_split_week(weeks: list, repeats: list) -> int:
    """Merge a continuation's re-read of the last parsed week into it: days the
    week doesn't have are appended, a day it has with fewer exercises (cut off
    at the window edge) is replaced. Returns how many sessions changed."""
    if not repeats or not weeks or not isinstance(weeks[-1], dict):
        return 0
    target = weeks[-1]
    if target.get("week_number") != repeats[0].get("week_number"):
        target = next((w for w in weeks if isinstance(w, dict)
                       and w.get("week_number") == repeats[0].get("week_number")), None)
        if target is None:
            return 0
    sessions = target.setdefault("sessions", [])
    have = {str(s.get("day", "")).strip().lower(): i for i, s in enumerate(sessions) if isinstance(s, dict)}
    added = 0
    for w in repeats:
        for s in w.get("sessions") or []:
            day = str(s.get("day", "")).strip().lower() if isinstance(s, dict) else ""
            if not day or not s.get("exercises"):
                continue
            if day not in have:
                have[day] = len(sessions)
                sessions.append(s)
                added += 1
            elif len(s["exercises"]) > len(sessions[have[day]].get("exercises") or []):
                # the earlier window was cut off inside this day — the re-read is whole
                sessions[have[day]] = s
                added += 1
    return added


def parse_program_template_text(client, model: str, max_tokens: int, content: str, label: str,
                                on_message=None, errors: list | None = None) -> dict:
    """Parse one program-template section into `{duration_weeks, …, weeks: [...]}`.

    Sections over `TEMPLATE_WINDOW_CHARS` are read in overlapping windows: the
    first with `_PROGRAM_PARSE_PROMPT` (metadata + first weeks), the rest with
    `_PROGRAM_CONTINUATION_PROMPT` (weeks after the last one seen). The ingest
    path and `template_model_compare.py` (ING-EVAL-1) both call this, so the
    eval measures exactly what an ingest sends. `on_message(message)` sees every
    reply (for usage / cost).

    A failed call or an unparseable reply raises `TemplateParseError` (BUG-54):
    the ingest records the section as failed and a resume parses it again —
    logging it and returning `{}` (or the weeks before a failed continuation)
    stored nothing, or a truncated template, and moved the checkpoint on.
    A reply of `{}` ("not a parseable program") is a result, not a failure.
    With an `errors` list the failures are collected there instead and the
    partial parse is returned (the model comparison scores what came back).
    """
    def _llm_call(prompt: str, schema: dict) -> dict:
        # Structured JSON out: no thinking (Sonnet 5 would otherwise run
        # adaptive by default), the reply constrained to `schema`
        # (STRUCT-1), and a budget that grows on truncation — a 5k-char
        # program window overran 4,096 output tokens on the 2026-09-16
        # re-ingest ("Expecting ',' delimiter … char 13792").
        message = create_message_growing(
            client,
            spend_role="template",
            model=model,
            max_tokens=max_tokens,
            messages=[{"role": "user", "content": prompt}],
            label=f"Program template parse '{label}'",
            **json_schema_kwargs(schema, thinking_kwargs(model, "disabled")),
        )
        if on_message:
            on_message(message)
        return parse_llm_json(message_text(message))

    def _failed(what: str, e: Exception) -> None:
        logger.warning(f"Program template {what} failed for '{label}': {e}")
        if errors is None:
            raise TemplateParseError(f"Program template {what} failed for '{label}': {e}") from e
        errors.append(f"{what}: {e}")

    windows = overlapping_windows(content, TEMPLATE_WINDOW_CHARS, TEMPLATE_WINDOW_OVERLAP_CHARS)

    # --- First chunk: full parse for metadata + initial weeks ---
    parsed = {}
    try:
        parsed = _llm_call(_PROGRAM_PARSE_PROMPT.format(text=windows[0]),
                           PROGRAM_TEMPLATE_SCHEMA)
    except Exception as e:
        _failed("parsing", e)
    if not isinstance(parsed, dict):
        parsed = {}

    # An explicit '"weeks": null' (or non-list junk) must not TypeError the
    # template away at len()/comprehension time downstream (audit4; same
    # input class as the null dims/week_number fixes).
    if not isinstance(parsed.get("weeks"), list):
        parsed.pop("weeks", None)

    # --- Continuation chunks for oversized sections ---
    # Run even when the first window parsed to {} — a section can open with
    # 5k of prose before the week blocks; gating on parsed["weeks"] dropped
    # every later week in that case (ING-L4). _TEMPLATE_MAX_EMPTY_WINDOWS bounds the scan.
    if len(windows) > 1:
        parsed.setdefault("weeks", [])
        # is-not-None: a null week_number here hit max({1, None}) below —
        # TypeError outside the try, whole template lost (audit3-L2)
        seen_weeks = {
            w["week_number"] for w in parsed["weeks"]
            if isinstance(w, dict) and w.get("week_number") is not None
        }
        empty_streak = 0
        for chunk in windows[1:]:
            last_week = max(seen_weeks, default=0)
            try:
                # The window before this one may have ended inside `last_week`,
                # so ask from the week before it and merge that week's missing
                # days: dropping every seen week lost the tail of any week split
                # across a window boundary (ING-EVAL-1: Everett's 12-week sample
                # parsed 34 of 36 sessions under every model).
                continuation = _llm_call(
                    _PROGRAM_CONTINUATION_PROMPT.format(last_week=max(last_week - 1, 0), text=chunk),
                    PROGRAM_CONTINUATION_SCHEMA,
                )
                # require week_number: the seen_weeks.update below does a
                # bare w["week_number"] — a malformed week without the key
                # would KeyError the whole template away (audit2-L2)
                weeks = [w for w in continuation.get("weeks", [])
                         if isinstance(w, dict) and w.get("week_number") is not None]
                new_weeks = [w for w in weeks if w["week_number"] not in seen_weeks]
                merged = _merge_split_week(parsed["weeks"], [w for w in weeks if w["week_number"] == last_week])
            except Exception as e:
                _failed("continuation", e)
                break
            if new_weeks or merged:
                empty_streak = 0
                parsed["weeks"].extend(new_weeks)
                seen_weeks.update(w["week_number"] for w in new_weeks)
            else:
                # A window of prose between week blocks yields nothing — keep
                # scanning; only stop after several empty windows in a row.
                # Breaking on the first dropped all later weeks (I-L1).
                empty_streak += 1
                if empty_streak >= _TEMPLATE_MAX_EMPTY_WINDOWS:
                    break
    return parsed


@dataclass
class SourceDocument:
    path: Path
    title: str
    author: str
    doc_type: str  # 'book', 'article', 'program', 'structured'


@dataclass(frozen=True)
class IngestOptions:
    """How one ingest runs — the CLI's flags, field by field."""
    use_vision: bool = False             # vision OCR when the PDF has no usable text layer (costs money)
    force_vision: bool = False           # OCR every page, ignoring the text layer
    split_spreads: bool = True           # two-page spreads go to OCR as two halves
    ocr_postcorrect: bool = False
    ocr_cache: bool = True
    blank_pages: frozenset[int] = frozenset()    # 1-based, checked by eye
    flip_pages: frozenset[int] = frozenset()     # 1-based, scanned upside down
    max_pages: int = 0                   # 0 = the whole document
    classifier: str = "heuristic"
    contextualize: bool = False          # RAG-M3: one short LLM call per new chunk
    context_model: str | None = None     # None = settings.light_model
    batch: bool = False                  # COST-1: Message Batches for principles and OCR
    quarantine: bool = True              # JEV-1a junk pass after the ingest
    principle_audit: bool = True         # PRIN-AUDIT pass after the ingest

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> "IngestOptions":
        return cls(
            use_vision=args.vision, force_vision=args.force_vision, split_spreads=not args.no_split_spreads,
            ocr_postcorrect=args.ocr_postcorrect, ocr_cache=not args.no_ocr_cache,
            blank_pages=args.blank_pages, flip_pages=args.flip_pages, max_pages=args.max_pages,
            classifier=args.classifier, contextualize=args.contextualize, context_model=args.context_model,
            batch=args.batch, quarantine=not args.no_quarantine, principle_audit=not args.no_principle_audit,
        )

    def config_snapshot(self, settings: Settings) -> dict:
        """What the run was made with, stored on its `ingestion_runs` row. A
        resume compares it (`resume_decision`), so a key added, renamed or given
        another meaning abandons every resumable run made before the change."""
        snapshot = {
            "embedding_model": settings.embedding_model,
            "llm_model": settings.llm_model,
            "template_model": settings.template_model or settings.llm_model,
            "vision_model": settings.vision_model or settings.llm_model,
            "batch_size": settings.batch_size,
            "validate_chunks": settings.validate_chunks,
            "batch": self.batch,
            # these change the section list or what a section stores, so a run
            # resumes only under the same values (BUG-4)
            "max_pages": self.max_pages,
            "classifier": self.classifier,
            "contextualize": self.contextualize,
            # these change the page text, and so the section list (BUG-55); a
            # snapshot without them is read as the defaults (RESUME_CONFIG_DEFAULTS)
            "use_vision": self.use_vision,
            "force_vision": self.force_vision,
            "split_spreads": self.split_spreads,
            "ocr_postcorrect": self.ocr_postcorrect,
            "blank_pages": sorted(self.blank_pages),
        }
        if self.flip_pages:     # changes the page text; absent when unused so older snapshots still match
            snapshot["flip_pages"] = sorted(self.flip_pages)
        return snapshot


class _SectionLoop:
    """The section loop of one ingest: routes each section, holds what is not
    stored yet, and keeps the checkpoint before it.

    Two things wait while the loop runs on. Chunks are buffered so that many
    small sections share one embedding call (PERF-19); sections with principles
    are queued so that several are extracted at once (PERF-18), or all in one
    Message Batch under `--batch` (COST-1).

    The checkpoint never passes a section that is still waiting or that failed
    (BUG-3): a resume must reach both again. Each checkpoint carries the counters
    of the sections before it (BUG-53) — what a resume brought in plus each
    finished section's own share. Sections past a held checkpoint are left out:
    a resume repeats them and counts them then."""

    def __init__(self, pipeline: "IngestionPipeline", sections: list, target: SectionTarget, stats: IngestStats,
                 source: "SourceDocument", run_id: int, resume_from: int):
        self.pipeline, self.sections, self.target, self.stats = pipeline, sections, target, stats
        self.source, self.run_id, self.resume_from = source, run_id, resume_from
        self.batch = pipeline.options.batch
        # A contextualized chunk was paid for one call at a time: store it at once,
        # so an abort keeps the prefix.
        self.buffer_chunks = not pipeline.options.contextualize
        self.waiting_chunks: list[tuple[int, list]] = []        # (section index, its chunks)
        self.waiting_principles: list[tuple[int, str]] = []     # (section index, its text)
        self.produced: dict[int, dict[str, int]] = {}           # section index → the counters it added
        self.carried = stats.counters()                         # counters of the sections before `through`
        self.through = resume_from
        self.done = resume_from                                 # sections the loop has been through

    def run(self) -> IngestStats:
        """Route every section from `resume_from` on. A section that raises is
        rolled back, recorded in `stats.sections_failed` and skipped. LLMRunStop
        and KeyboardInterrupt are not Exceptions and stop the loop."""
        progress = Progress(len(self.sections), logger, label="section", every=1)
        for i, section in enumerate(self.sections):
            if i < self.resume_from or not section.content.strip():
                continue                        # done in the prior (failed) run (I-M1), or nothing in it
            title = self._title(i)
            progress.tick(
                i + 1,
                f"{section.content_type.value} '{title[:40]}' "
                f"({len(section.content):,} ch) · chunks={self.stats.chunks_loaded} "
                f"principles={self.stats.principles} programs={self.stats.programs}",
            )
            before = self.stats.counters()
            try:
                self.pipeline.sections.process(
                    section, self.target, self.stats, structured=self._structured,
                    queue_principles=lambda text, i=i: self.waiting_principles.append((i, text)),
                    queue_chunks=(lambda chunks, i=i: self.waiting_chunks.append((i, chunks)))
                    if self.buffer_chunks else None,
                )
            except Exception as e:
                logger.error(f"Error processing section {i} '{title or 'unknown'}': {e}")
                self.pipeline._rollback_connections()
                self._fail(i, f"{type(e).__name__}: {e}")
                continue
            self._produced(i, before)
            # Checkpoint after every section (RESUME-1 — every 10 re-paid up to 9
            # sections' extraction / context / embedding on a resume), as the COUNT
            # processed, so a resume skips exactly the done sections and the
            # pre-loop 0 checkpoint doesn't skip section 0 (I-M1).
            self.done = i + 1
            self._flush_what_is_due(section)
            self._checkpoint()

        if self.waiting_chunks or self.waiting_principles:
            self.done = len(self.sections)
            self._extract_principles()          # stores the waiting chunks first
            # nothing waits any more — an abort in the post-passes resumes past
            # every section (but not past a failed one)
            self._checkpoint()
        self.stats.sections_failed.sort(key=lambda f: f["index"])
        return self.stats

    def _structured(self, section, stats) -> bool:
        return self.pipeline._process_structured(section, self.source, self.target.source_id, stats)

    def _title(self, index: int) -> str:
        return str(self.sections[index].metadata.get("title", "") or "")

    # ── bookkeeping ───────────────────────────────────────────

    def _produced(self, index: int, before: dict[str, int]) -> None:
        """Credit section `index` with what the counters gained since `before`."""
        mine = self.produced.setdefault(index, dict.fromkeys(RUN_COUNTER_KEYS, 0))
        for key, value in self.stats.counters().items():
            mine[key] += value - before[key]

    def _fail(self, index: int, error: str) -> None:
        """Record a failed section. What it still has waiting is dropped: the
        resume repeats the whole section."""
        self.stats.sections_failed.append({"index": index, "title": self._title(index), "error": error})
        self.produced.pop(index, None)
        self.waiting_chunks = [w for w in self.waiting_chunks if w[0] != index]
        self.waiting_principles = [w for w in self.waiting_principles if w[0] != index]

    def _checkpoint(self) -> None:
        held = [idx for idx, _ in self.waiting_chunks] + [idx for idx, _ in self.waiting_principles]
        done = min([self.done, *held, *(f["index"] for f in self.stats.sections_failed)])
        while self.through < done:              # it only moves forward: one pass over the sections
            for key, value in self.produced.get(self.through, {}).items():
                self.carried[key] += value
            self.through += 1
        self.pipeline._checkpoint(self.run_id, pages_processed=done, last_processed_page=done,
                                  counters=dict(self.carried))

    # ── what waits ────────────────────────────────────────────

    def _flush_what_is_due(self, section) -> None:
        while sum(len(chunks) for _, chunks in self.waiting_chunks) > EMBED_BATCH_SIZE:
            # all but the section that overflowed the buffer, so one flush is one call
            self._store_chunks(max(1, len(self.waiting_chunks) - 1))
        # A template parse is the dearest call of a section and nothing caches it:
        # clear the way so the checkpoint can pass it.
        paid = section.content_type is ContentType.PROGRAM_TEMPLATE
        if paid:
            self._store_chunks()
        if not self.batch and (paid or len(self.waiting_principles) >= PRINCIPLE_FLUSH_SECTIONS):
            self._extract_principles()

    def _store_chunks(self, count: int | None = None) -> None:
        """Embed the first `count` waiting sections' chunks together (None = all)
        and store them section by section, each failing on its own."""
        due = self.waiting_chunks[:count]
        if not due:
            return
        processor = self.pipeline.sections
        vectors = processor.embed_ahead([chunk for _, chunks in due for chunk in chunks])
        for index, chunks in due:
            before = self.stats.counters()
            try:
                processor.store_chunks(chunks, self.target, self.stats, vectors)
            except Exception as e:
                logger.error(f"Error storing the chunks of section {index} '{self._title(index)}': {e}")
                self.pipeline._rollback_connections()
                self._fail(index, f"{type(e).__name__}: {e}")
                continue
            self._produced(index, before)
            self.waiting_chunks.pop(0)          # stored: the checkpoint may pass it

    def _extract_principles(self) -> None:
        """Extract and load the waiting principle sections — one Message Batch
        under `--batch`, else PRINCIPLE_CONCURRENCY at a time."""
        self._store_chunks()                    # a section whose chunks fail is dropped before it is paid for
        if not self.waiting_principles:
            return
        if self.batch:
            self._extract_principles_as_batch()
            return
        pending = list(self.waiting_principles)
        logger.info(f"Principle extraction: {len(pending)} section(s), {PRINCIPLE_CONCURRENCY} at a time")
        with closing(self.pipeline._extract_concurrently(pending, self.source, self.target.source_id)) as results:
            for index, count, error in results:
                if error is not None:
                    self._fail(index, error)
                else:
                    self._principles_loaded(index, count)
                # after every section: a run stop keeps what was loaded before it
                self._checkpoint()

    def _extract_principles_as_batch(self) -> None:
        failed: list[dict] = []
        loaded: dict[int, int] = {}
        try:
            self.pipeline._flush_principle_batch(
                list(self.waiting_principles), self.source, self.target.source_id, failed=failed, loaded=loaded,
            )
        except Exception:
            # The whole batch failed. Its sections still wait, so this leaves the
            # checkpoint before the first of them — or before an earlier section
            # that failed.
            self._checkpoint()
            logger.error(f"Principle batch failed — a resumed run re-queues the "
                         f"{len(self.waiting_principles)} section(s)")
            raise
        for index, count in loaded.items():
            self._principles_loaded(index, count)
        # BUG-54: a queued section whose extraction or load failed is a failed
        # section like any other
        for entry in failed:
            self._fail(entry["index"], entry["error"])
        self.waiting_principles.clear()

    def _principles_loaded(self, index: int, count: int) -> None:
        before = self.stats.counters()
        self.stats.principles += count
        self._produced(index, before)
        self.waiting_principles = [w for w in self.waiting_principles if w[0] != index]


class IngestionPipeline:
    def __init__(self, settings: Settings, options: IngestOptions | None = None):
        self.settings = settings
        options = options or IngestOptions()
        # COST-1: principle extraction (the dominant ingestion spend) and vision
        # OCR go through the Message Batches API at half price. Message Batches
        # exist on the first-party API only.
        if options.batch and not supports_batches(settings):
            logger.warning(f"--batch ignored: provider {settings.llm_provider!r} has no Message Batches — running synchronously")
            options = replace(options, batch=False)
        self.options = options
        self._llm_client: Any = None
        self.pdf_extractor = PDFExtractor(
            # vision OCR is opt-in: without a client the extractor stops at the text layer
            self.llm_client() if (options.use_vision or options.force_vision) else None,
            vision_model=settings.vision_model, batch=options.batch, ocr_cache=options.ocr_cache,
            force_vision=options.force_vision, ocr_postcorrect=options.ocr_postcorrect,
            postcorrect_model=light_model_for(settings, None), split_spreads=options.split_spreads,
            blank_pages=options.blank_pages, flip_pages=options.flip_pages,
        )
        self.classifier = ContentClassifier(settings, classifier=options.classifier, get_client=self.llm_client)
        self.principle_extractor = PrincipleExtractor(settings, get_client=self.llm_client)
        self.vector_loader = VectorLoader(settings)
        self.structured_loader = StructuredLoader(settings)
        self.sections = SectionProcessor(
            settings, self.vector_loader, self.structured_loader, self.principle_extractor,
            contextualize=options.contextualize, context_model=light_model_for(settings, options.context_model),
        )

    def llm_client(self) -> Any:
        """The one LLM client of this ingest — OCR, classifier fallback, principles,
        templates, contextualize (REFAC-17). Built on first use: a JSON seed file or
        a prose-only text needs no API key."""
        if self._llm_client is None:
            self._llm_client = create_llm_client(self.settings)
        return self._llm_client

    def ingest(self, source: SourceDocument) -> dict:
        """Full ingestion pipeline for a single source document (`_ingest`),
        with a spend ledger open for the run (COST-2): its totals go into the
        run's stats as `spend`, so `ingestion_runs.result` (or
        `error_details.result` on a failed run) records what the run paid."""
        with spend.track() as ledger:
            return self._ingest(source, ledger)

    def _ingest(self, source: SourceDocument, ledger: spend.SpendLedger) -> dict:
        """Source row → run row (new or resumed) → extract → classify → route
        every section → post-passes → mark the run completed or failed. Returns
        the stats as stored in `ingestion_runs.result`."""
        logger.info(f"Starting ingestion: {source.title} by {source.author}")
        started = time.perf_counter()
        source_id = self.structured_loader.upsert_source(
            title=source.title,
            author=source.author,
            source_type=source.doc_type,
        )
        logger.info(f"Source record ID: {source_id}")
        stats = IngestStats(source_id)
        run_id, resume_from = self._open_run(source, stats)

        try:
            if source.path.suffix == ".json":
                stats.tables_parsed = self.structured_loader.load_json(source.path, source_id)
                logger.info(f"Loaded {stats.tables_parsed} structured row(s) from JSON")
                return self._finish_run(run_id, stats, ledger, 0, started)

            pages = self._extract_pages(source, stats, run_id, resume_from)
            # Update run with page count (the checkpoint stays where a resume found it)
            self._checkpoint(run_id, pages_processed=0, last_processed_page=resume_from)

            chunker = self._select_chunker(source, pages)
            logger.info(
                f"Using chunk profile: {chunker.source_profile.value} "
                f"(size={chunker.chunk_size}, overlap={chunker.chunk_overlap})"
            )
            sections, document = self._classify(source, pages, chunker)

            target = SectionTarget(source_id=source_id, title=source.title, author=source.author,
                                   chunker=chunker, run_id=run_id)
            with Stage("3/3 Route sections", logger, f"{len(sections) - resume_from} to process"):
                _SectionLoop(self, sections, target, stats, source, run_id, resume_from).run()

            self._post_passes(stats, document)
            return self._finish_run(run_id, stats, ledger, len(sections), started)

        # LLMRunStop (flex declined, key expired, no credit) and KeyboardInterrupt are BaseExceptions: stop, and leave
        # the run failed so the next run resumes from its checkpoint (BUG-4 —
        # a Ctrl-C used to leave it `processing`, which nothing resumed).
        except (Exception, LLMRunStop, KeyboardInterrupt) as e:
            # a SQL error leaves the connection in an aborted transaction, and
            # fail_run would then raise over the original error
            self._rollback_connections()
            stats.spend = ledger.totals()
            mark_run_failed(self.structured_loader, run_id, e,
                            {"traceback": traceback.format_exc(), "result": stats.to_json()})
            raise

    def _open_run(self, source: SourceDocument, stats: IngestStats) -> tuple[int, int]:
        """(run id, first section to process): a failed or crashed run of the same
        file, for this source, under the same settings — its counters go into
        `stats` — else a new run at section 0."""
        file_hash = self._hash_file(source.path)
        config_snapshot = self.options.config_snapshot(self.settings)
        resumable = self._find_resumable_run(file_hash, config_snapshot, source_id=stats.source_id)
        if resumable is None:
            run_id = self.structured_loader.create_run(
                source_id=stats.source_id,
                file_path=str(source.path),
                file_hash=file_hash,
                config_snapshot=config_snapshot,
            )
            return run_id, 0
        run_id, resume_from = resumable
        logger.info(f"Resuming run #{run_id} from section {resume_from}")
        self.structured_loader.update_run_status(run_id, "started")
        # BUG-53: start the counters where the checkpoint left them, so the
        # completed run records the whole file and not the resumed tail
        stats.add_counters(self.structured_loader.run_counters(run_id))
        stats.resumed_from_section = resume_from
        return run_id, resume_from

    def _extract_pages(self, source: SourceDocument, stats: IngestStats, run_id: int, resume_from: int) -> list[str]:
        """The document's text: PDF pages, EPUB items, or one HTML / text page.
        Raises when a PDF gave no text or OCR left pages unresolved, so a partial
        document is never classified."""
        path, max_pages = source.path, self.options.max_pages
        with Stage("1/3 Extract text", logger, path.name):
            if path.suffix == ".pdf":
                # OCR heartbeat: pages_processed ticks per group so `ingestion_runs`
                # shows the run is alive; the section loop overwrites it afterwards.
                # last_processed_page stays at resume_from: 0 here made a resumed run that
                # crashed again during OCR start over from section 0.
                self.pdf_extractor.heartbeat = lambda done, total: self._checkpoint(
                    run_id, pages_processed=done, last_processed_page=resume_from
                )
                pages = self.pdf_extractor.extract(path, max_pages=max_pages)
                self.pdf_extractor.heartbeat = None
                if self.pdf_extractor.last_ocr_report:
                    stats.record_ocr(self.pdf_extractor.last_ocr_report)
            else:
                if path.suffix in (".html", ".htm"):
                    from extractors.html_extractor import extract_text_from_html
                    pages = [extract_text_from_html(path)]
                elif path.suffix == ".epub":
                    from extractors.epub_extractor import extract_text_from_epub
                    pages = extract_text_from_epub(path)
                else:
                    pages = [path.read_text(encoding="utf-8")]
                if max_pages:
                    pages = pages[:max_pages]           # ING-L4: --max-pages for EPUB items / HTML / TXT too
        logger.info(f"Extracted {len(pages)} page(s) / {sum(len(p) for p in pages):,} characters from {path.name}")

        if path.suffix == ".pdf":
            if unresolved := stats.get("ocr_pages_unresolved"):
                raise ValueError(
                    f"OCR left {len(unresolved)} page(s) unresolved: {unresolved}. "
                    "Run failed before classification; check the scan or OCR settings, then re-run to resume."
                )
            if not any(p.strip() for p in pages):
                raise ValueError(
                    f"No text extracted from {path.name}. "
                    "For a scanned PDF, re-run with --vision."
                )
        return pages

    def _classify(self, source: SourceDocument, pages: list[str], chunker: SemanticChunker) -> tuple[list, str]:
        """(classified sections, the whole text they came from).

        EPUB items are logical chapters and are classified individually. PDF
        pages are NOT logical units: classifying them one by one made chunk =
        page for every PyMuPDF source (RAG-H1), so pages are cleaned of running
        heads / folios and joined into one document first; the classifier then
        caps sections at paragraph boundaries."""
        # Soviet-era scanned sources carry systematic OCR errors — correct
        # them after extraction, before classification/chunking (I-L3).
        if chunker.source_profile == SourceProfile.DATA_HEAVY_SOVIET:
            from processors.ocr_corrections import apply_ocr_corrections
            pages = [apply_ocr_corrections(p) for p in pages]
            logger.info("Applied Soviet-era OCR corrections to extracted pages")

        with Stage("2/3 Classify sections", logger, f"{len(pages)} page(s), classifier={self.options.classifier}"):
            if source.path.suffix == ".pdf":
                pages = self._prepare_pdf_pages(pages)
            sections: list = []
            progress = Progress(len(pages), logger, label="page", every=max(1, len(pages) // 10))
            for n, page_text in enumerate(pages, start=1):
                if page_text.strip():
                    sections.extend(self.classifier.classify_sections(page_text, source.title))
                progress.tick(n, f"sections={len(sections)}")
            by_type = Counter(section.content_type.value for section in sections)
            logger.info(f"Classified {len(sections)} sections across {len(pages)} page(s): "
                        + ", ".join(f"{k}={v}" for k, v in by_type.most_common()))
        return sections, "\n\n".join(pages)

    def _post_passes(self, stats: IngestStats, document: str) -> None:
        """The principle-number audit and the junk pass over the new source.

        A resumed run always gets both (BUG-53): they cover the whole source and
        are idempotent, and the sections done before the failure never had them
        — gating on this run's counters skipped them whenever the resumed tail
        produced nothing."""
        resumed = "resumed_from_section" in stats
        # Checked against the whole document just classified, so rules from
        # PRINCIPLE-only sections (never chunked) are judged on their text.
        if self.options.principle_audit and (stats.principles or resumed):
            stats.principle_audit = run_audit_pass(stats.source_id, self.settings, document)
        if self.options.quarantine and (stats.chunks_loaded or resumed):
            stats.chunks_quarantined_jev = self._quarantine_source(stats.source_id)

    def _finish_run(self, run_id: int, stats: IngestStats, ledger: spend.SpendLedger, n_sections: int,
                    started: float) -> dict:
        """Mark the run completed — or failed when a section was dropped, so the
        next run of this file retries it: the checkpoint never passed the first
        failed section (BUG-3). Returns the stored stats."""
        stats.spend = ledger.totals()
        result = stats.to_json()
        if failed := stats.sections_failed:
            first = min(f["index"] for f in failed)
            logger.error(
                f"{len(failed)} of {n_sections} section(s) failed — run #{run_id} marked failed; "
                f"the next run of this file resumes at section {first}: "
                + "; ".join(f"#{f['index']} '{f['title'][:40]}': {f['error'][:120]}" for f in failed)
            )
            self.structured_loader.fail_run(
                run_id,
                error_message=f"{len(failed)} section(s) failed; resume at section {first}",
                error_details={"sections_failed": failed, "result": result},
            )
            return result
        self.structured_loader.complete_run(run_id, result)
        logger.info(f"Ingestion complete in {fmt_duration(time.perf_counter() - started)}: {result}")
        return result

    def _checkpoint(self, run_id: int, *, pages_processed: int, last_processed_page: int,
                    counters: dict | None = None) -> None:
        """Record progress; the loader stamps the heartbeat that tells a crashed
        `processing` run from a live one (BUG-4). `counters` — what the sections
        before the checkpoint produced — rides along from the section loop so a
        resume can start its stats there (BUG-53); the extraction-stage
        heartbeats pass none and leave the stored ones as they are."""
        extra = {} if counters is None else {"counters": counters}
        self.structured_loader.update_run_progress(
            run_id, pages_processed=pages_processed, last_processed_page=last_processed_page, **extra
        )

    def _find_resumable_run(self, file_hash: str | None, config_snapshot: dict,
                            source_id: int | None = None) -> tuple[int, int] | None:
        """(run_id, sections already done) for the newest unfinished run of this
        file that may be resumed, else None (BUG-4). Takes a failed run or a
        stale `started` / `processing` one (a crash or kill that never reached
        `fail_run`), and refuses a run made under another config_snapshot
        (`resume_decision`). An abandoned stale run is marked failed so it stops
        looking live. Only runs of `source_id` are considered, and none older
        than a completed run of the file (BUG-55, `latest_unfinished_run`)."""
        run = self.structured_loader.latest_unfinished_run(file_hash, STALE_RUN_MINUTES, source_id=source_id)
        action, reason = resume_decision(run, config_snapshot)
        if action == "resume" and run is not None:
            how = "failed" if run["status"] == "failed" else f"stale {run['status']}"
            logger.info(f"  Found resumable {how} run #{run['id']} — {run['last_processed_page'] or 0} section(s) already done")
            return run["id"], run["last_processed_page"] or 0
        if reason:
            logger.warning(f"  Not resuming: {reason}")
        if action == "abandon" and run is not None and run["status"] != "failed":
            self.structured_loader.fail_run(run["id"], error_message="abandoned: " + reason)
        return None

    def _process_structured(self, section, source, source_id: int, stats: IngestStats) -> bool:
        """The book path's structured loaders for PROGRAM_TEMPLATE / TABLE /
        EXERCISE_DESCRIPTION sections. Returns False to send the section down
        the prose path instead (a TABLE with no pre-parsed rows, I-M2; an
        article's exercise section)."""
        match section.content_type:
            case ContentType.PROGRAM_TEMPLATE:
                program = self._parse_program_template(section, source, source_id)
                # load_program returns None on validation skip or dedup —
                # count only real inserts (ING-M5)
                if self.structured_loader.load_program(program) is not None:
                    stats.programs += 1
                return True
            case ContentType.TABLE:
                # Tables are chunked as prose (REFAC-4). The classifier never
                # pre-parses rows, and nothing in the agent reads
                # percentage_schemes; JSON seed files still load structured
                # rows through StructuredLoader.load_json.
                return False
            case ContentType.EXERCISE_DESCRIPTION:
                # A paper's "Isometric Mid-Thigh Pull" section says how a test was
                # run. Loading it put a test in the catalogue the generator picks
                # from and left its text out of the chunks (Suarez 2019, run 1313).
                if source.doc_type == "article":
                    return False
                exercise = self._parse_exercise(section, source_id)
                # _parse_exercise returns {} when no name was found, and
                # load_exercise returns None on failure — count only real
                # inserts (audit5-M1, cf. ING-M5)
                if exercise and self.structured_loader.load_exercise(exercise) is not None:
                    stats.exercises += 1
                return True
        return False

    def _quarantine_source(self, source_id: int) -> int | None:
        return run_quarantine_pass(source_id, self.settings)

    def _extract_concurrently(self, pending: list[tuple[int, str]], source,
                              source_id: int) -> Generator[tuple[int, int, str | None], None, None]:
        """Extract the queued principle sections PRINCIPLE_CONCURRENCY at a time
        and load them, in order (PERF-18; providers without Message Batches).
        Yields `(section index, principles loaded, error or None)` per section.

        The calls run in worker threads, every DB write on this one. A failed
        section is reported and the rest carry on; an LLMRunStop (402, declined
        flex) is re-raised at its section, after the ones before it, and no
        call for a later section starts. Replies still in flight then are waited
        for and dropped: the resume extracts those sections again."""
        _ = self.principle_extractor.client          # built once, before the workers ask for it
        finished = threading.Event()
        # Where a run stop was raised. Only later sections are cancelled: an earlier
        # one may still be about to start, and must not be filed as failed.
        stops: list[int] = []

        def extract(index: int, text: str):
            if finished.is_set() or any(stop < index for stop in stops):
                raise CancelledError("the run was stopped")
            try:
                return self.principle_extractor.extract(text=text, source_title=source.title, source_id=source_id)
            except LLMRunStop:
                stops.append(index)
                raise

        pool = ThreadPoolExecutor(max_workers=PRINCIPLE_CONCURRENCY)
        try:
            for index, future in [(index, pool.submit(extract, index, text)) for index, text in pending]:
                try:
                    principles = future.result()
                    self.structured_loader.load_principles(principles, source_id)
                except Exception as e:
                    logger.error(f"Principle extraction failed for section {index}: {e}")
                    self._rollback_connections()
                    yield index, 0, f"{type(e).__name__}: {e}"
                else:
                    yield index, len(principles), None
        finally:
            finished.set()
            pool.shutdown(wait=True, cancel_futures=True)

    def _flush_principle_batch(self, pending: list[tuple[int, str]], source, source_id: int,
                               failed: list[dict] | None = None, loaded: dict[int, int] | None = None) -> int:
        """Extract the queued principle sections as one Message Batch and load
        them section by section (COST-1). Returns the number of principles.

        The section loop never checkpoints past the first queued section, so a
        failed batch (or an abort before the flush) leaves the checkpoint there
        and a resumed run re-queues them instead of skipping them.

        A single section whose extraction failed (a failed or missing window,
        an unparseable reply) or whose load failed is rolled back and skipped,
        and reported in `failed` as `{index, title: "", error}` (BUG-54) — the
        caller adds it to `stats["sections_failed"]`, so the checkpoint stops
        before it and the run is marked failed. `loaded` receives
        `{section index: principles loaded}` for the checkpoint's counters.
        """
        logger.info(f"Principle extraction: {len(pending)} section(s) queued for one batch")
        failures: dict[str, str] = {}
        extracted = self.principle_extractor.extract_batch(
            [(str(idx), text, source.title) for idx, text in pending], failures
        )
        total = 0
        for idx, _text in pending:
            error = failures.get(str(idx))
            if error is None:
                principles = extracted.get(str(idx), [])
                try:
                    self.structured_loader.load_principles(principles, source_id)
                    total += len(principles)
                    if loaded is not None:
                        loaded[idx] = len(principles)
                    continue
                except Exception as e:
                    logger.error(f"Error loading principles for section {idx}: {e}")
                    self._rollback_connections()
                    error = f"{type(e).__name__}: {e}"
            else:
                logger.error(f"Principle extraction failed for section {idx}: {error}")
                error = f"principle extraction failed ({error})"
            if failed is not None:
                failed.append({"index": idx, "title": "", "error": error})
        return total

    @staticmethod
    def _select_chunker(source, pages: list[str]) -> SemanticChunker:
        """The chunk profile for a source. A title in SOURCE_PROFILE_MAP wins for
        every type: papers are ingested with --type article and used to get web
        sizing, never the `research` profile they are mapped to. Unmapped
        articles keep dynamic sizing; everything else falls back to for_source."""
        mapped = SemanticChunker.mapped_profile(source.title)
        if mapped is not None:
            return SemanticChunker(source_profile=mapped)
        if source.doc_type == "article":
            return SemanticChunker.for_web_article(sum(len(p.split()) for p in pages))
        return SemanticChunker.for_source(source.title)

    @staticmethod
    def _prepare_pdf_pages(pages: list[str]) -> list[str]:
        """Turn per-page PDF text into a single document for classification (RAG-H1).

        Strips running heads and page numbers, then joins pages so sentences and
        paragraphs that cross a page break are whole again. Returns a one-element
        list so the caller's per-item loop is unchanged.
        """
        from extractors.page_text import join_pages, strip_running_heads
        cleaned = strip_running_heads(pages)
        doc = join_pages(cleaned)
        logger.info(
            f"Joined {len(pages)} PDF page(s) into one document "
            f"({len(doc):,} chars, {doc.count(chr(10) * 2) + 1} paragraphs)"
        )
        return [doc] if doc.strip() else []

    @staticmethod
    def _hash_file(path: Path) -> str | None:
        """SHA-256 hash of a file for change detection. Returns None if file unreadable."""
        try:
            return file_sha256(path)
        except OSError:
            return None

    _infer_chunk_type = staticmethod(infer_chunk_type)

    def _rollback_connections(self) -> None:
        """Roll back both loader connections after a section-level error."""
        self.sections.rollback()

    def _parse_program_template(self, section, source, source_id) -> dict:
        """Convert a detected program section into structured JSONB format via LLM.

        For sections exceeding TEMPLATE_WINDOW_CHARS, the first window is parsed
        normally for metadata + initial weeks; the rest are parsed with a
        continuation prompt that extracts only weeks after the last seen week_number.
        """
        parsed = parse_program_template_text(
            self.llm_client(), self.settings.template_model or self.settings.llm_model, self.settings.llm_max_tokens,
            section.content, source.title,
        )

        program_structure = {k: v for k, v in parsed.items() if k not in PROGRAM_TEMPLATE_COLUMN_KEYS}

        # Infer duration_weeks from parsed weeks array when LLM returned 0.
        # `or`-chain, not .get(key, default): an explicit JSON null (key
        # present) returned None and bypassed the ==0 inference, losing the
        # template downstream (audit3-L1)
        duration_weeks = parsed.get("duration_weeks") or section.metadata.get("duration_weeks") or 0
        if duration_weeks == 0 and "weeks" in parsed:
            duration_weeks = len(parsed["weeks"])

        # Infer sessions_per_week from first week's session count when LLM returned 0
        sessions_per_week = parsed.get("sessions_per_week") or section.metadata.get("sessions_per_week") or 0
        if sessions_per_week == 0 and parsed.get("weeks"):
            first_week = parsed["weeks"][0]
            if isinstance(first_week, dict) and "sessions" in first_week:
                sessions_per_week = len(first_week["sessions"])

        # Prefer a distinguishing name: nothing ever sets "program_name", so the
        # old fallback gave EVERY template of a source the same name (audit2-H1).
        # The section title (set by the classifier) usually names the actual
        # program; the source-title form remains the last resort.
        section_title = str(section.metadata.get("title") or "").strip()
        default_name = (
            f"{section_title} ({source.title})" if section_title
            else f"Program from {source.title}"
        )
        return {
            "name": section.metadata.get("program_name", default_name)[:300],
            "source_id": source_id,
            "athlete_level": parsed.get("athlete_level", section.metadata.get("athlete_level", "any")),
            "goal": parsed.get("goal", section.metadata.get("goal", "general_strength")),
            "duration_weeks": duration_weeks,
            "sessions_per_week": sessions_per_week,
            "program_structure": program_structure or {},
        }

    def _parse_exercise(self, section, source_id) -> dict:
        """Parse exercise description into taxonomy entry using heuristics.

        Extracts the exercise name from the section title or a standalone name
        line in the content, then infers movement_family and category from
        standard weightlifting naming conventions.
        """
        # Try title first (set by section splitter for markdown / numbered headings)
        title = _HEADING_PREFIX_RE.sub("", section.metadata.get("title", ""))
        name = re.sub(r"^The\s+", "", title, flags=re.IGNORECASE).strip()

        if not name:
            # Fall back: find the exercise name as a standalone line in content
            match = re.search(
                r"^(?:The\s+)?(?:Power|Hang|Block|Muscle|Tall|Deficit|Pause|Tempo|No[- ]Feet)?\s*"
                r"(?:Snatch|Clean|Jerk|Squat|Pull|Press|Deadlift|RDL|Push Press|Snatch Balance)"
                r"\s*(?:\(.*?\))?\s*$",
                section.content,
                re.MULTILINE | re.IGNORECASE,
            )
            name = match.group(0).strip() if match else ""
            name = re.sub(r"^The\s+", "", name, flags=re.IGNORECASE).strip()

        if not name or len(name) > _CATALOGUE_NAME_MAX_CHARS or _is_chapter_heading_name(name):
            return {}

        name_lower = name.lower()

        # Infer movement family (shared.exercise_mapping.MOVEMENT_FAMILY_PATTERNS,
        # first match wins). No match means the heading names no movement at
        # all ("Chapter 15", "Course Corrections"); such a row is not an
        # exercise (Dan John re-ingest, 2026-09-16) — drop it here instead of
        # logging an error. Since DOG-2g accessories (rows, planks, good
        # mornings, carries, jumps) have families too, not only the lifts.
        family = infer_movement_family(name)
        if family is None:
            logger.debug(f"Not cataloguing '{name}' as an exercise: no movement keyword")
            return {}

        # Infer category from family and name modifiers
        if family in ACCESSORY_FAMILIES:
            category = "accessory"
        elif any(kw in name_lower for kw in EXERCISE_VARIATION_MODIFIERS):
            category = "variation"
        elif family in EXERCISE_STRENGTH_FAMILIES:
            category = "strength"
        else:
            category = "competition_variant"

        # First sentence of the description as primary_purpose
        content = section.content.strip()
        first_sentence = content.split(".")[0][:400].strip() if content else ""

        return {
            "name": name,
            "category": category,
            "movement_family": family,
            "primary_purpose": first_sentence,
            "faults_addressed": [],
            "source_id": source_id,
        }


# Section titles that name a whole movement, not an exercise: a book's "The
# Pull" / "PULL" / "Squat" chapters were catalogued as exercises and then shown
# to the generator as "The Pull [pull] — typical: None-None sets" (DOG-1).
# DOG-2g added the accessory family words ("Rows", "Carries", "Jumps").
_GENERIC_MOVEMENT_HEADINGS = frozenset({
    "pull", "squat", "press", "lift", "lifts", "the lifts",
    "row", "rows", "carry", "carries", "jump", "jumps", "jumping", "core", "abs", "accessories",
})


# Heading marks and a section number in front of a title ("### 2.5. Foo", "3. Foo").
# A bare leading number stays: "2 Position Snatch" is a name.
_HEADING_PREFIX_RE = re.compile(r"^\s*(?:#+\s*)?(?:\d+(?:\.\d+)*\.\s+|\d+(?:\.\d+)+\s+)?")

# A longer "name" is a sentence or a paper's heading; the catalogue's longest is 33.
_CATALOGUE_NAME_MAX_CHARS = 60


_CHAPTER_HEADING_RE = re.compile(r"^(chapter|part|section|appendix|lesson|week|day)\b", re.I)


def _is_chapter_heading_name(name: str) -> bool:
    """True for an all-caps heading, a "Chapter 15"-style heading or a bare
    movement word — none of them a catalogue entry."""
    bare = " ".join(name.split())
    if bare.isupper() and len(bare) > 1:
        return True
    if _CHAPTER_HEADING_RE.match(bare):
        return True
    return bare.lower() in _GENERIC_MOVEMENT_HEADINGS


def _page_list(value: str) -> frozenset[int]:
    """argparse type for `--blank-pages 15,33,50` / `--flip-pages 40,47-57,118-319`:
    a set of 1-based page numbers; `a-b` is an inclusive range."""
    pages: set[int] = set()
    try:
        for part in (v.strip() for v in value.split(",")):
            if not part:
                continue
            lo, _, hi = part.partition("-")
            first, last = int(lo), int(hi or lo)
            if last < first:
                raise argparse.ArgumentTypeError(f"range {part!r} runs backwards")
            pages.update(range(first, last + 1))
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected comma-separated page numbers or ranges, got {value!r}") from None
    if any(p < 1 for p in pages):
        raise argparse.ArgumentTypeError("page numbers start at 1")
    return frozenset(pages)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Ingest weightlifting programming source material")
    parser.add_argument("--source", required=True, help="Path to source file (PDF, JSON, HTML, EPUB, TXT)")
    parser.add_argument("--title", required=True, help="Document title")
    parser.add_argument("--author", default="Unknown", help="Author name")
    parser.add_argument("--type", default="book",
                        choices=["book", "article", "program", "structured", "website"],
                        help="Source document type")
    parser.add_argument("--vision", action="store_true",
                        help="Enable vision OCR (settings.vision_model) as the fallback for image-only PDFs (paid)")
    parser.add_argument("--force-vision", action="store_true",
                        help="With --vision: ignore the PDF's text layer and OCR every page "
                             "(old OCR layers are one block per line and lose paragraphs)")
    parser.add_argument("--max-pages", type=int, default=0, metavar="N",
                        help="Only process the first N pages (useful for test runs)")
    parser.add_argument("--contextualize", action="store_true",
                        help="Write an LLM retrieval-context prefix into each chunk before embedding (RAG-M3; "
                             "one short call per chunk)")
    parser.add_argument("--context-model", default=None,
                        help="Model for --contextualize (default: settings.light_model)")
    parser.add_argument("--batch", action="store_true",
                        help="Send principle extraction and vision OCR through the Message Batches API "
                             "(half price, minutes-to-hours of latency; COST-1)")
    parser.add_argument("--ocr-postcorrect", action="store_true",
                        help="OCR-QA: send pages still garbled after the view check to the light model for "
                             "guarded OCR error correction (kept only if the garbled share drops, length ±10%%)")
    parser.add_argument("--no-quarantine", action="store_true",
                        help="Skip the Jev junk pass over the new source's chunks at the end of the run")
    parser.add_argument("--no-principle-audit", action="store_true",
                        help="Keep principle numbers the source text never states (skip the PRIN-AUDIT pass)")
    parser.add_argument("--no-split-spreads", action="store_true",
                        help="Send two-page spread scans to vision OCR whole instead of as left / right halves")
    parser.add_argument("--blank-pages", type=_page_list, default=frozenset(), metavar="N,N,...",
                        help="OCR-QA: 1-based pages checked by eye that carry no text (photo plates, "
                             "chapter-opener photos, a back cover). Every view reads them as blank, which "
                             "otherwise fails the run as unresolved; a listed page that produced text "
                             "still fails it")
    parser.add_argument("--flip-pages", type=_page_list, default=frozenset(), metavar="N,N-M,...",
                        help="OCR-FLIP: 1-based pages scanned upside down — rendered turned 180° before vision "
                             "OCR (cached pages listed here are re-OCR'd once). The OCR gate turns a page it "
                             "reads reversed on its own; list the rest (Vorobyev: every /Rotate 270 page)")
    parser.add_argument("--no-ocr-cache", action="store_true",
                        help="Ignore sources/.ocr_cache and transcribe every page again (ING-M5)")
    parser.add_argument("--classifier", choices=("heuristic", "jev"), default="heuristic",
                        help="Section router: heuristic + LLM fallback (default) or one Jev Choice per section "
                             "(JEV-1c; needs TYPESAFE_API_KEY)")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """The CLI. Returns the exit code: 1 when a section failed (the run is marked
    failed; the same command again resumes it)."""
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    settings = Settings()
    settings.ensure_working_dirs()
    pipeline = IngestionPipeline(settings, IngestOptions.from_args(args))

    doc = SourceDocument(
        path=Path(args.source),
        title=args.title,
        author=args.author,
        doc_type=args.type,
    )
    result = pipeline.ingest(doc)
    totals = result.get("spend")
    print(f"\nIngestion result: { {k: v for k, v in result.items() if k != 'spend'} }")
    if totals:
        print(spend.summary(totals))
    return 1 if result.get("sections_failed") else 0


if __name__ == "__main__":
    raise SystemExit(main())
