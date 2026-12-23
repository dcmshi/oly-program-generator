# processors/section_processor.py
"""
Per-section routing shared by both ingestion entry points (I-L11).

`pipeline.py` (books, papers, PDFs/EPUBs) and `ingest_web.py` (Catalyst,
Charniga, curated URL lists) used to carry their own copies of the loop body
that turns one classified section into chunks and principles. The copies
drifted: the web path never ran `validate_chunk` (which is how I-H1 went
unnoticed) and never got the end-of-ingest Jev quarantine pass. Both now go
through `SectionProcessor`:

    PROSE                         → chunk → validate → (contextualize) → embed
    MIXED                         → prose path + principle extraction
    PRINCIPLE                     → principle extraction
    PROGRAM_TEMPLATE / TABLE /
    EXERCISE_DESCRIPTION          → the caller's `structured` handler; when there
                                    is none (web) or it returns False (a TABLE
                                    with no parsed rows) → prose path, so the
                                    text is never dropped (I-M2)

Every path gets the section text with Roman's fraction notation rewritten as
`W kg (P%) × R reps × S sets` (`processors.rep_notation`, DOG-2r), so chunks,
principles and template parses all read the plain form.

Error policy stays with the caller: `process` raises, the caller logs, calls
`rollback()` and moves on to the next section.
"""

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, TypeVar

from processors.chunker import Chunk, SemanticChunker, validate_chunk
from processors.classifier import ClassifiedSection, ContentType
from processors.ingest_stats import IngestStats, new_section_stats  # noqa: F401 — new_section_stats re-exported
from processors.progress import Stage
from processors.quarantine import quarantine_source
from processors.rep_notation import normalize_fraction_notation
from shared.constants import CHUNK_TYPE_PROBE_CHARS
from shared.hashing import content_hash
from shared.llm import light_model_for

logger = logging.getLogger(__name__)

CHUNK_TYPE_KEYWORDS: dict[str, list[str]] = {
    "fault_correction": [
        "fault", "faults", "error", "errors", "correction", "corrections",
        "miss", "misses", "missed", "missing", "common mistake", "common mistakes",
    ],
    "biomechanics": [
        "biomechanics", "biomechanical", "anatomy", "physiology", "mechanics",
        "receiving position", "bar path", "muscle activation",
    ],
    "competition_strategy": [
        # Require specific competition-context phrases — "competition" alone appears
        # in almost every weightlifting chapter ("the competition lifts")
        "competition preparation", "competition day", "competition strategy",
        "meet preparation", "attempt selection", "opener", "openers", "warm-up room",
    ],
    "nutrition_bodyweight": [
        "nutrition", "weight class", "body weight", "bodyweight", "diet", "making weight",
        "hydration", "caloric",
    ],
    # Periodisation vocabulary is tested BEFORE recovery_adaptation: with the
    # old order 77 of 97 chunks mentioning "accumulation" and all 32 mentioning
    # "deload" were labelled recovery_adaptation because "adaptation"/"recovery"
    # appears in the same passages (RAG-H2).
    "periodization": [
        "periodization", "periodisation", "program design", "mesocycle", "macrocycle",
        "microcycle", "annual plan", "training block", "training cycle",
        "accumulation", "intensification", "realization", "realisation",
        "deload", "taper", "tapering", "peaking", "preparatory period", "competitive period",
    ],
    "recovery_adaptation": [
        "recovery", "adaptation", "sleep", "rest period", "restoration",
        "overtraining", "supercompensation",
    ],
    "programming_rationale": [
        "rationale", "reasoning", "because", "in order to",
    ],
}

# Word-boundary matchers built once from CHUNK_TYPE_KEYWORDS: substring tests
# fired `miss` on "permission"/"mission" and `error` on "terror" (RAG-H2).
_CHUNK_TYPE_MATCHERS: list[tuple[str, re.Pattern]] = [
    (chunk_type, re.compile(r"\b(?:" + "|".join(re.escape(k) for k in kws) + r")\b", re.IGNORECASE))
    for chunk_type, kws in CHUNK_TYPE_KEYWORDS.items()
]

STRUCTURED_TYPES = frozenset({
    ContentType.PROGRAM_TEMPLATE, ContentType.TABLE, ContentType.EXERCISE_DESCRIPTION,
})


def infer_chunk_type(section) -> str:
    """Map classifier ContentType + section title/content to a chunk_type enum value.

    Scans the section title AND the first CHUNK_TYPE_PROBE_CHARS chars of content with
    word-boundary matchers; first match in CHUNK_TYPE_KEYWORDS order wins.
    (`title or content` used to skip the body whenever a title existed —
    after RAG-H1 almost every section has one — and substring tests fired
    on "permission"/"terror"; RAG-H2.) The label is a soft retrieval
    preference, not a filter, so a wrong guess costs rank, not recall.
    """
    title = section.metadata.get("title") or ""
    probe = f"{title}\n{section.content[:CHUNK_TYPE_PROBE_CHARS]}"

    for chunk_type, matcher in _CHUNK_TYPE_MATCHERS:
        if matcher.search(probe):
            return chunk_type

    # ContentType.MIXED means it has both prose and rules — label accordingly
    if section.content_type.value == "mixed":
        return "programming_rationale"

    return "concept"


