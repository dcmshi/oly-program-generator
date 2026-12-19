# tests/test_pipeline_ingest.py
"""
No-DB, no-key tests for IngestionPipeline.ingest() — the orchestration from
source upsert to completed run (test_pipeline.py covers the same path against
a live DB and is integration-only). The loaders, classifier and section
processor are mocks; the document is a real .txt / .json file.
"""

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from pipeline import IngestionPipeline, SourceDocument
from processors.chunker import SourceProfile
from processors.classifier import ClassifiedSection, ContentType


def _pipeline(sections, *, resumable=None, principle_audit=True, quarantine=True):
    p = object.__new__(IngestionPipeline)
    p.settings = SimpleNamespace(embedding_model="e", llm_model="m", template_model="", batch_size=50,
                                 validate_chunks=True)
    p.max_pages, p.batch, p.classifier_name, p.contextualize = 0, False, "heuristic", False
    p.principle_audit, p.quarantine = principle_audit, quarantine
    p.flip_pages = frozenset()
    p.use_vision, p.force_vision, p.split_spreads, p.ocr_postcorrect = False, False, True, False
    p.blank_pages = frozenset()
    p.structured_loader = MagicMock()
    p.structured_loader.run_counters.return_value = {}
    p.structured_loader.upsert_source.return_value = 810
    p.structured_loader.create_run.return_value = 77
    p._find_resumable_run = MagicMock(return_value=resumable)
    p.vector_loader = MagicMock()
    p.classifier = MagicMock()
    p.classifier.classify_sections.return_value = sections
    p.sections = MagicMock()

    def process(section, target, stats, **_kw):
        stats["chunks_loaded"] += 1
        if section.content_type is ContentType.MIXED:
            stats["principles"] += 2
        return stats
    p.sections.process.side_effect = process
    return p


def _sections(n, ctype=ContentType.PROSE):
    return [ClassifiedSection(content=f"Section {i} about deload weeks.", content_type=ctype,
                              metadata={"title": f"S{i}"}) for i in range(n)]


def _doc(tmp_path, text="Deloading practices in strength sports.", title="Deloading Practices in Strength and Physique Sports"):
    f = tmp_path / "paper.txt"
    f.write_text(text, encoding="utf-8")
    return SourceDocument(path=f, title=title, author="David Rogerson", doc_type="article")


def _pdf_doc(tmp_path):
    f = tmp_path / "scan.pdf"
    f.write_bytes(b"%PDF-1.4 fake")
    return SourceDocument(path=f, title="Scanned Book", author="Author", doc_type="book")


def _pdf_pipeline(pages, ocr_report=None):
    p = _pipeline([], principle_audit=False, quarantine=False)
    p.pdf_extractor = MagicMock()
    p.pdf_extractor.extract.return_value = pages
    p.pdf_extractor.last_ocr_report = ocr_report
    return p


def test_ingest_routes_every_section_and_completes_the_run(tmp_path):
    p = _pipeline(_sections(3) + _sections(1, ContentType.MIXED))
    with patch("principle_audit.run_audit_pass", return_value={"claims": 2}) as audit, \
         patch.object(p, "_quarantine_source", return_value=1) as quarantine:
        stats = p.ingest(_doc(tmp_path))
    assert stats["source_id"] == 810 and stats["chunks_loaded"] == 4 and stats["principles"] == 2
    # the mapped title got its profile even though the doc type is article
    target = p.sections.process.call_args.args[1]
    assert target.source_id == 810 and target.run_id == 77
    assert target.chunker.source_profile is SourceProfile.RESEARCH
    first = next(c for c in p.structured_loader.update_run_progress.call_args_list
                 if c.kwargs.get("last_processed_page") == 1)
    assert first.args == (77,) and first.kwargs["pages_processed"] == 1
    assert first.kwargs["counters"]["chunks_loaded"] == 1          # what section 0 produced (BUG-53)
    assert audit.call_args.args[0] == 810 and "Deloading practices" in audit.call_args.args[2]
    quarantine.assert_called_once_with(810)
    assert stats["principle_audit"] == {"claims": 2} and stats["chunks_quarantined_jev"] == 1
    p.structured_loader.complete_run.assert_called_once()
    config = p.structured_loader.create_run.call_args.kwargs["config_snapshot"]
    assert config["template_model"] == "m" and config["batch"] is False


