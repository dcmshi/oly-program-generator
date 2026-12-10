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
    p.structured_loader = MagicMock()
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
    p.structured_loader.update_run_progress.assert_any_call(77, pages_processed=1, last_processed_page=1)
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
    assert p._find_resumable_run("abc", {"embedding_model": "e", "max_pages": 0}) == (66, 4)
    assert p.structured_loader.latest_unfinished_run.call_args.args == ("abc", pipeline_module.STALE_RUN_MINUTES)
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