# A section's counters are added to either: the web path's plain dict
# (`new_section_stats`) or the book path's IngestStats.
Stats = dict | IngestStats
S = TypeVar("S", dict, IngestStats)


@dataclass
class SectionTarget:
    """Where one source's sections go: its row, byline, chunker and run."""
    source_id: int
    title: str
    author: str
    chunker: SemanticChunker
    run_id: int | None = None


# (section, stats) -> True when the section was stored as structured data;
# False sends it down the prose path instead.
StructuredHandler = Callable[[ClassifiedSection, Any], bool]


class SectionProcessor:
    def __init__(self, settings, vector_loader, structured_loader, principle_extractor,
                 *, contextualize: bool = False, context_model: str | None = None):
        self.settings = settings
        self.vector_loader = vector_loader
        self.structured_loader = structured_loader
        self.principle_extractor = principle_extractor
        # RAG-M3: LLM-written retrieval context per chunk (opt-in)
        self.contextualize = contextualize
        self.context_model = context_model

    def process(self, section: ClassifiedSection, target: SectionTarget, stats: S, *,
                structured: StructuredHandler | None = None,
                queue_principles: Callable[[str], None] | None = None,
                queue_chunks: Callable[[list[Chunk]], None] | None = None) -> S:
        """Route one classified section. `queue_principles`, when given, receives
        the section text instead of extracting it here (COST-1, PERF-18);
        `queue_chunks` receives the finished chunks instead of embedding and
        storing them here (PERF-19) — the caller passes them to `store_chunks`
        and must not checkpoint past the section before that."""
        normalized = normalize_fraction_notation(section.content)
        if normalized != section.content:
            section = replace(section, content=normalized)      # a copy: the caller's section is untouched
        ctype = section.content_type

        if ctype in STRUCTURED_TYPES:
            if structured is not None and structured(section, stats):
                return stats
            self.process_prose(section, target, stats, queue_chunks)
            return stats

        if ctype in (ContentType.PROSE, ContentType.MIXED):
            self.process_prose(section, target, stats, queue_chunks)

        if ctype in (ContentType.PRINCIPLE, ContentType.MIXED):
            if queue_principles is not None:
                queue_principles(section.content)
            else:
                stats["principles"] += self.extract_principles(section.content, target)
        return stats

    def process_prose(self, section: ClassifiedSection, target: SectionTarget, stats: Stats,
                      queue_chunks: Callable[[list[Chunk]], None] | None = None) -> None:
        """Chunk prose content, validate, tag, and store it (or hand the chunks
        to `queue_chunks`)."""
        chunks = target.chunker.chunk(
            text=section.content,
            metadata={
                "chapter": section.metadata.get("chapter", ""),
                # the heading the classifier split on — the chunk's preamble and
                # `section` column (BUG-16)
                "section_title": str(section.metadata.get("title", "") or "").strip(),
                "chunk_type": infer_chunk_type(section),
            },
            source_title=target.title,
            author=target.author,
        )

        if self.contextualize and chunks:
            # Only chunks the hash dedup will store: re-ingesting a stored source
            # paid one context call per chunk and changed nothing, since
            # load_chunks then skips them (BUG-21). The hash is of raw_content,
            # which the context prefix never touches.
            fresh = self.unstored_chunks(chunks)
            if fresh:
                from processors.contextualizer import contextualize
                contextualize(
                    fresh, section.content, target.title,
                    self.principle_extractor.client, light_model_for(self.settings, self.context_model),
                )                                   # mutates the fresh chunks in place
            if len(fresh) < len(chunks):
                logger.info(f"  Contextualize: {len(chunks) - len(fresh)} chunk(s) already stored — no context call")

        # Validation only reports: no check is grounds for dropping a chunk (BUG-68;
        # non-content is found by the Jev quarantine pass after the ingest).
        if self.settings.validate_chunks:
            for chunk in chunks:
                result = validate_chunk(chunk)
                if not result.is_valid:
                    logger.warning(
                        f"Chunk validation issues (index={result.chunk_index}): "
                        f"{'; '.join(result.issues)}"
                    )

        if queue_chunks is not None and chunks:
            queue_chunks(chunks)
        else:
            self.store_chunks(chunks, target, stats)

    def store_chunks(self, chunks: list[Chunk], target: SectionTarget, stats: Stats,
                     vectors: dict[str, list[float]] | None = None) -> None:
        """Embed and store one section's chunks and count them. `vectors` are
        embeddings already made by `embed_ahead`."""
        loaded = self.vector_loader.load_chunks(
            chunks, target.source_id,
            run_id=target.run_id,
            structured_loader=self.structured_loader,
            vectors=vectors,
        )
        stats["prose_chunks"] += len(chunks)
        stats["prose_chunks_valid"] += len(chunks)
        stats["chunks_loaded"] += loaded
        stats["chunks_skipped_dedup"] += self.vector_loader.last_skipped_count

    def embed_ahead(self, chunks: list[Chunk]) -> dict[str, list[float]]:
        """Embed the chunks of several sections together: {content_hash: vector}
        for `store_chunks`. A failure returns {} — each section then embeds its
        own chunks, so only a section that can't be embedded fails."""
        try:
            return self.vector_loader.embed_new_chunks(chunks)
        except Exception as e:
            logger.warning(f"Embedding {len(chunks)} buffered chunk(s) together failed ({type(e).__name__}: {e}) — "
                           "embedding them section by section")
            rollback_loaders(self.vector_loader)
            return {}

    def unstored_chunks(self, chunks: list) -> list:
        """The chunks `load_chunks` would insert: content hash (SHA-256 of
        `raw_content`, the loader's dedup key) not yet in `knowledge_chunks`
        and not repeated earlier in this list."""
        hashes = [content_hash(c.raw_content) for c in chunks]
        cur = self.vector_loader.conn.cursor()
        try:
            cur.execute("SELECT content_hash FROM knowledge_chunks WHERE content_hash = ANY(%s)", (hashes,))
            seen = {row[0] for row in cur.fetchall()}
        finally:
            cur.close()
        fresh = []
        for chunk, h in zip(chunks, hashes, strict=True):
            if h not in seen:
                seen.add(h)
                fresh.append(chunk)
        return fresh

    def extract_principles(self, text: str, target: SectionTarget) -> int:
        """Synchronous principle extraction + load for one section; returns the count."""
        principles = self.principle_extractor.extract(
            text=text, source_title=target.title, source_id=target.source_id,
        )
        self.structured_loader.load_principles(principles, target.source_id)
        return len(principles)

    def rollback(self) -> None:
        """Roll back both loader connections after a section-level error, so the
        next section starts on a clean transaction ("transaction is aborted"
        otherwise). See `rollback_loaders`."""
        rollback_loaders(self.vector_loader, self.structured_loader)


