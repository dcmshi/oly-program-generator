# tests/test_model_compare_resume.py
"""
`--resume` in the three paid model-comparison harnesses (TEST-28, RESUME-1),
through each script's `main()` with a fake model: an aborted run keeps what it
paid for, a resumed one sends only the rest, a failed item is sent again, and a
partial file written with other settings is refused before anything is sent.
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from shared.checkpoint import Checkpoint, CheckpointMismatch
from shared.llm import FlexUnavailable

MODEL = "claude-sonnet-5"


class Calls:
    """The paid call. Each entry of `script` is one call's outcome: an exception
    to raise, or None to answer; past its end every call is answered."""

    def __init__(self, *script):
        self.script = list(script)
        self.sent: list[str] = []

    def __call__(self, item: str):
        self.sent.append(item)
        outcome = self.script.pop(0) if self.script else None
        if outcome is not None:
            raise outcome


def _reply():
    return SimpleNamespace(usage=SimpleNamespace(input_tokens=1000, output_tokens=100), stop_reason="end_turn",
                           content=[SimpleNamespace(type="text", text="{}")])


def _partial(out: Path) -> Path:
    return out.with_name(out.name + ".partial.jsonl")


def _saved_items(out: Path) -> int:
    lines = _partial(out).read_text(encoding="utf-8").splitlines()
    return sum("_signature" not in json.loads(line) for line in lines)


# ── One driver per harness: run(calls, out, *flags) calls its main() ──────────

@pytest.fixture
def ocr(monkeypatch):
    import extractors.pdf_extractor as pdf_extractor
    import fitz
    import ocr_model_compare as harness

    import shared.llm

    # two page groups in one book: the table-heavy one and a prose one
    pages = {str(i): ("60 70 80 85 90 " * 40 if i < 5 else "word " * 200) for i in range(10)}
    monkeypatch.setattr(harness, "scanned_books", lambda: [(Path("Book - Title.pdf"), {"pages": pages, "model": "m"})])
    monkeypatch.setattr(fitz, "open", MagicMock())

    class FakeExtractor:
        def __init__(self, client, **kw):
            self.client, self.refused_pages = client, set()

        def detect_spreads(self, doc, n_pages):
            return {}

        def ocr_request(self, doc, start, end):
            return {"group": start}

        def ocr_response_pages(self, msg, start, end):
            return ["Snatch 80 x 3 x 2, week one of the block."] * (end - start)

    monkeypatch.setattr(pdf_extractor, "PDFExtractor", FakeExtractor)
    monkeypatch.setattr(shared.llm, "create_llm_client", lambda settings: MagicMock())

    def run(calls, out, *flags):
        def create(client, *, group, **kw):
            calls(f"p{group + 1}")
            return _reply()
        monkeypatch.setattr(shared.llm, "create_message_growing", create)
        monkeypatch.setattr(sys, "argv", ["ocr_model_compare.py", "--model", MODEL, "--out", str(out), *flags])
        harness.main()
    return run, ("p1", "p6"), lambda result: [g["error"] for g in result["results"][0]["groups"]]


@pytest.fixture
def principles(monkeypatch):
    import principle_model_compare as harness
    import psycopg2
    import web_fetch

    windows = [{"label": f"book:{n}", "title": "T", "text": f"Window {n}: pulls at 90%.", "source_id": n} for n in (1, 2)]
    monkeypatch.setattr(harness, "pick_windows", lambda cur: windows)
    monkeypatch.setattr(psycopg2, "connect", lambda url: MagicMock())

    class FakeExtractor:
        client = None

        def __init__(self, settings):
            pass

        def request_params(self, text, title):
            return {"text": text}

        def parse_response(self, msg, title):
            return []

    monkeypatch.setattr(harness, "PrincipleExtractor", FakeExtractor)

    def run(calls, out, *flags):
        def create(client, *, text, **kw):
            calls(text.split(":")[0])
            return _reply()
        monkeypatch.setattr(harness, "create_message_growing", create)
        monkeypatch.setattr(sys, "argv", ["principle_model_compare.py", "--model", MODEL, "--out", str(out), *flags])
        harness.main()
    yield run, ("Window 1", "Window 2"), lambda result: [w["error"] for w in result["results"][0]["windows"]]
    web_fetch._policy = web_fetch._WebPolicy()          # main() turned the fetch policy on


@pytest.fixture
def templates(monkeypatch, tmp_path):
    import pipeline
    import template_model_compare as harness

    import shared.llm

    ref = {"weeks_required": [1], "weeks_allowed": [1], "sessions": [1, 1], "exercises": [1, 1], "spot": []}
    sections = [{"id": s, "text": f"Section {s}", "sha256": s} for s in ("a", "b")]
    reference_file, sections_file = tmp_path / "reference.json", tmp_path / "sections.json"
    reference_file.write_text(json.dumps({"sections": [{"id": s["id"], "sha256": s["sha256"], **ref} for s in sections]}),
                              encoding="utf-8")
    sections_file.write_text(json.dumps(sections), encoding="utf-8")
    monkeypatch.setattr(harness, "REFERENCE", reference_file)
    monkeypatch.setattr(harness, "SECTIONS", sections_file)
    monkeypatch.setattr(shared.llm, "create_llm_client", lambda settings: MagicMock())

    def run(calls, out, *flags):
        def parse(client, model, max_tokens, text, label, on_message=None, errors=None):
            try:
                calls(text)
            except Exception as e:                      # the ingest's parser reports a failed call this way
                errors.append(str(e))
                return {}
            on_message(_reply())
            return {"weeks": [{"week_number": 1, "sessions": [{"day": 1, "exercises": [{"name": "Snatch"}]}]}]}
        monkeypatch.setattr(pipeline, "parse_program_template_text", parse)
        monkeypatch.setattr(sys, "argv", ["template_model_compare.py", "--model", MODEL, "--out", str(out), *flags])
        harness.main()
    return run, ("Section a", "Section b"), lambda result: [s["errors"] or None for s in result["results"][0]["sections"]]


@pytest.fixture(params=["ocr", "principles", "templates"])
def harness(request):
    return request.getfixturevalue(request.param)


# ── The contract ──────────────────────────────────────────────────────────────

def test_an_aborted_run_resumes_with_only_what_is_missing(harness, tmp_path):
    run, (first, second), errors = harness
    out = tmp_path / "result.json"
    calls = Calls(None, FlexUnavailable("standard not approved"))
    with pytest.raises(FlexUnavailable):
        run(calls, out)
    assert calls.sent == [first, second] and not out.exists() and _saved_items(out) == 1

    calls = Calls()
    run(calls, out, "--resume")
    assert calls.sent == [second]
    assert errors(json.loads(out.read_text(encoding="utf-8"))) == [None, None]
    assert not _partial(out).exists()                   # finished: nothing left to resume


def test_a_failed_item_is_not_saved_and_is_sent_again(harness, tmp_path):
    run, (first, second), _errors = harness
    out = tmp_path / "result.json"
    with pytest.raises(FlexUnavailable):
        run(Calls(RuntimeError("502"), FlexUnavailable("no")), out)
    assert _saved_items(out) == 0
    calls = Calls()
    run(calls, out, "--resume")
    assert calls.sent == [first, second]


def test_without_resume_every_item_is_sent(harness, tmp_path):
    run, items, _errors = harness
    out = tmp_path / "result.json"
    with pytest.raises(FlexUnavailable):
        run(Calls(None, FlexUnavailable("no")), out)
    calls = Calls()
    run(calls, out)
    assert calls.sent == list(items)


def test_a_partial_file_with_another_signature_is_refused_before_any_call(harness, tmp_path):
    run, _items, _errors = harness
    out = tmp_path / "result.json"
    Checkpoint(out, resume=False, signature={"script": "another harness"}).put("k", {"paid": True})
    before = _partial(out).read_bytes()
    calls = Calls()
    with pytest.raises(CheckpointMismatch):
        run(calls, out, "--resume")
    assert calls.sent == [] and _partial(out).read_bytes() == before      # the paid results are still there


def test_ocr_resume_refuses_a_run_made_with_other_page_images(ocr, tmp_path):
    """--split-spreads changes what each group shows the model."""
    run, _items, _errors = ocr
    out = tmp_path / "result.json"
    with pytest.raises(FlexUnavailable):
        run(Calls(None, FlexUnavailable("no")), out)
    calls = Calls()
    with pytest.raises(CheckpointMismatch):
        run(calls, out, "--resume", "--split-spreads")
    assert calls.sent == [] and _saved_items(out) == 1


def test_ocr_resume_runs_a_group_again_under_another_reasoning_mode(ocr, tmp_path):
    run, items, _errors = ocr
    out = tmp_path / "result.json"
    with pytest.raises(FlexUnavailable):
        run(Calls(None, FlexUnavailable("no")), out)
    calls = Calls()
    run(calls, out, "--resume", "--reasoning", "pipeline")
    assert calls.sent == list(items)


def test_principle_resume_extracts_a_window_again_when_its_text_changed(principles, monkeypatch, tmp_path):
    import principle_model_compare

    run, (first, second), _errors = principles
    out = tmp_path / "result.json"
    with pytest.raises(FlexUnavailable):
        run(Calls(None, FlexUnavailable("no")), out)
    windows = principle_model_compare.pick_windows(None)
    monkeypatch.setattr(principle_model_compare, "pick_windows",
                        lambda cur: [{**windows[0], "text": "Window 1: rewritten."}, windows[1]])
    calls = Calls()
    run(calls, out, "--resume")
    assert calls.sent == [first, second]
