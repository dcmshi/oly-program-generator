# tests/test_section_loop.py
"""
No-key tests for the ingest's section loop (pipeline._SectionLoop): chunks
buffered across sections (PERF-19), principles extracted several at a time
(PERF-18), and the checkpoint that must stay before whatever is not stored yet.
The real SectionProcessor runs over fake loaders and a fake extractor.
"""

import random
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import pipeline as pipeline_module
from processors.classifier import ClassifiedSection, ContentType
from processors.ingest_stats import RUN_COUNTER_KEYS, IngestStats, new_section_stats
from processors.section_processor import SectionProcessor

from shared.constants import EMBED_BATCH_SIZE, PRINCIPLE_CONCURRENCY
from shared.llm import FlexUnavailable
from tests.test_pipeline_ingest import _doc, _pipeline

PROSE, MIXED, PRINCIPLE, PROGRAM = (
    ContentType.PROSE, ContentType.MIXED, ContentType.PRINCIPLE, ContentType.PROGRAM_TEMPLATE)


class _Loader:
    """Stands in for VectorLoader: a chunk is a (section index, n) tuple."""

    def __init__(self, fail_store=(), fail_embed=False):
        self.conn, self.last_skipped_count = MagicMock(), 0
        self.embedded, self.stored, self.vectors = [], [], []
        self.fail_store, self.fail_embed = set(fail_store), fail_embed

    def embed_new_chunks(self, chunks):
        if self.fail_embed:
            raise TimeoutError("embedding API down")
        self.embedded.append(len(chunks))
        return {str(c): [0.0] for c in chunks}

    def load_chunks(self, chunks, source_id, run_id=None, structured_loader=None, vectors=None):
        index = chunks[0][0]
        if index in self.fail_store:
            raise RuntimeError("insert failed")
        self.stored.append(index)
        self.vectors.append(vectors)
        return len(chunks)


def _ingest(tmp_path, types, *, chunks_per_section=2, loader=None, extract=None, **options):
    """Run one ingest over sections of the given types. Returns (pipeline,
    loader, stats or the exception, [checkpointed section counts])."""
    sections = [ClassifiedSection(content=f"section {i}", content_type=t, metadata={"title": f"S{i}"})
                for i, t in enumerate(types)]
    p = _pipeline(sections, **{"principle_audit": False, "quarantine": False, **options})
    p.vector_loader = loader = loader or _Loader()
    p.principle_extractor = MagicMock()
    p.principle_extractor.extract.side_effect = extract or (lambda text, **_kw: [f"rule of {text}"])
    p.sections = SectionProcessor(SimpleNamespace(validate_chunks=False), loader, p.structured_loader,
                                  p.principle_extractor)
    chunker = MagicMock(source_profile=None, chunk_size=1, chunk_overlap=0)
    chunker.source_profile = SimpleNamespace(value="test")
    chunker.chunk.side_effect = lambda text, **_kw: [(int(text.split()[-1]), n) for n in range(chunks_per_section)]
    needs_chunks = {i for i, t in enumerate(types) if t in (PROSE, MIXED)}
    needs_rules = {i for i, t in enumerate(types) if t in (MIXED, PRINCIPLE)}
    done: list[int] = []

    def checkpoint(run_id, *, pages_processed, last_processed_page, counters=None):
        before = set(range(last_processed_page))
        assert needs_chunks & before <= set(loader.stored), "checkpoint passed a section whose chunks aren't stored"
        assert needs_rules & before <= _loaded(p), "checkpoint passed a section whose principles aren't loaded"
        if counters is not None:
            assert counters["chunks_loaded"] == chunks_per_section * len(needs_chunks & before)
            assert counters["principles"] == len(needs_rules & before)
        done.append(last_processed_page)
    p.structured_loader.update_run_progress.side_effect = checkpoint

    with patch.object(p, "_select_chunker", return_value=chunker), \
         patch.object(p, "_parse_program_template", return_value={}):
        try:
            result = p.ingest(_doc(tmp_path))
        except BaseException as e:      # noqa: BLE001 — an LLMRunStop is a BaseException
            result = e
    if isinstance(result, AssertionError):
        raise result
    return p, loader, result, done


def _loaded(p) -> set[int]:
    return {int(rule.split()[-1]) for c in p.structured_loader.load_principles.call_args_list for rule in c.args[0]}


# ── PERF-19: one embedding call for many small sections ──────────────────────