def rollback_loaders(*loaders) -> None:
    """Roll back each loader's connection independently after an error, so the
    next unit of work starts on a clean transaction. A rollback that itself
    fails (connection already gone) is logged at WARNING and the remaining
    loaders are still rolled back — never raises. Shared by
    `SectionProcessor.rollback` and `ingest_web.main`'s unhandled-error path."""
    for loader in loaders:
        try:
            loader.conn.rollback()
        except Exception as rb_err:                  # noqa: BLE001 — best effort, logged
            logger.warning(f"Rollback of {type(loader).__name__} connection failed (non-fatal): {rb_err}")


def mark_run_failed(structured_loader, run_id: int, error: BaseException, error_details: dict) -> None:
    """Mark an `ingestion_runs` row failed after `error`, for both entry points'
    run-level handlers (REFAC-7). The caller rolls the loaders back first —
    after a SQL error `fail_run` raises on the aborted transaction. A `fail_run` that fails
    anyway (the connection is gone) is logged, never raised: the caller is
    about to re-raise or report `error`, and a run stop (`LLMRunStop`, Ctrl-C)
    replaced by a plain Exception here would be swallowed by a per-article
    `except Exception` and the loop would carry on."""
    try:
        structured_loader.fail_run(run_id, error_message=str(error) or type(error).__name__,
                                   error_details=error_details)
    except Exception as e:                       # noqa: BLE001 — the original error matters more
        logger.error(f"Could not mark ingestion run #{run_id} failed: {e}")


def run_quarantine_pass(source_id: int, settings) -> int | None:
    """Run the Jev junk pass over one source (JEV-1a) at the end of an ingest
    so indexes / TOCs / reference lists never wait for a manual pass. Needs
    TYPESAFE_API_KEY; without it the step is skipped with a warning. Never
    raises — the ingest is already committed."""
    import os
    if not os.environ.get("TYPESAFE_API_KEY"):
        logger.warning("Quarantine pass skipped — TYPESAFE_API_KEY not set")
        return None
    try:
        with Stage("Quarantine pass", logger, f"source {source_id}, Jev junk detector"):
            return quarantine_source(source_id, settings)
    except Exception as e:                       # noqa: BLE001
        logger.error(f"Quarantine pass failed for source {source_id}: {e}")
        return None
