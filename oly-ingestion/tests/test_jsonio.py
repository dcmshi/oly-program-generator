"""shared/jsonio.py (UTIL-2), shared/hashing.py (UTIL-10) and paths.py (UTIL-9)."""
import json
import os
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from shared import jsonio
from shared.hashing import content_hash, file_sha256, short_hash, text_sha256
from shared.jsonio import JsonlAppender, read_json, read_jsonl, write_json_atomic

# ── write_json_atomic / read_json ────────────────────────────────


def test_round_trip_creates_the_directory_and_leaves_no_temp_file(tmp_path):
    path = tmp_path / "new" / "state.json"
    write_json_atomic(path, {"a": "é 70–80 %"})
    write_json_atomic(path, {"a": "second"}, indent=1)
    assert read_json(path) == {"a": "second"}
    assert [p.name for p in path.parent.iterdir()] == ["state.json"]


def test_read_json_default_only_covers_a_missing_file(tmp_path):
    assert read_json(tmp_path / "none.json", default=[]) == []
    torn = tmp_path / "torn.json"
    torn.write_text('{"pages": {"0": "te', encoding="utf-8")
    with pytest.raises(ValueError):
        read_json(torn, default={})


@pytest.mark.parametrize("stage", ["fsync", "replace"])
def test_a_kill_mid_write_keeps_the_old_file(tmp_path, monkeypatch, stage):
    path = tmp_path / "cache.json"
    write_json_atomic(path, {"paid": "result"})

    def killed(*_a):
        raise KeyboardInterrupt
    monkeypatch.setattr(jsonio.os, stage, killed)
    with pytest.raises(KeyboardInterrupt):
        write_json_atomic(path, {"paid": "x" * 10_000})
    monkeypatch.undo()
    assert read_json(path) == {"paid": "result"}
    assert os.listdir(tmp_path) == ["cache.json"]


def test_an_unserialisable_value_leaves_the_old_file(tmp_path):
    path = tmp_path / "cache.json"
    write_json_atomic(path, {"paid": 1})
    with pytest.raises(TypeError):
        write_json_atomic(path, {"bad": object()})
    assert read_json(path) == {"paid": 1}


def test_a_briefly_locked_target_is_retried(tmp_path, monkeypatch):
    path, real, calls = tmp_path / "a.json", os.replace, []

    def flaky(src, dst):
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError("in use")
        real(src, dst)
    monkeypatch.setattr(jsonio.os, "replace", flaky)
    monkeypatch.setattr(jsonio.time, "sleep", lambda _s: None)
    write_json_atomic(path, [1])
    assert len(calls) == 3 and read_json(path) == [1]


