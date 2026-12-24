# tests/test_section_processor.py
"""
No-key unit tests for processors/section_processor.py — the per-section routing
shared by pipeline.py and ingest_web.py (I-L11).
"""

import sys
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).parent.parent))

from processors.chunker import SemanticChunker
from processors.classifier import ClassifiedSection, ContentType
from processors.section_processor import (
    SectionProcessor,
    SectionTarget,
    infer_chunk_type,
    new_section_stats,
)

_BODY = ("Accumulation weeks keep the snatch between 70 and 80 percent because the "
         "athlete is building work capacity before the intensification block. ") * 10


def _processor(**settings_kw):
    settings = MagicMock(validate_chunks=False)
    for k, v in settings_kw.items():
        setattr(settings, k, v)
    vl = MagicMock(last_skipped_count=0)
    vl.load_chunks.side_effect = lambda chunks, *a, **k: len(chunks)
    pe = MagicMock()
    pe.extract.return_value = ["p"]
    return SectionProcessor(settings, vl, MagicMock(), pe)


def _target():
    return SectionTarget(source_id=9, title="Book", author="A", chunker=SemanticChunker(), run_id=3)


def _section(ctype, content=_BODY):
    return ClassifiedSection(content=content, content_type=ctype, metadata={"chapter": "Ch 1", "title": ""})


def test_prose_is_chunked_and_loaded():
    proc, stats = _processor(), new_section_stats()
    proc.process(_section(ContentType.PROSE), _target(), stats)
    assert stats["chunks_loaded"] >= 1 and stats["principles"] == 0
    assert proc.vector_loader.load_chunks.call_args.kwargs["run_id"] == 3


def test_the_classifiers_heading_reaches_the_chunk_preamble_and_section():
    """BUG-16: the classifier moves the heading into metadata["title"], so the
    chunker's own split finds none — the chunk must still carry it."""
    proc = _processor()
    section = ClassifiedSection(content=_BODY, content_type=ContentType.PROSE,
                                metadata={"chapter": "Ch 1", "title": "Snatch Technique"})
    proc.process(section, _target(), new_section_stats())
    chunks = proc.vector_loader.load_chunks.call_args.args[0]
    assert chunks and all("[Chapter: Ch 1 | Section: Snatch Technique]" in c.content for c in chunks)
    assert all(c.metadata["section_title"] == "Snatch Technique" for c in chunks)
    assert all("Snatch Technique" not in c.raw_content for c in chunks)   # the dedup hash doesn't move


def test_a_heading_equal_to_the_chapter_is_not_repeated():
    chunks = SemanticChunker().chunk(_BODY, metadata={"chapter": "Pulls", "section_title": "pulls"})
    assert chunks and all("Section:" not in c.content and c.metadata["section_title"] == "" for c in chunks)


def test_mixed_goes_to_both_paths():
    proc, stats = _processor(), new_section_stats()
    proc.process(_section(ContentType.MIXED), _target(), stats)
    assert stats["chunks_loaded"] >= 1 and stats["principles"] == 1
    proc.structured_loader.load_principles.assert_called_once_with(["p"], 9)


def test_principle_is_extracted_not_embedded():
    proc, stats = _processor(), new_section_stats()
    proc.process(_section(ContentType.PRINCIPLE), _target(), stats)
    proc.vector_loader.load_chunks.assert_not_called()
    assert stats["principles"] == 1


def test_principles_are_queued_in_batch_mode():
    proc, stats, queued = _processor(), new_section_stats(), []
    proc.process(_section(ContentType.MIXED), _target(), stats, queue_principles=queued.append)
    assert queued == [_BODY]
    proc.principle_extractor.extract.assert_not_called()
    assert stats["principles"] == 0


def test_fraction_notation_is_rewritten_before_every_path():
    """DOG-2r: chunks and principles get `W kg (P%) × R reps × S sets`; the
    caller's section keeps its text."""
    text = _BODY + "\n\nFor Beginners:\n\n32.5 (55)\n——— 1\n4\n\n40 (65)\n——— 1\n4"
    section = _section(ContentType.MIXED, text)
    proc, stats, queued = _processor(), new_section_stats(), []
    proc.process(section, _target(), stats, queue_principles=queued.append)
    plain = "32.5 kg (55%) × 4 reps × 1 set; 40 kg (65%) × 4 reps × 1 set"
    assert plain in queued[0]
    chunks = proc.vector_loader.load_chunks.call_args.args[0]
    assert any(plain in c.raw_content for c in chunks) and not any("———" in c.raw_content for c in chunks)
    assert section.content == text


def test_structured_without_handler_falls_back_to_prose():
    """Web path: no structured loaders, so TABLE / PROGRAM / EXERCISE text is
    chunked rather than dropped (I-M2)."""
    for ctype in (ContentType.TABLE, ContentType.PROGRAM_TEMPLATE, ContentType.EXERCISE_DESCRIPTION):
        proc, stats = _processor(), new_section_stats()
        proc.process(_section(ctype), _target(), stats)
        assert stats["chunks_loaded"] >= 1, ctype


