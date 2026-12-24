# tests/test_pipeline_cli.py
"""
No-key, no-DB tests for pipeline.main(argv) (TEST-29): what each flag puts in
the stored config_snapshot, the Message Batches fallback, the exit code, and
that one ingest builds one LLM client.
"""

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import pipeline as pipeline_module
from pipeline import IngestionPipeline, IngestOptions, build_parser, main, resume_decision

from shared.config import Settings

_BASE = ["--title", "Notes on Pulling", "--no-quarantine", "--no-principle-audit"]
_TEXT = "The lifter keeps the bar close to the body through the whole pull."


@pytest.fixture
def cli(tmp_path, monkeypatch):
    """`cli(*flags)` runs main() over a one-line .txt with the loaders, the
    client factory and the working directories stubbed; returns the exit code.
    `cli.loader` is the StructuredLoader mock, `cli.pdf` the PDFExtractor class."""
    source = tmp_path / "notes.txt"
    source.write_text(_TEXT, encoding="utf-8")
    loader = MagicMock()
    loader.upsert_source.return_value, loader.create_run.return_value = 9, 77
    loader.latest_unfinished_run.return_value = None
    vectors = MagicMock(last_skipped_count=0)
    vectors.load_chunks.side_effect = lambda chunks, *_a, **_k: len(chunks)
    monkeypatch.setattr(pipeline_module, "StructuredLoader", lambda _s: loader)
    monkeypatch.setattr(pipeline_module, "VectorLoader", lambda _s: vectors)
    monkeypatch.setattr(Settings, "ensure_working_dirs", lambda self: None)

    def run(*flags):
        return main(["--source", str(source), *_BASE, *flags])
    run.loader, run.vectors = loader, vectors
    run.pdf = MagicMock()
    run.create_client = MagicMock()
    monkeypatch.setattr(pipeline_module, "PDFExtractor", run.pdf)
    monkeypatch.setattr(pipeline_module, "create_llm_client", run.create_client)
    run.snapshot = lambda: loader.create_run.call_args.kwargs["config_snapshot"]
    return run


def test_the_default_run_stores_the_snapshot_older_runs_resume_against(cli, capsys):
    """The key set is a contract: a new or renamed key abandons every resumable run."""
    assert cli() == 0
    settings = Settings()
    assert cli.snapshot() == {
        "embedding_model": settings.embedding_model, "llm_model": settings.llm_model,
        "template_model": settings.template_model, "vision_model": settings.vision_model,
        "batch_size": 50, "validate_chunks": True, "batch": False, "max_pages": 0, "classifier": "heuristic",
        "contextualize": False, "use_vision": False, "force_vision": False, "split_spreads": True,
        "ocr_postcorrect": False, "blank_pages": [],
    }
    result = cli.loader.complete_run.call_args.args[1]
    assert result["chunks_loaded"] == 1 and result["sections_failed"] == []
    assert "Ingestion result" in capsys.readouterr().out
    cli.create_client.assert_not_called()                     # nothing here needed an LLM, or a key


def test_flags_reach_the_snapshot_and_the_extractor(cli):
    assert cli("--vision", "--force-vision", "--ocr-postcorrect", "--no-split-spreads", "--no-ocr-cache",
               "--max-pages", "12", "--blank-pages", "33,15", "--flip-pages", "40,47-49") == 0
    snapshot = cli.snapshot()
    assert snapshot["flip_pages"] == [40, 47, 48, 49] and snapshot["blank_pages"] == [15, 33]
    assert (snapshot["use_vision"], snapshot["force_vision"], snapshot["ocr_postcorrect"],
            snapshot["split_spreads"], snapshot["max_pages"]) == (True, True, True, False, 12)
    kwargs = cli.pdf.call_args.kwargs
    assert kwargs["flip_pages"] == {40, 47, 48, 49} and kwargs["blank_pages"] == {15, 33}
    assert (kwargs["ocr_cache"], kwargs["split_spreads"], kwargs["force_vision"]) == (False, False, True)
    # the same command again resumes; without one of the flags it does not
    run = {"id": 5, "status": "failed", "last_processed_page": 1, "stale": False, "config_snapshot": snapshot}
    assert resume_decision(run, snapshot)[0] == "resume"
    assert resume_decision(run, {**snapshot, "flip_pages": [40]})[0] == "abandon"