def test_concurrent_writers_leave_one_whole_file(tmp_path):
    path, errors = tmp_path / "a.json", []

    def write(n):
        try:
            for _ in range(10):
                write_json_atomic(path, [n] * 2000)
        except Exception as e:                       # noqa: BLE001
            errors.append(e)
    threads = [threading.Thread(target=write, args=(n,)) for n in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    data = read_json(path)
    assert not errors and len(data) == 2000 and len(set(data)) == 1
    assert os.listdir(tmp_path) == ["a.json"]


# ── JSONL ────────────────────────────────────────────────────────

def test_append_after_a_torn_line_loses_only_the_torn_record(tmp_path):
    path = tmp_path / "x" / "rows.jsonl"
    rows = JsonlAppender(path)
    rows.append({"n": 1})
    with path.open("a", encoding="utf-8") as f:
        f.write('{"n": 2, "te')
    JsonlAppender(path).append({"n": 3})
    assert list(read_jsonl(path)) == [{"n": 1}, {"n": 3}]
    assert list(read_jsonl(tmp_path / "none.jsonl")) == []


def test_unicode_line_separators_inside_a_value_survive(tmp_path):
    """U+2028 / U+0085 are line breaks to str.splitlines(): OCR text holding one
    used to come back as two torn lines, and the paid item was run again."""
    path, value = tmp_path / "rows.jsonl", {"text": "a\u2028b\u0085c\nd"}
    JsonlAppender(path).append(value)
    assert list(read_jsonl(path)) == [value]


# ── the adopters ─────────────────────────────────────────────────

def test_ocr_cache_save_is_atomic(tmp_path, monkeypatch):
    from extractors.ocr_cache import OcrCache
    pdf = tmp_path / "book.pdf"
    pdf.write_bytes(b"%PDF-fake")
    cache = OcrCache(pdf, "m")
    cache.put(0, "paid page")
    cache.save()
    monkeypatch.setattr(jsonio.os, "fsync", lambda _fd: (_ for _ in ()).throw(KeyboardInterrupt()))
    cache.put(1, "next")
    with pytest.raises(KeyboardInterrupt):
        cache.save()
    monkeypatch.undo()
    assert OcrCache(pdf, "m").get(0) == "paid page"


# ── hashing and paths ────────────────────────────────────────────

def test_the_chunk_dedup_key_is_pinned():
    """Every stored chunk is keyed by this digest: a change re-embeds the corpus."""
    assert content_hash("abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    assert content_hash("") == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    # UTF-8, with no stripping or newline normalisation
    assert content_hash("é") == "4a99557e4033c3539de2eb65472017cad5f9557f7a0625a09f1c3f6e2ba69c4c"
    assert len({content_hash(t) for t in ("a", "a ", "a\n", "a\r\n")}) == 4


def test_the_loader_and_the_section_processor_use_the_pinned_dedup_key():
    from unittest.mock import MagicMock

    from loaders.vector_loader import VectorLoader
    from processors.chunker import Chunk
    from processors.section_processor import SectionProcessor

    digests = ["ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
               "4a99557e4033c3539de2eb65472017cad5f9557f7a0625a09f1c3f6e2ba69c4c"]
    chunks = [Chunk(content="[Source: A] abc", raw_content="abc"), Chunk(content="[Source: A] é", raw_content="é")]
    vl = VectorLoader.__new__(VectorLoader)
    vl.conn = MagicMock()
    cur = vl.conn.cursor.return_value
    cur.fetchall.return_value = []
    vl._embed_batch = lambda texts: [[0.0] for _ in texts]
    assert list(vl.embed_new_chunks(chunks)) == digests

    cur.fetchall.return_value = [(h, n) for n, h in enumerate(digests)]     # both stored already
    assert vl.load_chunks(chunks, source_id=7) == 0
    processor = SectionProcessor.__new__(SectionProcessor)
    processor.vector_loader = vl
    assert processor.unstored_chunks(chunks) == []
    looked_up = [c.args[1] for c in cur.execute.call_args_list if "content_hash = ANY" in c.args[0]]
    assert looked_up == [(digests,)] * 3


def test_short_and_file_hashes_agree_with_the_text_hash(tmp_path):
    f = tmp_path / "f"
    f.write_bytes(b"x" * 200_000)                     # more than one read block
    assert file_sha256(f) == text_sha256("x" * 200_000)
    assert short_hash("abc") == "ba7816bf8f01" and short_hash("abc", 16) == "ba7816bf8f01cfea"


def test_paths_are_anchored_to_the_subsystem(tmp_path, monkeypatch):
    import paths
    monkeypatch.chdir(tmp_path)
    assert paths.SOURCES_DIR == Path(__file__).resolve().parents[1] / "sources"
    assert paths.OCR_CACHE_DIR.parent == paths.WEB_CACHE_DIR.parent == paths.SOURCES_DIR
    pdf = tmp_path / "b.pdf"
    pdf.write_bytes(b"abc")
    assert paths.ocr_cache_path(pdf) == paths.OCR_CACHE_DIR / f"{text_sha256('abc')}.json"


def test_url_progress_round_trips(tmp_path):
    from ingest_web import load_progress, save_progress
    path = tmp_path / "progress.json"
    assert load_progress(path) == set()
    save_progress({"https://x/é", "https://x/a"}, path)
    assert load_progress(path) == {"https://x/é", "https://x/a"}
    assert json.loads(path.read_text(encoding="utf-8")) == ["https://x/a", "https://x/é"]