def test_small_sections_share_one_embedding_call_and_are_stored_one_by_one(tmp_path):
    p, loader, stats, done = _ingest(tmp_path, [PROSE] * 5)
    assert loader.embedded == [10] and loader.stored == [0, 1, 2, 3, 4]
    assert all(v for v in loader.vectors)                       # stored with the vectors made ahead
    assert stats["chunks_loaded"] == stats["prose_chunks"] == 10 and stats["sections_failed"] == []
    assert done[-1] == 5 and set(done[:-1]) == {0}              # held at the first buffered section until the flush


def test_the_buffer_is_flushed_before_it_outgrows_one_call(tmp_path):
    per_section = EMBED_BATCH_SIZE // 2 - 10
    _p, loader, _stats, done = _ingest(tmp_path, [PROSE] * 5, chunks_per_section=per_section)
    assert loader.embedded == [2 * per_section, 2 * per_section, per_section]
    assert 2 in done and done[-1] == 5                          # the checkpoint moved with the first flush
    _p, loader, _stats, _done = _ingest(tmp_path, [PROSE] * 2, chunks_per_section=EMBED_BATCH_SIZE + 5)
    assert loader.embedded == [EMBED_BATCH_SIZE + 5] * 2        # one section over the limit doesn't wait


def test_a_section_that_cannot_be_stored_fails_alone_and_pays_for_no_principles(tmp_path):
    p, loader, stats, done = _ingest(tmp_path, [PROSE, MIXED, PROSE, MIXED], loader=_Loader(fail_store=[1]))
    assert loader.stored == [0, 2, 3] and _loaded(p) == {3}
    assert stats["sections_failed"] == [{"index": 1, "title": "S1", "error": "RuntimeError: insert failed"}]
    assert done[-1] == 1                                        # the resume starts at the failed section
    p.structured_loader.fail_run.assert_called_once()


def test_a_failed_shared_call_falls_back_to_one_call_per_section(tmp_path):
    _p, loader, stats, done = _ingest(tmp_path, [PROSE] * 3, loader=_Loader(fail_embed=True))
    assert loader.stored == [0, 1, 2] and loader.vectors == [{}, {}, {}]
    loader.conn.rollback.assert_called_once()
    assert stats["sections_failed"] == [] and done[-1] == 3


def test_contextualized_chunks_are_stored_at_once(tmp_path):
    """Each carries a prefix that was paid for; a crash must not lose it."""
    _p, loader, _stats, done = _ingest(tmp_path, [PROSE] * 3, contextualize=True)
    assert loader.embedded == [] and loader.stored == [0, 1, 2]
    assert done[-3:] == [1, 2, 3]


def test_a_template_section_clears_what_waits_so_the_checkpoint_passes_it(tmp_path):
    _p, loader, stats, done = _ingest(tmp_path, [PROSE, PRINCIPLE, PROGRAM, PROSE])
    assert loader.embedded == [2, 2]
    assert done[:3] == [0, 0, 0] and 3 in done and done[-1] == 4
    assert stats["programs"] == 1


# ── PERF-18: principles without Message Batches ──────────────────────────────

def test_principles_are_extracted_concurrently_and_loaded_in_order(tmp_path):
    meet = threading.Barrier(2, timeout=10)                     # two calls must be in flight together

    def extract(text, **_kw):
        meet.wait()
        return [f"rule of {text}"]
    assert PRINCIPLE_CONCURRENCY >= 2
    p, _loader, stats, done = _ingest(tmp_path, [PRINCIPLE] * 4, extract=extract)
    assert [c.args[0] for c in p.structured_loader.load_principles.call_args_list] == [
        [f"rule of section {i}"] for i in range(4)]
    assert stats["principles"] == 4 and done[-1] == 4


def test_queued_sections_are_extracted_every_flush_size(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline_module, "PRINCIPLE_FLUSH_SECTIONS", 2)
    _p, _loader, _stats, done = _ingest(tmp_path, [PRINCIPLE] * 5)
    assert done[:2] == [0, 0] and 2 in done and 4 in done and done[-1] == 5


def test_a_failed_extraction_is_a_failed_section_and_the_others_are_kept(tmp_path):
    def extract(text, **_kw):
        if text == "section 1":
            raise TimeoutError("read timed out")
        return [f"rule of {text}"]
    p, _loader, stats, done = _ingest(tmp_path, [PRINCIPLE] * 4, extract=extract)
    assert _loaded(p) == {0, 2, 3}
    assert stats["sections_failed"] == [{"index": 1, "title": "S1", "error": "TimeoutError: read timed out"}]
    assert done[-1] == 1