def test_structured_handler_decides_between_structured_and_prose():
    proc = _processor()
    handled = new_section_stats()
    proc.process(_section(ContentType.PROGRAM_TEMPLATE), _target(), handled, structured=lambda s, st: True)
    assert handled["chunks_loaded"] == 0

    declined = new_section_stats()        # e.g. a TABLE with no pre-parsed rows
    proc.process(_section(ContentType.TABLE), _target(), declined, structured=lambda s, st: False)
    assert declined["chunks_loaded"] >= 1


def test_validation_reports_issues_and_drops_nothing(caplog):
    """BUG-68: no check ever returned the "error" severity that dropped a chunk;
    validation warns and every chunk is loaded."""
    from unittest.mock import patch

    bad = MagicMock(is_valid=False, severity="warning", issues=["too short"], chunk_index=0)
    proc, stats = _processor(validate_chunks=True), new_section_stats()
    with patch("processors.section_processor.validate_chunk", return_value=bad), caplog.at_level("WARNING"):
        proc.process(_section(ContentType.PROSE), _target(), stats)
    assert stats["prose_chunks"] == stats["prose_chunks_valid"] == stats["chunks_loaded"] >= 1
    assert "too short" in caplog.text


def test_rollback_resets_both_connections():
    proc = _processor()
    proc.rollback()
    proc.vector_loader.conn.rollback.assert_called_once()
    proc.structured_loader.conn.rollback.assert_called_once()


def test_rollback_failure_is_logged_and_the_other_loader_still_rolls_back(caplog):
    """A dead vector connection used to skip the structured rollback and log at
    DEBUG; each loader is now rolled back on its own and a failure is a WARNING."""
    import logging

    proc = _processor()
    proc.vector_loader.conn.rollback.side_effect = RuntimeError("connection already closed")
    with caplog.at_level(logging.WARNING, logger="processors.section_processor"):
        proc.rollback()
    proc.structured_loader.conn.rollback.assert_called_once()
    assert "connection already closed" in caplog.text


def test_infer_chunk_type_probes_only_the_head_of_the_content():
    """Keywords past CHUNK_TYPE_PROBE_CHARS don't label the section."""
    from shared.constants import CHUNK_TYPE_PROBE_CHARS

    pad = "x " * CHUNK_TYPE_PROBE_CHARS
    assert infer_chunk_type(_section(ContentType.PROSE, "A deload week. " + pad)) == "periodization"
    assert infer_chunk_type(_section(ContentType.PROSE, pad + " A deload week.")) != "periodization"


def test_pipeline_keeps_its_chunk_type_alias():
    from pipeline import CHUNK_TYPE_KEYWORDS, IngestionPipeline
    from processors import section_processor

    assert CHUNK_TYPE_KEYWORDS is section_processor.CHUNK_TYPE_KEYWORDS
    s = _section(ContentType.PROSE, "A deload week every fourth week.")
    assert IngestionPipeline._infer_chunk_type(s) == infer_chunk_type(s) == "periodization"


def test_contextualize_skips_chunks_the_hash_dedup_will_skip():
    """BUG-21: re-ingesting a stored source paid one context call per chunk and
    changed nothing. Only chunks whose raw_content hash is not stored (and not
    repeated within the section) reach the contextualizer; every chunk still
    goes to load_chunks, which records provenance for the stored ones."""
    import hashlib
    from unittest.mock import patch

    from processors.chunker import Chunk

    def chunk(text):
        return Chunk(content=f"[Book | A]\n{text}", raw_content=text, metadata={}, token_count=5)

    stored, new, repeat = chunk("already in the corpus"), chunk("brand new passage"), chunk("brand new passage")
    proc = _processor()
    proc.contextualize, proc.context_model = True, "light"
    cur = proc.vector_loader.conn.cursor.return_value
    cur.fetchall.return_value = [(hashlib.sha256(b"already in the corpus").hexdigest(),)]
    target = _target()
    target.chunker = MagicMock()
    target.chunker.chunk.return_value = [stored, new, repeat]
    with patch("processors.contextualizer.contextualize") as ctx:
        proc.process(_section(ContentType.PROSE), target, new_section_stats())
    assert ctx.call_args.args[0] == [new]
    assert proc.vector_loader.load_chunks.call_args.args[0] == [stored, new, repeat]
    # nothing new: no call at all
    cur.fetchall.return_value = [(hashlib.sha256(t.encode()).hexdigest(),)
                                 for t in ("already in the corpus", "brand new passage")]
    with patch("processors.contextualizer.contextualize") as ctx:
        proc.process(_section(ContentType.PROSE), target, new_section_stats())
    ctx.assert_not_called()
