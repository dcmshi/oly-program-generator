# pipeline.py
"""
Main ingestion pipeline orchestrator.

Usage:
    python pipeline.py --source ./sources/catalyst_athletics.pdf --title "Olympic Weightlifting" --author "Greg Everett" --type book
    python pipeline.py --source ./sources/prilepin_data.json --type structured
    python pipeline.py --source ./sources/article.html --title "Peaking for Competition" --author "Greg Everett" --type article
"""

import argparse
import hashlib
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from config import Settings
from extractors.pdf_extractor import PDFExtractor
from loaders.structured_loader import StructuredLoader
from loaders.vector_loader import VectorLoader
from processors.chunker import SemanticChunker, SourceProfile
from processors.classifier import ContentClassifier, ContentType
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

from shared import spend
from shared.constants import INGEST_STALE_RUN_MINUTES as STALE_RUN_MINUTES
from shared.exercise_mapping import ACCESSORY_FAMILIES, infer_movement_family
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

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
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


_TEMPLATE_WINDOW_CHARS = 5000
_TEMPLATE_WINDOW_OVERLAP = 500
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

# The counters a checkpoint carries, so a resumed run's totals cover the whole
# file (BUG-53).
RUN_COUNTER_KEYS: tuple[str, ...] = (
    "prose_chunks", "prose_chunks_valid", "prose_chunks_quarantined", "chunks_loaded",
    "chunks_skipped_dedup", "principles", "programs", "exercises", "tables_parsed",
)