def test_a_run_stop_in_a_worker_ends_the_run_and_keeps_what_came_before_it(tmp_path):
    """LLMRunStop is a BaseException: it must reach the caller, not be filed as a
    failed section, and no further call may start."""
    called = []

    def extract(text, **_kw):
        called.append(text)
        if text == "section 2":
            raise FlexUnavailable("standard not approved")
        return [f"rule of {text}"]
    p, _loader, error, done = _ingest(tmp_path, [PRINCIPLE] * 20, extract=extract)
    assert isinstance(error, FlexUnavailable)
    assert _loaded(p) == {0, 1} and done[-1] == 2               # resumes at the section that was stopped
    assert len(called) < 20
    p.structured_loader.complete_run.assert_not_called()
    details = p.structured_loader.fail_run.call_args.kwargs["error_details"]
    assert details["result"]["sections_failed"] == [] and details["result"]["principles"] == 2


def test_a_failed_message_batch_leaves_the_checkpoint_before_an_earlier_failed_section(tmp_path):
    """The rewind went to the first queued section, which moved the checkpoint
    past a section that had failed before it."""
    p = _pipeline([ClassifiedSection(content=f"section {i}", content_type=PRINCIPLE, metadata={"title": f"S{i}"})
                   for i in range(4)], batch=True, principle_audit=False, quarantine=False)
    p.principle_extractor = MagicMock()
    p.principle_extractor.extract_batch.side_effect = TimeoutError("batch never ended")

    def process(section, target, stats, queue_principles=None, **_kw):
        if section.metadata["title"] == "S1":
            raise RuntimeError("bad section")
        if section.metadata["title"] == "S2":
            queue_principles(section.content)
        return stats
    p.sections.process.side_effect = process
    with pytest.raises(TimeoutError):
        p.ingest(_doc(tmp_path))
    done = [c.kwargs["last_processed_page"] for c in p.structured_loader.update_run_progress.call_args_list]
    assert done[-1] == 1
    p.structured_loader.load_principles.assert_not_called()


def test_the_checkpoint_never_passes_unstored_work_whatever_the_mix(tmp_path, monkeypatch):
    """`_ingest` checks the invariant (and the carried counters) at every checkpoint."""
    monkeypatch.setattr(pipeline_module, "PRINCIPLE_FLUSH_SECTIONS", 3)
    rng = random.Random(7)
    for _ in range(40):
        types = [rng.choice([PROSE, MIXED, PRINCIPLE, PROGRAM]) for _ in range(rng.randint(1, 12))]
        bad = {i for i in range(len(types)) if rng.random() < 0.1}

        def extract(text, bad=bad, **_kw):
            if int(text.split()[-1]) in bad:
                raise RuntimeError("no reply")
            return [f"rule of {text}"]
        _p, _loader, stats, done = _ingest(tmp_path, types, chunks_per_section=rng.choice([1, 30, 70]),
                                           loader=_Loader(fail_store=bad), extract=extract)
        failed = [f["index"] for f in stats["sections_failed"]]
        assert failed == sorted(i for i in bad if types[i] is not PROGRAM), types
        assert done == sorted(done) and done[-1] == min([len(types), *failed]), types


# ── REFAC-10: IngestStats ────────────────────────────────────────────────────

def test_ingest_stats_store_the_same_keys_as_before():
    stats = IngestStats(9)
    assert list(stats.to_json()) == ["source_id", *RUN_COUNTER_KEYS, "sections_failed"]
    assert stats.get("ocr_pages") is None and "principle_audit" not in stats
    stats.record_ocr({"pages": 3, "pages_suspect": 1, "pages_unresolved": [], "verdicts": {2: "ok"}})
    stats.principle_audit = None                                # the pass ran and failed: stored as null
    stats["spend"] = {"usd": 0.1}
    stored = stats.to_json()
    assert stored["ocr_pages"] == 3 and stored["ocr_pages_refused"] == [] and stored["principle_audit"] is None
    assert "ocr_pages_declared_blank" not in stored and "resumed_from_section" not in stored
    stats["principles"] += 2
    assert stats.principles == 2
    for misuse in (lambda: stats["principle"], lambda: stats.__setitem__("principle", 1), lambda: stats["to_json"]):
        with pytest.raises(KeyError):
            misuse()
    assert set(new_section_stats()) < set(RUN_COUNTER_KEYS)