def test_ingest_skips_the_post_passes_when_disabled_or_empty(tmp_path):
    p = _pipeline(_sections(2), principle_audit=False, quarantine=False)
    with patch("principle_audit.run_audit_pass") as audit, patch.object(p, "_quarantine_source") as q:
        p.ingest(_doc(tmp_path))
    audit.assert_not_called()
    q.assert_not_called()
    p = _pipeline([])                                              # nothing loaded, no principles
    with patch("principle_audit.run_audit_pass") as audit, patch.object(p, "_quarantine_source") as q:
        p.ingest(_doc(tmp_path))
    audit.assert_not_called()
    q.assert_not_called()


def test_ingest_resumes_a_failed_run_past_the_done_sections(tmp_path):
    p = _pipeline(_sections(5), resumable=(66, 3))
    with patch.object(p, "_quarantine_source", return_value=0):
        p.ingest(_doc(tmp_path))
    p.structured_loader.create_run.assert_not_called()
    p.structured_loader.update_run_status.assert_called_once_with(66, "started")
    processed = [c.args[0].content for c in p.sections.process.call_args_list]
    assert processed == ["Section 3 about deload weeks.", "Section 4 about deload weeks."]
    assert p.structured_loader.complete_run.call_args.args[0] == 66


def test_a_failing_section_is_rolled_back_and_the_run_continues(tmp_path):
    p = _pipeline(_sections(3))
    calls = {"n": 0}

    def flaky(section, target, stats, **_kw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("bad section")
        stats["chunks_loaded"] += 1
        return stats
    p.sections.process.side_effect = flaky
    with patch.object(p, "_rollback_connections") as rb, patch.object(p, "_quarantine_source", return_value=0):
        stats = p.ingest(_doc(tmp_path))
    rb.assert_called_once()
    assert stats["chunks_loaded"] == 2


def test_ingest_failure_marks_the_run_failed_and_reraises(tmp_path):
    p = _pipeline(_sections(1))
    p.classifier.classify_sections.side_effect = RuntimeError("classifier down")
    with pytest.raises(RuntimeError, match="classifier down"):
        p.ingest(_doc(tmp_path))
    run_id, kwargs = p.structured_loader.fail_run.call_args.args[0], p.structured_loader.fail_run.call_args.kwargs
    assert run_id == 77 and kwargs["error_message"] == "classifier down" and "Traceback" in kwargs["error_details"]["traceback"]
    p.structured_loader.complete_run.assert_not_called()


def test_unresolved_ocr_pages_fail_before_classification_and_keep_stats(tmp_path):
    report = {"pages": 10, "pages_suspect": 2, "pages_unresolved": [4, 9],
              "pages_refused": [4], "verdicts": {4: "disagree (0.10)", 9: "disagree (0.20)"}}
    p = _pdf_pipeline(["Recovered page text"], report)
    with pytest.raises(ValueError, match=r"2 page\(s\) unresolved: \[4, 9\]"):
        p.ingest(_pdf_doc(tmp_path))
    p.classifier.classify_sections.assert_not_called()
    p.structured_loader.complete_run.assert_not_called()
    kwargs = p.structured_loader.fail_run.call_args.kwargs
    assert kwargs["error_details"]["result"]["ocr_pages_unresolved"] == [4, 9]
    assert kwargs["error_details"]["result"]["ocr_pages_refused"] == [4]


def test_declared_blank_pages_are_recorded_and_do_not_fail_ingest(tmp_path):
    report = {"pages": 10, "pages_suspect": 2, "pages_unresolved": [], "pages_declared_blank": [3, 7],
              "pages_refused": [], "verdicts": {3: "disagree (1.00)", 7: "disagree (1.00)"}}
    p = _pdf_pipeline(["Recovered page text"], report)
    stats = p.ingest(_pdf_doc(tmp_path))
    assert stats["ocr_pages_declared_blank"] == [3, 7] and stats["ocr_pages_unresolved"] == []
    p.structured_loader.complete_run.assert_called_once()


def test_blank_pages_cli_type_parses_page_numbers():
    import argparse

    from pipeline import _page_list
    assert _page_list("15, 33,50,") == frozenset({15, 33, 50})
    assert _page_list("40,47-50,83") == frozenset({40, 47, 48, 49, 50, 83})     # --flip-pages ranges
    for bad in ("15,x", "0,3", "9-4", "0-3"):
        with pytest.raises(argparse.ArgumentTypeError):
            _page_list(bad)


def test_empty_pdf_extraction_fails_with_vision_hint(tmp_path):
    p = _pdf_pipeline(["", "  \n"])
    with pytest.raises(ValueError, match="No text extracted.*--vision"):
        p.ingest(_pdf_doc(tmp_path))
    p.classifier.classify_sections.assert_not_called()
    p.structured_loader.complete_run.assert_not_called()
    p.structured_loader.fail_run.assert_called_once()


def test_recovered_ocr_pages_do_not_fail_ingest(tmp_path):
    report = {"pages": 2, "pages_suspect": 1, "pages_unresolved": [],
              "pages_refused": [2], "verdicts": {2: "recovered (0.95)"}}
    p = _pdf_pipeline(["Recovered page text"], report)
    stats = p.ingest(_pdf_doc(tmp_path))
    assert stats["ocr_pages_refused"] == [2] and stats["ocr_pages_unresolved"] == []
    p.structured_loader.fail_run.assert_not_called()
    p.structured_loader.complete_run.assert_called_once()


def test_json_seed_files_go_straight_to_the_structured_loader(tmp_path):
    f = tmp_path / "seed.json"
    f.write_text('{"target_table": "exercises", "records": []}', encoding="utf-8")
    p = _pipeline([])
    p.structured_loader.load_json.return_value = 12
    stats = p.ingest(SourceDocument(path=f, title="Exercise Taxonomy", author="Manual", doc_type="structured"))
    assert stats["tables_parsed"] == 12
    p.classifier.classify_sections.assert_not_called()
    p.structured_loader.complete_run.assert_called_once()


def test_flex_abort_mid_section_marks_the_run_failed_and_stops(tmp_path):
    """FlexUnavailable (standard pricing not approved) is not swallowed by the
    per-section handler: the remaining sections are not processed, the run is
    marked failed (so the next run resumes from its checkpoint) and it re-raises."""
    from shared.llm import FlexUnavailable

    p = _pipeline(_sections(3))
    p.sections.process.side_effect = FlexUnavailable("flex down, standard not approved")
    with pytest.raises(FlexUnavailable):
        p.ingest(_doc(tmp_path))
    assert p.sections.process.call_count == 1
    p.structured_loader.fail_run.assert_called_once()
    p.structured_loader.complete_run.assert_not_called()


def test_every_section_is_checkpointed(tmp_path):
    """RESUME-1: a checkpoint after every section (every 10 re-paid up to 9
    sections' extraction / context / embedding on a resume)."""
    p = _pipeline(_sections(3))
    with patch("principle_audit.run_audit_pass", return_value={}), patch.object(p, "_quarantine_source"):
        p.ingest(_doc(tmp_path))
    done = [c.kwargs["last_processed_page"] for c in p.structured_loader.update_run_progress.call_args_list]
    assert done[-3:] == [1, 2, 3]


def test_batch_mode_never_checkpoints_past_a_queued_principle_section(tmp_path):
    """--batch queues principle sections for one flush after the loop; an abort
    before the flush must resume at the first queued section, not past it."""
    from shared.llm import FlexUnavailable

    p = _pipeline(_sections(4))
    p.batch = True

    def process(section, target, stats, queue_principles=None, **_kw):
        if section.metadata["title"] == "S1":
            queue_principles(section.content)
        if section.metadata["title"] == "S3":
            raise FlexUnavailable("standard not approved")
        return stats
    p.sections.process.side_effect = process
    with pytest.raises(FlexUnavailable):
        p.ingest(_doc(tmp_path))
    done = [c.kwargs["last_processed_page"] for c in p.structured_loader.update_run_progress.call_args_list]
    assert done[-2:] == [1, 1]          # S0 done → 1; S1 queued → stays at 1; S2 done → still 1 (S1 pending)
    p.structured_loader.fail_run.assert_called_once()


# ── BUG-3: dropped sections are counted and the run resumes at the first one ──

def test_a_failed_section_is_recorded_and_the_run_is_marked_failed_at_it(tmp_path):
    p = _pipeline(_sections(4))

    def flaky(section, target, stats, **_kw):
        if section.metadata["title"] == "S1":
            raise RuntimeError("principle call timed out")
        stats["chunks_loaded"] += 1
        return stats
    p.sections.process.side_effect = flaky
    with patch.object(p, "_rollback_connections"), patch.object(p, "_quarantine_source", return_value=0):
        stats = p.ingest(_doc(tmp_path))
    assert stats["chunks_loaded"] == 3                        # the later sections still ran
    assert stats["sections_failed"] == [{"index": 1, "title": "S1", "error": "RuntimeError: principle call timed out"}]
    # the checkpoint never passed the failed section: S0 → 1, then held at 1
    done = [c.kwargs["last_processed_page"] for c in p.structured_loader.update_run_progress.call_args_list]
    assert done[-3:] == [1, 1, 1]
    p.structured_loader.complete_run.assert_not_called()
    kwargs = p.structured_loader.fail_run.call_args.kwargs
    assert "resume at section 1" in kwargs["error_message"]
    assert kwargs["error_details"]["sections_failed"][0]["index"] == 1
    assert kwargs["error_details"]["result"]["chunks_loaded"] == 3


def test_a_clean_run_records_no_failed_sections(tmp_path):
    p = _pipeline(_sections(2))
    with patch.object(p, "_quarantine_source", return_value=0):
        stats = p.ingest(_doc(tmp_path))
    assert stats["sections_failed"] == []
    p.structured_loader.complete_run.assert_called_once()
    p.structured_loader.fail_run.assert_not_called()


def test_batch_flush_does_not_checkpoint_past_a_failed_section(tmp_path):
    p = _pipeline(_sections(4))
    p.batch = True
    p._flush_principle_batch = MagicMock(return_value=2)

    def process(section, target, stats, queue_principles=None, **_kw):
        if section.metadata["title"] == "S0":
            queue_principles(section.content)
        if section.metadata["title"] == "S2":
            raise RuntimeError("bad table")
        return stats
    p.sections.process.side_effect = process
    with patch.object(p, "_rollback_connections"), patch.object(p, "_quarantine_source", return_value=0):
        p.ingest(_doc(tmp_path))
    done = [c.kwargs["last_processed_page"] for c in p.structured_loader.update_run_progress.call_args_list]
    assert done[-1] == 2                                      # after the flush: held at the failed S2, not 4
    p.structured_loader.fail_run.assert_called_once()


# ── BUG-4: Ctrl-C is resumable; stale runs are taken over; config must match ──

def test_ctrl_c_marks_the_run_failed_and_reraises(tmp_path):
    p = _pipeline(_sections(3))
    p.sections.process.side_effect = KeyboardInterrupt
    with patch.object(p, "_rollback_connections") as rb, pytest.raises(KeyboardInterrupt):
        p.ingest(_doc(tmp_path))
    assert p.sections.process.call_count == 1
    rb.assert_called_once()                                   # a clean transaction before fail_run
    assert p.structured_loader.fail_run.call_args.kwargs["error_message"] == "KeyboardInterrupt"
    p.structured_loader.complete_run.assert_not_called()


def test_config_snapshot_records_what_changes_the_sections(tmp_path):
    p = _pipeline(_sections(1))
    p.max_pages = 5
    with patch.object(p, "_quarantine_source", return_value=0):
        p.ingest(_doc(tmp_path))
    config = p.structured_loader.create_run.call_args.kwargs["config_snapshot"]
    assert config["max_pages"] == 5 and config["classifier"] == "heuristic" and config["contextualize"] is False
    p._find_resumable_run.assert_called_once()
    assert p._find_resumable_run.call_args.args[1] is config


def _run(status="failed", stale=False, config=None, done=3):
    return {"id": 66, "status": status, "last_processed_page": done, "stale": stale,
            "config_snapshot": config if config is not None else {"embedding_model": "e", "max_pages": 0}}


def test_resume_decision():
    from pipeline import resume_decision

    current = {"embedding_model": "e", "max_pages": 0, "batch": True, "classifier": "heuristic"}
    assert resume_decision(None, current) == ("new", "")
    assert resume_decision(_run(), current)[0] == "resume"
    # a crashed run (no heartbeat for STALE_RUN_MINUTES) is resumed; a live one is left alone
    assert resume_decision(_run("processing", stale=True), current)[0] == "resume"
    assert resume_decision(_run("started", stale=True), current)[0] == "resume"
    action, reason = resume_decision(_run("processing", stale=False), current)
    assert action == "new" and "may still be running" in reason
    # a --max-pages test run never donates its checkpoint to a full run
    action, reason = resume_decision(_run(config={"embedding_model": "e", "max_pages": 5}), current)
    assert action == "abandon" and "max_pages: 5 → 0" in reason
    # an older snapshot without max_pages counts as a full run
    assert resume_decision(_run(config={"embedding_model": "e"}), current)[0] == "resume"
    assert resume_decision(_run(config={"embedding_model": "e"}), {**current, "max_pages": 5})[0] == "abandon"
    assert resume_decision(_run(config={"embedding_model": "other"}), current)[0] == "abandon"
    # batch / batch_size don't change what a section stores
    assert resume_decision(_run(config={"embedding_model": "e", "batch": False, "batch_size": 9}), current)[0] == "resume"


def test_find_resumable_run_takes_a_stale_processing_run(tmp_path):
    import pipeline as pipeline_module
    p = _pipeline([])
    del p._find_resumable_run                                  # the real method
    p.structured_loader.latest_unfinished_run.return_value = _run("processing", stale=True, done=4)
    assert p._find_resumable_run("abc", {"embedding_model": "e", "max_pages": 0}, source_id=810) == (66, 4)
    call = p.structured_loader.latest_unfinished_run.call_args
    assert call.args == ("abc", pipeline_module.STALE_RUN_MINUTES) and call.kwargs == {"source_id": 810}   # BUG-55
    p.structured_loader.fail_run.assert_not_called()


def test_find_resumable_run_abandons_a_stale_run_with_other_settings(tmp_path):
    p = _pipeline([])
    del p._find_resumable_run
    p.structured_loader.latest_unfinished_run.return_value = _run("processing", stale=True, config={"embedding_model": "e", "max_pages": 5})
    assert p._find_resumable_run("abc", {"embedding_model": "e", "max_pages": 0}) is None
    assert p.structured_loader.fail_run.call_args.args[0] == 66   # stops looking live
    # a failed run with other settings is just not resumed
    p.structured_loader.fail_run.reset_mock()
    p.structured_loader.latest_unfinished_run.return_value = {**_run("failed", config={"embedding_model": "e", "max_pages": 5}), "id": 67}
    assert p._find_resumable_run("abc", {"embedding_model": "e", "max_pages": 0}) is None
    p.structured_loader.fail_run.assert_not_called()
    p.structured_loader.latest_unfinished_run.return_value = None
    assert p._find_resumable_run(None, {}) is None


def test_checkpoints_go_through_the_loader():
    p = _pipeline([])
    p._checkpoint(77, pages_processed=2, last_processed_page=2)
    p.structured_loader.update_run_progress.assert_called_once_with(77, pages_processed=2, last_processed_page=2)


def test_a_resumed_run_keeps_its_checkpoint_until_it_passes_it(tmp_path):
    """The post-extraction progress write used to reset last_processed_page to 0,
    so a resumed run that crashed again restarted from section 0."""
    p = _pipeline(_sections(5), resumable=(66, 3))
    with patch.object(p, "_quarantine_source", return_value=0):
        p.ingest(_doc(tmp_path))
    done = [c.kwargs["last_processed_page"] for c in p.structured_loader.update_run_progress.call_args_list]
    assert done == [3, 4, 5]


def test_flip_pages_join_the_config_snapshot_only_when_used(tmp_path):
    """OCR-FLIP: --flip-pages changes the page text, so a run resumes only under
    the same list — but an unused flag leaves the snapshot as older runs wrote it."""
    p = _pipeline(_sections(1))
    with patch.object(p, "_quarantine_source", return_value=0), patch("principle_audit.run_audit_pass", return_value={}):
        p.ingest(_doc(tmp_path))
    assert "flip_pages" not in p.structured_loader.create_run.call_args.kwargs["config_snapshot"]
    p = _pipeline(_sections(1))
    p.flip_pages = frozenset({5, 3})
    with patch.object(p, "_quarantine_source", return_value=0), patch("principle_audit.run_audit_pass", return_value={}):
        p.ingest(_doc(tmp_path))
    assert p.structured_loader.create_run.call_args.kwargs["config_snapshot"]["flip_pages"] == [3, 5]


# ── BUG-53: a resumed run gets the post-passes and whole-file totals ──────────

def test_a_resumed_run_runs_both_post_passes_even_when_its_tail_produces_nothing(tmp_path):
    """The passes were gated on this run's counters, which start at 0 on a
    resume: 200 principles before the failure, none after it → no audit, no
    quarantine pass, run completed."""
    p = _pipeline(_sections(5), resumable=(66, 3))
    p.sections.process.side_effect = lambda section, target, stats, **_kw: stats      # the tail adds nothing
    with patch("principle_audit.run_audit_pass", return_value={"claims": 9}) as audit, \
         patch.object(p, "_quarantine_source", return_value=2) as quarantine:
        stats = p.ingest(_doc(tmp_path))
    audit.assert_called_once()
    quarantine.assert_called_once_with(810)
    assert stats["principle_audit"] == {"claims": 9} and stats["chunks_quarantined_jev"] == 2
    # … and a resume whose run died in the post-passes (every section already done)
    p = _pipeline(_sections(5), resumable=(66, 5))
    with patch("principle_audit.run_audit_pass", return_value={}) as audit, \
         patch.object(p, "_quarantine_source", return_value=0) as quarantine:
        p.ingest(_doc(tmp_path))
    p.sections.process.assert_not_called()
    audit.assert_called_once()
    quarantine.assert_called_once()
    # the flags still switch them off
    p = _pipeline(_sections(5), resumable=(66, 3), principle_audit=False, quarantine=False)
    with patch("principle_audit.run_audit_pass") as audit, patch.object(p, "_quarantine_source") as quarantine:
        p.ingest(_doc(tmp_path))
    audit.assert_not_called()
    quarantine.assert_not_called()


def test_a_resumed_run_completes_with_whole_file_totals(tmp_path):
    p = _pipeline(_sections(5), resumable=(66, 3))
    p.structured_loader.run_counters.return_value = {"chunks_loaded": 40, "principles": 200, "programs": 1,
                                                     "ocr_pages": 300, "principle_audit": {"claims": 1}}
    with patch("principle_audit.run_audit_pass", return_value={}), patch.object(p, "_quarantine_source", return_value=0):
        stats = p.ingest(_doc(tmp_path))
    p.structured_loader.run_counters.assert_called_once_with(66)
    assert stats["chunks_loaded"] == 42 and stats["principles"] == 200 and stats["programs"] == 1
    assert stats["resumed_from_section"] == 3 and stats.get("ocr_pages") is None    # only the counters carry over
    assert p.structured_loader.complete_run.call_args.args == (66, stats)
    # each checkpoint carries the earlier counts plus the sections before it
    carried = [c.kwargs["counters"]["chunks_loaded"]
               for c in p.structured_loader.update_run_progress.call_args_list if "counters" in c.kwargs]
    assert carried == [41, 42]


def test_checkpoint_counters_stop_at_a_held_checkpoint(tmp_path):
    """Sections past a failed one are repeated by the resume, so the counters
    stored with the held checkpoint leave them out — or they would count twice."""
    p = _pipeline(_sections(4))

    def flaky(section, target, stats, **_kw):
        if section.metadata["title"] == "S1":
            raise RuntimeError("timeout")
        stats["chunks_loaded"] += 1
        stats["principles"] += 3
        return stats
    p.sections.process.side_effect = flaky
    with patch.object(p, "_rollback_connections"), patch.object(p, "_quarantine_source", return_value=0), \
         patch("principle_audit.run_audit_pass", return_value={}):
        stats = p.ingest(_doc(tmp_path))
    assert stats["chunks_loaded"] == 3
    stored = [(c.kwargs["last_processed_page"], c.kwargs["counters"]["chunks_loaded"], c.kwargs["counters"]["principles"])
              for c in p.structured_loader.update_run_progress.call_args_list if "counters" in c.kwargs]
    assert stored == [(1, 1, 3), (1, 1, 3), (1, 1, 3)]


# ── BUG-54: a failed batch section holds the checkpoint and fails the run ─────

def test_batch_flush_failures_are_recorded_and_hold_the_checkpoint(tmp_path):
    p = _pipeline(_sections(4))
    p.batch = True

    def process(section, target, stats, queue_principles=None, **_kw):
        stats["chunks_loaded"] += 1
        if section.metadata["title"] in ("S1", "S2"):
            queue_principles(section.content)
        return stats
    p.sections.process.side_effect = process

    def flush(pending, source, source_id, run_id, resume_from, failed=None, loaded=None):
        assert [idx for idx, _ in pending] == [1, 2]
        loaded[1] = 4
        failed.append({"index": 2, "title": "", "error": "principle extraction failed (window 2-w0: errored)"})
        return 4
    p._flush_principle_batch = MagicMock(side_effect=flush)
    with patch.object(p, "_quarantine_source", return_value=0), patch("principle_audit.run_audit_pass", return_value={}):
        stats = p.ingest(_doc(tmp_path))
    assert stats["sections_failed"] == [
        {"index": 2, "title": "S2", "error": "principle extraction failed (window 2-w0: errored)"}]
    last = p.structured_loader.update_run_progress.call_args_list[-1].kwargs
    assert last["last_processed_page"] == 2                  # after the flush: held at S2, not 4
    assert last["counters"]["chunks_loaded"] == 2 and last["counters"]["principles"] == 4    # S0 + S1 only
    p.structured_loader.complete_run.assert_not_called()
    assert "resume at section 2" in p.structured_loader.fail_run.call_args.kwargs["error_message"]


def test_a_failed_template_or_principle_call_fails_its_section(tmp_path):
    """The whole chain: SectionProcessor → structured handler / extractor raise →
    the section lands in sections_failed and the checkpoint stops before it."""
    from pipeline import TemplateParseError
    from processors.section_processor import SectionProcessor

    sections = [*_sections(1), *_sections(1, ContentType.PROGRAM_TEMPLATE), *_sections(1, ContentType.PRINCIPLE)]
    p = _pipeline(sections, principle_audit=False, quarantine=False)
    p.principle_extractor = MagicMock()
    p.principle_extractor.extract.side_effect = TimeoutError("read timed out")
    p.sections = SectionProcessor(p.settings, p.vector_loader, p.structured_loader, p.principle_extractor)
    p.sections.process_prose = MagicMock()
    with patch.object(p, "_parse_program_template", side_effect=TemplateParseError("parsing failed")), \
         patch.object(p, "_rollback_connections"):
        stats = p.ingest(_doc(tmp_path))
    assert [(f["index"], f["error"].split(":")[0]) for f in stats["sections_failed"]] == [
        (1, "TemplateParseError"), (2, "TimeoutError")]
    p.structured_loader.load_program.assert_not_called()
    p.structured_loader.load_principles.assert_not_called()
    done = [c.kwargs["last_processed_page"] for c in p.structured_loader.update_run_progress.call_args_list]
    assert done[-1] == 1
    assert "resume at section 1" in p.structured_loader.fail_run.call_args.kwargs["error_message"]


# ── BUG-55: the flags that change the page text are part of the snapshot ──────

def test_ocr_flags_join_the_config_snapshot_and_missing_keys_mean_the_defaults(tmp_path):
    from pipeline import resume_decision

    p = _pipeline(_sections(1), principle_audit=False, quarantine=False)
    p.use_vision, p.split_spreads, p.blank_pages = True, False, frozenset({33, 15})
    p.ingest(_doc(tmp_path))
    config = p.structured_loader.create_run.call_args.kwargs["config_snapshot"]
    assert (config["use_vision"], config["force_vision"], config["split_spreads"], config["ocr_postcorrect"],
            config["blank_pages"]) == (True, False, False, False, [15, 33])
    assert p._find_resumable_run.call_args.kwargs == {"source_id": 810}

    defaults = {"embedding_model": "e", "max_pages": 0, "use_vision": False, "force_vision": False,
                "split_spreads": True, "ocr_postcorrect": False, "blank_pages": []}
    old = _run(config={"embedding_model": "e"})                 # a failed run from before the flags were recorded
    assert resume_decision(old, defaults)[0] == "resume"
    for key, value in (("use_vision", True), ("force_vision", True), ("split_spreads", False),
                       ("ocr_postcorrect", True), ("blank_pages", [15])):
        action, reason = resume_decision(old, {**defaults, key: value})
        assert action == "abandon" and key in reason, key
        assert resume_decision(_run(config={**defaults, key: value}), {**defaults, key: value})[0] == "resume"
        assert resume_decision(_run(config={**defaults, key: value}), defaults)[0] == "abandon"