def run_counters(stats: dict) -> dict[str, int]:
    """The `RUN_COUNTER_KEYS` of a stats dict as ints (missing / non-int → 0)."""
    out = {}
    for key in RUN_COUNTER_KEYS:
        value = stats.get(key, 0)
        out[key] = value if isinstance(value, int) and not isinstance(value, bool) else 0
    return out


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

    Sections over `_TEMPLATE_WINDOW_CHARS` are read in overlapping windows: the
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

    # --- First chunk: full parse for metadata + initial weeks ---
    parsed = {}
    try:
        parsed = _llm_call(_PROGRAM_PARSE_PROMPT.format(text=content[:_TEMPLATE_WINDOW_CHARS]),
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
    if len(content) > _TEMPLATE_WINDOW_CHARS:
        parsed.setdefault("weeks", [])
        # is-not-None: a null week_number here hit max({1, None}) below —
        # TypeError outside the try, whole template lost (audit3-L2)
        seen_weeks = {
            w["week_number"] for w in parsed["weeks"]
            if isinstance(w, dict) and w.get("week_number") is not None
        }
        step = _TEMPLATE_WINDOW_CHARS - _TEMPLATE_WINDOW_OVERLAP
        offset = step
        empty_streak = 0
        while offset < len(content):
            last_week = max(seen_weeks, default=0)
            chunk = content[offset : offset + _TEMPLATE_WINDOW_CHARS]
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
            offset += step
    return parsed


@dataclass
class SourceDocument:
    path: Path
    title: str
    author: str
    doc_type: str  # 'book', 'article', 'program', 'structured'


class IngestionPipeline:
    def __init__(self, settings: Settings, use_vision: bool = False, max_pages: int = 0,
                 contextualize: bool = False, context_model: str | None = None,
                 batch: bool = False, classifier: str = "heuristic", ocr_cache: bool = True,
                 force_vision: bool = False, ocr_postcorrect: bool = False, quarantine: bool = True,
                 principle_audit: bool = True, split_spreads: bool = True,
                 blank_pages: frozenset[int] = frozenset(), flip_pages: frozenset[int] = frozenset()):
        self.settings = settings
        self.flip_pages = frozenset(flip_pages)
        self.max_pages = max_pages
        # recorded in the run's config_snapshot: each changes the page text (BUG-55)
        self.use_vision = use_vision
        self.force_vision = force_vision
        self.split_spreads = split_spreads
        self.ocr_postcorrect = ocr_postcorrect
        self.blank_pages = frozenset(blank_pages)
        # COST-1: principle extraction (the dominant ingestion spend) and vision
        # OCR go through the Message Batches API at half price. Principle
        # sections are queued during the section loop and flushed as one batch
        # after it; a batch that fails rewinds the checkpoint so a rerun re-queues
        # them (their prose chunks dedup by hash, so the rerun is cheap).
        # Message Batches exist on the first-party API only.
        if batch and not supports_batches(settings):
            logger.warning(f"--batch ignored: provider {settings.llm_provider!r} has no Message Batches — running synchronously")
            batch = False
        self.batch = batch
        # RAG-M3: LLM-written retrieval context per chunk (opt-in — one short
        # call per chunk; run it on the re-ingest so chunks are embedded once)
        self.contextualize = contextualize
        self.context_model = light_model_for(settings, context_model)
        # Build Anthropic client for vision OCR fallback (opt-in via --vision flag)
        _anthropic_client = create_llm_client(settings) if (use_vision or force_vision) else None
        self.pdf_extractor = PDFExtractor(
            anthropic_client=_anthropic_client, vision_model=settings.vision_model, batch=batch, ocr_cache=ocr_cache,
            force_vision=force_vision, ocr_postcorrect=ocr_postcorrect,
            postcorrect_model=light_model_for(settings, None), split_spreads=split_spreads,
            blank_pages=blank_pages, flip_pages=self.flip_pages,
        )
        self.quarantine = quarantine
        self.principle_audit = principle_audit
        self.classifier = ContentClassifier(settings, classifier=classifier)
        self.classifier_name = classifier
        self.principle_extractor = PrincipleExtractor(settings)
        self.vector_loader = VectorLoader(settings)
        self.structured_loader = StructuredLoader(settings)
        self.sections = SectionProcessor(
            settings, self.vector_loader, self.structured_loader, self.principle_extractor,
            contextualize=self.contextualize, context_model=self.context_model,
        )

    def ingest(self, source: SourceDocument) -> dict:
        """Full ingestion pipeline for a single source document (`_ingest`),
        with a spend ledger open for the run (COST-2): its totals go into the
        run's stats as `spend`, so `ingestion_runs.result` (or
        `error_details.result` on a failed run) records what the run paid."""
        with spend.track() as ledger:
            return self._ingest(source, ledger)

    def _ingest(self, source: SourceDocument, ledger: spend.SpendLedger) -> dict:
        """Full ingestion pipeline for a single source document.

        Steps:
            1. Upsert source record in DB, get source_id
            2. Hash the source file; check for a resumable failed run
            3. Create an ingestion_runs row (or resume the existing one)
            4. Extract raw text from the document
            5. Classify content sections and route to processors
            6. Load processed data into DB
            7. Mark run complete (or failed on exception)
        """
        logger.info(f"Starting ingestion: {source.title} by {source.author}")

        # ── Step 1: Upsert source record ──────────────────────
        source_id = self.structured_loader.upsert_source(
            title=source.title,
            author=source.author,
            source_type=source.doc_type,
        )
        logger.info(f"Source record ID: {source_id}")

        stats = {
            "source_id": source_id,
            "prose_chunks": 0,
            "prose_chunks_valid": 0,
            "prose_chunks_quarantined": 0,
            "chunks_loaded": 0,
            "chunks_skipped_dedup": 0,
            "principles": 0,
            "programs": 0,
            "exercises": 0,
            "tables_parsed": 0,
            "sections_failed": [],     # {index, title, error} per section the loop dropped (BUG-3)
        }

        # ── Step 2: Hash the file for change detection / resumability ──
        file_hash = self._hash_file(source.path)
        config_snapshot = {
            "embedding_model": self.settings.embedding_model,
            "llm_model": self.settings.llm_model,
            "template_model": getattr(self.settings, "template_model", "") or self.settings.llm_model,
            "vision_model": getattr(self.settings, "vision_model", "") or self.settings.llm_model,
            "batch_size": self.settings.batch_size,
            "validate_chunks": self.settings.validate_chunks,
            "batch": self.batch,
            # these change the section list or what a section stores, so a run
            # resumes only under the same values (BUG-4)
            "max_pages": self.max_pages,
            "classifier": self.classifier_name,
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
            config_snapshot["flip_pages"] = sorted(self.flip_pages)

        # Resume a failed or crashed run of the same file, for this source,
        # under the same settings
        resume_from = 0
        resumable = self._find_resumable_run(file_hash, config_snapshot, source_id=source_id)
        resumed = resumable is not None
        if resumable:
            run_id, resume_from = resumable
            logger.info(f"Resuming run #{run_id} from section {resume_from}")
            self.structured_loader.update_run_status(run_id, "started")
            # BUG-53: start the counters where the checkpoint left them, so the
            # completed run records the whole file and not the resumed tail
            earlier = self.structured_loader.run_counters(run_id)
            if isinstance(earlier, dict):
                own = run_counters(stats)
                stats.update({key: own[key] + value for key, value in run_counters(earlier).items()})
            stats["resumed_from_section"] = resume_from
        else:
            run_id = self.structured_loader.create_run(
                source_id=source_id,
                file_path=str(source.path),
                file_hash=file_hash,
                config_snapshot=config_snapshot,
            )

        try:
            # ── Step 3: Extract raw text ──────────────────────
            if source.path.suffix == ".json":
                count = self.structured_loader.load_json(source.path, source_id)
                stats["tables_parsed"] = count
                logger.info(f"Loaded {count} structured records from JSON")
                stats["spend"] = ledger.totals()
                self.structured_loader.complete_run(run_id, stats)
                return stats

            import time
            run_started = time.perf_counter()
            with Stage("1/3 Extract text", logger, source.path.name):
                if source.path.suffix == ".pdf":
                    # OCR heartbeat: pages_processed ticks per group so `ingestion_runs`
                    # shows the run is alive; the section loop overwrites it afterwards.
                    # last_processed_page stays at resume_from: 0 here made a resumed run that
                    # crashed again during OCR start over from section 0.
                    self.pdf_extractor.heartbeat = lambda done, total: self._checkpoint(
                        run_id, pages_processed=done, last_processed_page=resume_from
                    )
                    pages = self.pdf_extractor.extract(source.path, max_pages=self.max_pages)
                    self.pdf_extractor.heartbeat = None
                    ocr_report = getattr(self.pdf_extractor, "last_ocr_report", None)
                    if ocr_report:
                        # OCR-QA: the page-level verdicts travel with the run stats
                        # so success / failure records say which pages to check by hand.
                        stats["ocr_pages"] = ocr_report["pages"]
                        stats["ocr_pages_suspect"] = ocr_report["pages_suspect"]
                        stats["ocr_pages_unresolved"] = ocr_report["pages_unresolved"]
                        if ocr_report.get("pages_declared_blank"):
                            stats["ocr_pages_declared_blank"] = ocr_report["pages_declared_blank"]
                        stats["ocr_pages_refused"] = ocr_report.get("pages_refused", [])
                        stats["ocr_verdicts"] = ocr_report["verdicts"]
                elif source.path.suffix in (".html", ".htm"):
                    from extractors.html_extractor import extract_text_from_html
                    pages = [extract_text_from_html(source.path)]
                elif source.path.suffix == ".epub":
                    from extractors.epub_extractor import extract_text_from_epub
                    pages = extract_text_from_epub(source.path)
                else:
                    pages = [source.path.read_text(encoding="utf-8")]
                if self.max_pages and source.path.suffix != ".pdf":
                    pages = pages[: self.max_pages]           # ING-L4: --max-pages for EPUB items / HTML / TXT too

            total_chars = sum(len(p) for p in pages)
            logger.info(
                f"Extracted {len(pages)} page(s) / {total_chars:,} characters "
                f"from {source.path.name}"
            )

            if source.path.suffix == ".pdf":
                unresolved = stats.get("ocr_pages_unresolved", [])
                if isinstance(unresolved, list) and unresolved:
                    raise ValueError(
                        f"OCR left {len(unresolved)} page(s) unresolved: {unresolved}. "
                        "Run failed before classification; check the scan or OCR settings, then re-run to resume."
                    )
                if not any(p.strip() for p in pages):
                    raise ValueError(
                        f"No text extracted from {source.path.name}. "
                        "For a scanned PDF, re-run with --vision."
                    )

            # Update run with page count (the checkpoint stays where a resume found it)
            self._checkpoint(run_id, pages_processed=0, last_processed_page=resume_from)

            # ── Step 4: Select chunker profile ────────────────
            chunker = self._select_chunker(source, pages)
            logger.info(
                f"Using chunk profile: {chunker.source_profile.value} "
                f"(size={chunker.chunk_size}, overlap={chunker.chunk_overlap})"
            )

            # Soviet-era scanned sources carry systematic OCR errors — correct
            # them after extraction, before classification/chunking (I-L3).
            if chunker.source_profile == SourceProfile.DATA_HEAVY_SOVIET:
                from processors.ocr_corrections import apply_ocr_corrections
                pages = [apply_ocr_corrections(p) for p in pages]
                logger.info("Applied Soviet-era OCR corrections to extracted pages")

            # ── Step 5: Classify and route sections ───────────
            # EPUB items are logical chapters and are classified individually.
            # PDF pages are NOT logical units: classifying them one by one made
            # chunk = page for every PyMuPDF source (RAG-H1), so pages are
            # cleaned of running heads/folios and joined into one document first;
            # the classifier then caps sections at paragraph boundaries.
            with Stage("2/3 Classify sections", logger, f"{len(pages)} page(s), classifier={self.classifier_name}"):
                if source.path.suffix == ".pdf":
                    pages = self._prepare_pdf_pages(pages)
                all_sections = []
                classify_progress = Progress(len(pages), logger, label="page", every=max(1, len(pages) // 10))
                for p_idx, page_text in enumerate(pages):
                    if page_text.strip():
                        page_sections = self.classifier.classify_sections(page_text, source.title)
                        all_sections.extend(page_sections)
                    classify_progress.tick(p_idx + 1, f"sections={len(all_sections)}")
                by_type = {}
                for sec in all_sections:
                    by_type[sec.content_type.value] = by_type.get(sec.content_type.value, 0) + 1
                logger.info(f"Classified {len(all_sections)} sections across {len(pages)} page(s): "
                            + ", ".join(f"{k}={v}" for k, v in sorted(by_type.items(), key=lambda kv: -kv[1])))

            target = SectionTarget(source_id=source_id, title=source.title, author=source.author,
                                   chunker=chunker, run_id=run_id)
            with Stage("3/3 Route sections", logger, f"{len(all_sections) - resume_from} to process"):
                stats = self._route_sections(all_sections, target, stats, source, run_id, resume_from)
            failed = stats["sections_failed"]

            # ── Step 6a: strip principle numbers the text never states (PRIN-AUDIT) ─
            # Checked against the whole document just classified, so rules from
            # PRINCIPLE-only sections (never chunked) are judged on their text.
            # A resumed run always gets both passes (BUG-53): they cover the
            # whole source and are idempotent, and the sections done before the
            # failure never had them — gating on this run's counters skipped
            # them whenever the resumed tail produced nothing.
            if self.principle_audit and (stats["principles"] or resumed):
                from principle_audit import run_audit_pass
                stats["principle_audit"] = run_audit_pass(source_id, self.settings, "\n\n".join(pages))

            # ── Step 6b: Jev junk pass over this source's chunks ─
            if self.quarantine and (stats.get("chunks_loaded", 0) or resumed):
                stats["chunks_quarantined_jev"] = self._quarantine_source(source_id)

            # ── Step 7: Mark complete — or failed, so the next run retries ─
            # A dropped section used to leave the run `completed` with nothing
            # in `result` to say so, and later checkpoints skipped it for good
            # (BUG-3). The checkpoint never passed the first failed section, so
            # marking the run failed makes the next run of this file resume there.
            stats["spend"] = ledger.totals()
            if failed:
                first = min(f["index"] for f in failed)
                logger.error(
                    f"{len(failed)} of {len(all_sections)} section(s) failed — run #{run_id} marked failed; "
                    f"the next run of this file resumes at section {first}: "
                    + "; ".join(f"#{f['index']} '{f['title'][:40]}': {f['error'][:120]}" for f in failed)
                )
                self.structured_loader.fail_run(
                    run_id,
                    error_message=f"{len(failed)} section(s) failed; resume at section {first}",
                    error_details={"sections_failed": failed, "result": stats},
                )
                return stats
            self.structured_loader.complete_run(run_id, stats)
            logger.info(f"Ingestion complete in {fmt_duration(time.perf_counter() - run_started)}: {stats}")
            return stats

        # LLMRunStop (flex declined, key expired, no credit) and KeyboardInterrupt are BaseExceptions: stop, and leave
        # the run failed so the next run resumes from its checkpoint (BUG-4 —
        # a Ctrl-C used to leave it `processing`, which nothing resumed).
        except (Exception, LLMRunStop, KeyboardInterrupt) as e:
            import traceback
            # a SQL error leaves the connection in an aborted transaction, and
            # fail_run would then raise over the original error
            self._rollback_connections()
            stats["spend"] = ledger.totals()
            mark_run_failed(self.structured_loader, run_id, e,
                            {"traceback": traceback.format_exc(), "result": stats})
            raise

    def _route_sections(self, all_sections: list, target: SectionTarget, stats: dict, source,
                        run_id: int, resume_from: int) -> dict:
        """Route every section from `resume_from` on through the SectionProcessor
        and checkpoint after each. A section that raises is rolled back, recorded
        in `stats["sections_failed"]` and skipped; the checkpoint never moves past
        the first failed section, so a resume retries it (BUG-3). FlexUnavailable
        and KeyboardInterrupt are not Exceptions and stop the loop.

        Each checkpoint carries the counters of the sections before it (BUG-53):
        what a resume brought in (`stats` on entry) plus each finished section's
        own share. Sections past a held checkpoint are left out — a resume
        repeats them and counts them then."""
        source_id = target.source_id
        failed: list[dict] = stats["sections_failed"]
        pending_principles: list[tuple[int, str]] = []   # (section index, text) — batch mode
        produced: dict[int, dict[str, int]] = {}         # section index → the counters it added
        carried = run_counters(stats)                    # counters of the sections before `through[0]`
        through = [resume_from]

        def counters_before(done: int) -> dict[str, int]:
            # the checkpoint only moves forward, so this is one pass over the sections
            while through[0] < done:
                for key, value in produced.get(through[0], {}).items():
                    carried[key] += value
                through[0] += 1
            return dict(carried)

        def structured(sec, st):
            return self._process_structured(sec, source, source_id, st)

        def checkpoint_limit(default: int) -> int:
            # never past a section whose principles are still queued (--batch) or
            # that failed: a resume must reach both again
            held = [idx for idx, _ in pending_principles] + [f["index"] for f in failed]
            return min(held, default=default)

        route_progress = Progress(len(all_sections), logger, label="section", every=1)
        for i, section in enumerate(all_sections):
            if i < resume_from:
                continue  # already processed in the prior (failed) run — skip (I-M1)
            if not section.content.strip():
                continue
            title = str(section.metadata.get("title", "") or "")
            route_progress.tick(
                i + 1,
                f"{section.content_type.value} '{title[:40]}' "
                f"({len(section.content):,} ch) · chunks={stats['chunks_loaded']} principles={stats['principles']} "
                f"programs={stats['programs']}",
            )
            before = run_counters(stats)
            try:
                stats = self.sections.process(
                    section, target, stats,
                    structured=structured,
                    queue_principles=(lambda text, i=i: pending_principles.append((i, text))) if self.batch else None,
                )
            except Exception as e:
                logger.error(f"Error processing section {i} '{title or 'unknown'}': {e}")
                self._rollback_connections()
                failed.append({"index": i, "title": title, "error": f"{type(e).__name__}: {e}"})
                continue
            produced[i] = {key: value - before[key] for key, value in run_counters(stats).items()}
            # Checkpoint after every section (RESUME-1 — every 10 re-paid up to 9
            # sections' extraction / context / embedding on a resume). Store the
            # COUNT processed (i + 1), so a resume skips exactly the done sections
            # and the pre-loop 0 checkpoint doesn't skip section 0 (I-M1).
            done = checkpoint_limit(i + 1)
            self._checkpoint(run_id, pages_processed=done, last_processed_page=done,
                             counters=counters_before(done))

        if pending_principles:
            loaded: dict[int, int] = {}
            flush_failed: list[dict] = []
            stats["principles"] += self._flush_principle_batch(
                pending_principles, source, source_id, run_id, resume_from,
                failed=flush_failed, loaded=loaded,
            )
            for idx, count in loaded.items():
                produced.setdefault(idx, dict.fromkeys(RUN_COUNTER_KEYS, 0))["principles"] += count
            # BUG-54: a queued section whose extraction or load failed is a
            # failed section like any other — recorded, and the checkpoint
            # below stops before it
            for entry in flush_failed:
                entry["title"] = str(all_sections[entry["index"]].metadata.get("title", "") or "")
                produced.pop(entry["index"], None)
                failed.append(entry)
            pending_principles.clear()
            # every queued section is done now — an abort in the post-passes
            # resumes past them (but not past a failed section)
            done = checkpoint_limit(len(all_sections))
            self._checkpoint(run_id, pages_processed=done, last_processed_page=done,
                             counters=counters_before(done))
        return stats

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

    def _process_structured(self, section, source, source_id: int, stats: dict) -> bool:
        """The book path's structured loaders for PROGRAM_TEMPLATE / TABLE /
        EXERCISE_DESCRIPTION sections. Returns False to send the section down
        the prose path instead (a TABLE with no pre-parsed rows, I-M2)."""
        match section.content_type:
            case ContentType.PROGRAM_TEMPLATE:
                program = self._parse_program_template(section, source, source_id)
                # load_program returns None on validation skip or dedup —
                # count only real inserts (ING-M5)
                if self.structured_loader.load_program(program) is not None:
                    stats["programs"] += 1
                return True
            case ContentType.TABLE:
                # Tables are chunked as prose (REFAC-4). The classifier never
                # pre-parses rows, and nothing in the agent reads
                # percentage_schemes; JSON seed files still load structured
                # rows through StructuredLoader.load_json.
                return False
            case ContentType.EXERCISE_DESCRIPTION:
                exercise = self._parse_exercise(section, source_id)
                # _parse_exercise returns {} when no name was found, and
                # load_exercise returns None on failure — count only real
                # inserts (audit5-M1, cf. ING-M5)
                if exercise and self.structured_loader.load_exercise(exercise) is not None:
                    stats["exercises"] += 1
                return True
        return False

    def _quarantine_source(self, source_id: int) -> int | None:
        return run_quarantine_pass(source_id, self.settings)

    def _flush_principle_batch(self, pending: list[tuple[int, str]], source, source_id: int,
                               run_id: int, resume_from: int, failed: list[dict] | None = None,
                               loaded: dict[int, int] | None = None) -> int:
        """Extract the queued principle sections as one Message Batch and load
        them section by section (COST-1). Returns the number of principles.

        The section loop never checkpoints past the first queued section, so a
        failed batch (or an abort before the flush) leaves the checkpoint there
        and a resumed run re-queues them instead of skipping them; the rewind
        below is a belt-and-braces reset to that section.

        A single section whose extraction failed (a failed or missing window,
        an unparseable reply) or whose load failed is rolled back and skipped,
        and reported in `failed` as `{index, title: "", error}` (BUG-54) — the
        caller adds it to `stats["sections_failed"]`, so the checkpoint stops
        before it and the run is marked failed. `loaded` receives
        `{section index: principles loaded}` for the checkpoint's counters.
        """
        logger.info(f"Principle extraction: {len(pending)} section(s) queued for one batch")
        failures: dict[str, str] = {}
        try:
            extracted = self.principle_extractor.extract_batch(
                [(str(idx), text, source.title) for idx, text in pending], failures
            )
        except Exception:
            first = min((idx for idx, _ in pending), default=resume_from)
            self.structured_loader.update_run_progress(
                run_id, pages_processed=first, last_processed_page=first
            )
            logger.error(
                f"Principle batch failed — checkpoint rewound to section {first} "
                f"so a resumed run re-queues the {len(pending)} section(s)"
            )
            raise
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
            h = hashlib.sha256()
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(65536), b""):
                    h.update(chunk)
            return h.hexdigest()
        except OSError:
            return None

    _infer_chunk_type = staticmethod(infer_chunk_type)

    def _rollback_connections(self) -> None:
        """Roll back both loader connections after a section-level error."""
        self.sections.rollback()

    def _parse_program_template(self, section, source, source_id) -> dict:
        """Convert a detected program section into structured JSONB format via LLM.

        For sections exceeding CHUNK_SIZE, the first chunk is parsed normally for
        metadata + initial weeks; subsequent chunks are parsed with a continuation
        prompt that extracts only weeks after the last seen week_number.
        """
        model = getattr(self.settings, "template_model", "") or self.settings.llm_model
        parsed = parse_program_template_text(
            self.principle_extractor._get_client(), model, self.settings.llm_max_tokens,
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
        name = re.sub(r"^The\s+", "", section.metadata.get("title", ""), flags=re.IGNORECASE).strip()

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

        if not name or _is_chapter_heading_name(name):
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


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Ingest weightlifting programming source material")
    parser.add_argument("--source", required=True, help="Path to source file (PDF, JSON, HTML, EPUB, TXT)")
    parser.add_argument("--title", required=True, help="Document title")
    parser.add_argument("--author", default="Unknown", help="Author name")
    parser.add_argument("--type", default="book",
                        choices=["book", "article", "program", "structured", "website"],
                        help="Source document type")
    parser.add_argument("--vision", action="store_true",
                        help="Enable Claude vision API as OCR fallback for image-only PDFs")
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
    args = parser.parse_args()

    settings = Settings()
    settings.ensure_working_dirs()
    pipeline = IngestionPipeline(settings, use_vision=args.vision, max_pages=args.max_pages,
                                 contextualize=args.contextualize, context_model=args.context_model,
                                 batch=args.batch, classifier=args.classifier, ocr_cache=not args.no_ocr_cache,
                                 force_vision=args.force_vision, ocr_postcorrect=args.ocr_postcorrect,
                                 quarantine=not args.no_quarantine,
                                 principle_audit=not args.no_principle_audit,
                                 split_spreads=not args.no_split_spreads,
                                 blank_pages=args.blank_pages, flip_pages=args.flip_pages)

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
    if result.get("sections_failed"):
        raise SystemExit(1)        # the run is marked failed; re-run the same command to resume