def test_every_option_has_a_flag_and_the_flags_default_to_the_options_defaults():
    parser = build_parser()
    args = ["--source", "x.pdf", "--title", "T"]
    assert IngestOptions.from_args(parser.parse_args(args)) == IngestOptions()
    everything = parser.parse_args([
        *args, "--vision", "--force-vision", "--no-split-spreads", "--ocr-postcorrect", "--no-ocr-cache",
        "--blank-pages", "1", "--flip-pages", "2", "--max-pages", "3", "--classifier", "jev", "--contextualize",
        "--context-model", "m", "--batch", "--no-quarantine", "--no-principle-audit"])
    options, defaults = IngestOptions.from_args(everything), IngestOptions()
    same = [name for name in vars(defaults) if getattr(options, name) == getattr(defaults, name)]
    assert same == [], f"no flag changes {same}"


@pytest.mark.parametrize("flags", [["--flip-pages", "9-4"], ["--blank-pages", "0"], ["--type", "podcast"]])
def test_bad_arguments_stop_before_anything_is_written(cli, flags):
    with pytest.raises(SystemExit) as stopped:
        cli(*flags)
    assert stopped.value.code == 2
    cli.loader.upsert_source.assert_not_called()


def test_batch_runs_synchronously_under_openrouter(cli, monkeypatch, caplog):
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    with caplog.at_level("WARNING"):
        assert cli("--batch") == 0
    assert "--batch ignored" in caplog.text
    assert cli.snapshot()["batch"] is False and cli.pdf.call_args.kwargs["batch"] is False
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    assert cli("--batch") == 0
    assert cli.snapshot()["batch"] is True and cli.pdf.call_args.kwargs["batch"] is True


def test_a_failed_section_exits_1_and_marks_the_run_failed(cli):
    cli.vectors.load_chunks.side_effect = RuntimeError("insert failed")
    assert cli() == 1
    cli.loader.complete_run.assert_not_called()
    details = cli.loader.fail_run.call_args.kwargs["error_details"]
    assert details["sections_failed"][0]["error"] == "RuntimeError: insert failed"


def test_one_client_serves_every_stage(cli):
    """REFAC-17: OCR, the classifier fallback, principles and templates each built their own."""
    p = IngestionPipeline(Settings(), IngestOptions(use_vision=True))
    client = cli.create_client.return_value
    assert cli.pdf.call_args.args[0] is client
    assert p.principle_extractor.client is client and p.classifier.client is client and p.llm_client() is client
    cli.create_client.assert_called_once()


def test_importing_the_pipeline_configures_no_logging():
    """REFAC-16: library code no longer pulls in modules that call basicConfig at import."""
    import ast

    root = Path(pipeline_module.__file__).parent
    for name in ("pipeline.py", "quarantine_chunks.py", "processors/quarantine.py",
                 "processors/principle_audit.py", "processors/section_processor.py"):
        tree = ast.parse((root / name).read_text(encoding="utf-8"))
        top = [n for n in tree.body if not isinstance(n, (ast.FunctionDef, ast.ClassDef, ast.If))]
        assert not any("basicConfig" in ast.unparse(n) for n in top), name
        imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names} \
            | {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        assert not imported & {"principle_audit", "quarantine_chunks", "ingest_web"}, name
    web = ast.parse((root / "ingest_web.py").read_text(encoding="utf-8"))       # takes the library, not the CLI
    assert not {n.module for n in ast.walk(web) if isinstance(n, ast.ImportFrom)} & {"principle_audit", "quarantine_chunks"}
