# tests/test_ingestion_scripts.py
"""
No-DB, no-key tests for the ingestion CLI scripts' main paths: reembed.reembed,
ocr_audit, the local embedder, the Jev chunk-type judge, quarantine_source /
quarantine main, dedupe_principles.main, principle_model_compare.run_model /
main, and kobo_import's pure helpers + verify. Their pure helpers already had
tests; the paths that talk to the DB / APIs are driven here with fakes.
"""

import asyncio
import json
import sys
import types
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))


class FakeCursor:
    """Answers fetchall() in order; records execute / executemany."""
    def __init__(self, *fetchalls):
        self._fetchalls = list(fetchalls)
        self.executed, self.executemany_calls = [], []
        self.rowcount = 3

    def execute(self, sql, params=None):
        self.executed.append((" ".join(sql.split()), params))

    def executemany(self, sql, seq):
        self.executemany_calls.append((" ".join(sql.split()), list(seq)))

    def fetchall(self):
        return self._fetchalls.pop(0) if self._fetchalls else []

    def close(self):
        pass


def fake_conn(cursor):
    conn = MagicMock()
    conn.cursor.return_value = cursor
    return conn


# ── reembed ──────────────────────────────────────────────────────

def _reembed_env(rows, width=4):
    import reembed
    cur = FakeCursor(rows)
    loader = MagicMock()
    loader.conn = fake_conn(cur)
    loader._embed_batch.side_effect = lambda texts: [[0.1] * width for _ in texts]
    settings = SimpleNamespace(embedding_model="text-embedding-3-large", embedding_dim=4)
    patches = (patch.object(reembed, "Settings", return_value=settings),
               patch("loaders.vector_loader.VectorLoader", return_value=loader))
    return reembed, cur, loader, patches


def test_reembed_writes_every_row_in_batches():
    reembed, cur, loader, (p1, p2) = _reembed_env([(1, "a"), (2, "b"), (3, "c")])
    with p1, p2:
        assert reembed.reembed(None, dry_run=False, batch_size=2) == 3
    updates = [e for e in cur.executed if e[0].startswith("UPDATE knowledge_chunks")]
    assert [u[1][2] for u in updates] == [1, 2, 3] and updates[0][1][1] == "text-embedding-3-large"
    assert loader.conn.commit.call_count == 2 and loader._embed_batch.call_count == 2
    loader.close.assert_called_once()


def test_reembed_dry_run_and_width_mismatch():
    reembed, cur, loader, (p1, p2) = _reembed_env([(1, "a")])
    with p1, p2:
        assert reembed.reembed(7, dry_run=True) == 0
    loader._embed_batch.assert_not_called()
    assert cur.executed[0][1][1] == 7                                   # scoped to the source
    reembed, cur, loader, (p1, p2) = _reembed_env([(1, "a")], width=3)
    with p1, p2, pytest.raises(SystemExit, match="3-d vectors"):
        reembed.reembed(None, dry_run=False)


# ── ocr_audit ────────────────────────────────────────────────────

def _pages(n):
    topics = ["snatch pulls", "clean recovery", "jerk dip", "front squat", "overhead squat", "hang power clean"]
    return [" ".join(f"Page {i}: {topics[i % len(topics)]} are trained with sets of {i + 2} at {60 + i} percent, "
                     f"week {w} of the {topics[(i + w) % len(topics)]} block." for w in range(20)) for i in range(n)]


def test_ocr_audit_reports_and_clears_suspect_pages(tmp_path, capsys):
    import ocr_audit
    p = _pages(4)
    cache = tmp_path / "abc.json"
    cache.write_text(json.dumps({"model": "m", "pages": {"0": p[0], "1": "", "2": p[2], "3": p[3]}}), encoding="utf-8")
    assert ocr_audit.audit(cache, None, clear=False) == 1
    out = capsys.readouterr().out
    assert "4 pages, 1 suspect" in out and "p2" in out and "blank" in out
    assert ocr_audit.audit(cache, None, clear=True) == 1
    assert "1" not in json.loads(cache.read_text(encoding="utf-8"))["pages"]
    assert "cleared 1 page(s)" in capsys.readouterr().out


def test_ocr_audit_main_walks_the_cache_dir(tmp_path, monkeypatch):
    import ocr_audit
    p = _pages(3)
    (tmp_path / "a.json").write_text(json.dumps({"pages": {"0": p[0], "1": p[1], "2": p[2]}}), encoding="utf-8")
    (tmp_path / "a.report.json").write_text("{}", encoding="utf-8")          # reports are skipped
    monkeypatch.setattr(ocr_audit, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(sys, "argv", ["ocr_audit.py"])
    assert ocr_audit.main() == 0
    (tmp_path / "b.json").write_text(json.dumps({"pages": {"0": p[0], "1": ""}}), encoding="utf-8")
    assert ocr_audit.main() == 1                                              # any suspect → exit 1


# ── local embedder ───────────────────────────────────────────────

def test_local_embedder_fits_dimension_and_uses_the_query_prompt(monkeypatch):
    calls = []

    class FakeST:
        def __init__(self, name, device=None, trust_remote_code=False):
            self.name = name

        def get_sentence_embedding_dimension(self):
            return 3

        def encode(self, texts, **kw):
            calls.append(kw)
            return [[1.0, 0.0, 0.0] for _ in texts]

    monkeypatch.setitem(sys.modules, "sentence_transformers", types.SimpleNamespace(SentenceTransformer=FakeST))
    from loaders.local_embedder import LocalEmbedder
    emb = LocalEmbedder("Qwen/Qwen3-Embedding-0.6B", dim=5)
    assert emb.native_dim == 3 and emb.query_prompt == "query"
    docs = emb.embed_documents(["a", "b"])
    assert len(docs) == 2 and len(docs[0]) == 5 and emb.embed_documents([]) == []
    assert len(emb.embed_query("q")) == 5 and calls[-1]["prompt_name"] == "query"
    assert LocalEmbedder("bge-m3", dim=3).query_prompt is None


# ── Jev calls (processors.jev_judge) ─────────────────────────────

@pytest.fixture
def jev(monkeypatch):
    """A fake typesafe_sdk. A state whose text holds "boom" fails; every other
    call answers and reports `usage`. `most` is the peak number in flight."""
    seen = SimpleNamespace(now=0, most=0, states=[], usage=SimpleNamespace(input_tokens=500_000, output_tokens=2))

    class Client:
        def __init__(self, model=None):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def system_one(self, state, questions):
            seen.now += 1
            seen.most = max(seen.most, seen.now)
            await asyncio.sleep(0)
            seen.now -= 1
            if "boom" in str(state):
                raise RuntimeError("503")
            noul = SimpleNamespace(noul=0.25)
            seen.states.append(state)
            return SimpleNamespace(choices={"chunk_type": SimpleNamespace(choice="periodization", confidence=0.83),
                                            "type": SimpleNamespace(choice="program_template", confidence="0.75")},
                                   nouls={"junk": noul, "same": noul}, usage=seen.usage)

    monkeypatch.setitem(sys.modules, "typesafe_sdk", types.SimpleNamespace(
        AsyncTypeSafeClient=Client, Choice=lambda **kw: kw, Noul=lambda **kw: kw))
    return seen


def test_every_jev_caller_keeps_answers_and_skips_failures(jev):
    from dedupe_principles import judge_pairs
    from processors.jev_judge import label_chunk_types
    from quarantine_chunks import score_chunks

    assert label_chunk_types({1: "a deload week", 2: "boom"}, concurrency=2) == {1: ("periodization", 0.83)}
    assert score_chunks({7: "an index", 8: "boom"}) == {7: 0.25}
    landed: list[tuple[int, float]] = []
    assert judge_pairs([{"a": "boom"}, {"a": "x"}], on_result=lambda k, p: landed.append((k, p))) == {1: 0.25}
    assert landed == [(1, 0.25)]                      # only a score that landed reaches the cache
    assert judge_pairs([{"a": "x"}]) == {0: 0.25}


def test_the_jev_classifier_answers_by_section_index(jev):
    """UTIL-5: the classifier asks through `ask_many` — the section's first
    CLASSIFIER_SAMPLE_CHARS, a failed section left to the heuristic, the calls
    priced into the ledger."""
    from config import Settings
    from processors.classifier import ContentClassifier, ContentType

    from shared import spend
    from shared.constants import CLASSIFIER_SAMPLE_CHARS

    clf = ContentClassifier(Settings(), classifier="jev")
    with spend.track() as ledger:
        got = clf._jev_classify(["Week 1", "boom", "x" * (CLASSIFIER_SAMPLE_CHARS + 50)])
    assert got == {0: (ContentType.PROGRAM_TEMPLATE, 0.75), 2: (ContentType.PROGRAM_TEMPLATE, 0.75)}
    assert jev.states == [{"section": "Week 1"}, {"section": "x" * CLASSIFIER_SAMPLE_CHARS}]
    assert [(r["role"], r["calls"]) for r in ledger.rows()] == [("jev_classify", 2)]
    assert clf._jev_classify([]) == {}


def test_ask_many_bounds_concurrency_and_reports_each_reply(jev):
    from processors.jev_judge import ask_many

    landed: list[int] = []
    replies = ask_many({i: {"passage": str(i)} for i in range(9)}, {"q": {}}, lambda k, _r: landed.append(k), 3)
    assert sorted(replies) == sorted(landed) == list(range(9)) and jev.most == 3
    assert ask_many({}, {"q": {}}) == {}


def test_jev_calls_are_priced_into_the_open_ledger(jev):
    from processors.jev_judge import ask_many

    from shared import spend
    from shared.constants import JEV_INPUT_USD_PER_MTOK

    with spend.track() as ledger:
        ask_many({1: "x", 2: "y", 3: "boom"}, {"q": {}}, role="jev_junk")
        jev.usage = None                              # a reply without token counts
        ask_many({4: "z"}, {"q": {}}, role="jev_junk")
    row, = ledger.rows()
    assert (row["kind"], row["role"], row["calls"]) == ("jev", "jev_junk", 3)
    assert row["usd"] == pytest.approx(JEV_INPUT_USD_PER_MTOK) and row["input_tokens"] == 1_000_000
    assert (row["estimated_calls"], row["unpriced_calls"]) == (2, 1)


# ── quarantine ───────────────────────────────────────────────────

def test_quarantine_source_scores_writes_and_counts(monkeypatch):
    import quarantine_chunks as qc
    cur = FakeCursor([(1, "Index … 12, 45", False), (2, "Snatch pulls build the finish", True), (3, "TOC", False)])
    monkeypatch.setattr(qc.psycopg2, "connect", lambda url: fake_conn(cur))
    monkeypatch.setattr("processors.quarantine.score_chunks", lambda passages: {1: 0.95, 2: 0.1, 3: 0.2})
    assert qc.quarantine_source(9, SimpleNamespace(database_url="db"), threshold=0.7) == 1
    assert [p for p in cur.executemany_calls[0][1]] == [(0.95, 1), (0.1, 2), (0.2, 3)]
    sqls = [e[0] for e in cur.executed]
    assert any("quarantined = TRUE" in s for s in sqls) and any("quarantined = FALSE" in s for s in sqls)


def test_quarantine_source_with_no_chunks(monkeypatch):
    import quarantine_chunks as qc
    monkeypatch.setattr(qc.psycopg2, "connect", lambda url: fake_conn(FakeCursor([])))
    assert qc.quarantine_source(9, SimpleNamespace(database_url="db")) == 0


def test_quarantine_main_release_rescore_and_dry_run(monkeypatch, capsys):
    import quarantine_chunks as qc
    rows = [(1, "junk", False, 0.9), (2, "coaching", True, 0.2)]
    monkeypatch.setattr(qc, "Settings", lambda: SimpleNamespace(database_url="db"))
    cur = FakeCursor(rows)
    monkeypatch.setattr(qc.psycopg2, "connect", lambda url: fake_conn(cur))
    assert qc.main(["--release", "--source-id", "4", "--limit", "10"]) == 0
    assert "released 2 chunk(s)" in capsys.readouterr().out
    assert cur.executed[0][1] == [qc.PASSAGE_CHARS, 4, 10]
    cur = FakeCursor(rows)
    monkeypatch.setattr(qc.psycopg2, "connect", lambda url: fake_conn(cur))
    assert qc.main(["--rescore-from-db", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "DRY RUN" in out and "quarantine 1, release 1" in out
    assert not any(e[0].startswith("UPDATE") for e in cur.executed)


# ── dedupe ───────────────────────────────────────────────────────

def test_dedupe_main_release_and_dry_run(monkeypatch, capsys, tmp_path):
    import dedupe_principles as dp
    monkeypatch.setattr(dp, "Settings", lambda: SimpleNamespace(database_url="db"))
    cur = FakeCursor()
    monkeypatch.setattr(dp.psycopg2, "connect", lambda url: fake_conn(cur))
    assert dp.main(["--release"]) == 0
    assert "released 3 principle(s)" in capsys.readouterr().out

    rows = [(1, "Deload every 4th week", "deload", 10, {}, {}, "r"),
            (2, "Deload each fourth week", "deload", 11, {}, {}, "r"),
            (3, "Pull at 90-110%", "intensity", 10, {}, {}, "r")]
    cur = FakeCursor(rows)
    monkeypatch.setattr(dp.psycopg2, "connect", lambda url: fake_conn(cur))
    loader = MagicMock()
    loader._embed_batch.return_value = [[1.0, 0.0], [0.99, 0.1], [0.0, 1.0]]
    monkeypatch.setattr(dp, "VectorLoader", lambda s: loader)
    def fake_judge(states, on_result=None):
        on_result(0, 0.92)
        return {0: 0.92}

    monkeypatch.setattr(dp, "judge_pairs", fake_judge)
    cache = tmp_path / "scores.jsonl"              # never the real sources/ cache
    assert dp.main(["--dry-run", "--score-cache", str(cache)]) == 0
    out = capsys.readouterr().out
    assert "1 duplicate pairs" in out and "1 cross-source" in out and "#2" in out
    assert not cur.executemany_calls
    assert len(dp.ScoreCache(cache).scores) == 1    # the judged score was cached


# ── principle_model_compare ──────────────────────────────────────

def test_run_model_scores_claims_against_the_window_and_totals(monkeypatch):
    import principle_model_compare as pmc
    principle = SimpleNamespace(principle_name="Pull range", recommendation={"intensity_ceiling": 110},
                                condition={})
    empty = SimpleNamespace(principle_name="Rule", recommendation={}, condition={})
    ext = MagicMock()
    ext.request_params.return_value = {}
    ext.parse_response.side_effect = [[principle, empty], RuntimeError("never reached")]
    msg = SimpleNamespace(usage=SimpleNamespace(input_tokens=1000, output_tokens=200))
    monkeypatch.setattr(pmc, "PrincipleExtractor", lambda s: ext)
    calls = iter([msg, RuntimeError("402 payment required")])

    def create(*a, **k):
        v = next(calls)
        if isinstance(v, Exception):
            raise v
        return v
    monkeypatch.setattr(pmc, "create_message_growing", create)
    import config
    monkeypatch.setattr(config, "Settings", lambda llm_model: SimpleNamespace(llm_model=llm_model))
    windows = [{"label": "book:1", "title": "T", "text": "Pulls at 90-100% of the clean."},
               {"label": "web:x", "title": "W", "text": "x"}]
    out = pmc.run_model("moonshotai/kimi-k3", windows)
    first, second = out["windows"]
    assert first["principles"] == 2 and first["claims"] == 1 and first["unsupported"] == 1
    assert first["empty_recommendation"] == 1 and first["unsupported_claims"] == ["Pull range: recommendation.intensity_ceiling=110"]
    assert second["error"] == "402 payment required" and second["principles"] == 0
    assert out["totals"]["failed_windows"] == 1 and out["totals"]["principles"] == 2


def test_principle_model_compare_main_writes_results(monkeypatch, tmp_path, capsys):
    import principle_model_compare as pmc
    windows = [{"label": "book:1", "title": "T", "text": "abc", "source_id": 1}]
    monkeypatch.setattr(pmc, "pick_windows", lambda cur: windows)
    monkeypatch.setattr(pmc, "run_model", lambda m, w, checkpoint=None: {"model": m, "windows": [], "totals": {
        "principles": 3, "with_numbers": 1, "claims": 2, "unsupported": 1, "empty_recommendation": 0,
        "parser_repairs": 0, "failed_windows": 0, "latency_s": 4.0, "cost_usd": 0.01}})
    import config
    import psycopg2
    monkeypatch.setattr(config, "Settings", lambda: SimpleNamespace(database_url="db"))
    monkeypatch.setattr(psycopg2, "connect", lambda url: MagicMock())
    out = tmp_path / "r.json"
    monkeypatch.setattr(sys, "argv", ["pmc", "--model", "a", "--model", "b", "--out", str(out)])
    pmc.main()
    data = json.loads(out.read_text(encoding="utf-8"))
    assert [r["model"] for r in data["results"]] == ["a", "b"] and "text" not in data["windows"][0]
    assert "50.0%" in capsys.readouterr().out


# ── kobo_import ──────────────────────────────────────────────────

def test_kobo_helpers_and_verify(tmp_path, capsys):
    import kobo_import as ki
    assert ki._ids("3,5-7") == [3, 5, 6, 7] and ki._ids("9") == [9]
    assert ki._clean_name('A: B/C?  "D"') == "A BC D"
    ok = tmp_path / "ok.epub"
    with zipfile.ZipFile(ok, "w") as z:
        z.writestr("ch1.xhtml", "<html><body><p>" + "snatch " * 5000 + "</p></body></html>")
    drm = tmp_path / "drm.epub"
    with zipfile.ZipFile(drm, "w") as z:
        z.writestr("META-INF/encryption.xml", "<x/>")
        z.writestr("ch1.xhtml", "<p>x</p>")
    assert ki.cmd_verify(SimpleNamespace(epub=[str(ok)])) == 0
    assert ki.cmd_verify(SimpleNamespace(epub=[str(drm)])) == 1
    out = capsys.readouterr().out
    assert "| ok" in out and "| DRM" in out


@pytest.fixture
def calibre(tmp_path, monkeypatch):
    """kobo_import with Calibre installed, both plugins present and the GUI
    closed. `replies[<exe>]` is what a command prints; `ran` records them."""
    import kobo_import as ki

    for exe in ("calibre-customize", "calibre-debug", "calibredb"):
        (tmp_path / f"{exe}.exe").touch()
    monkeypatch.setattr(ki, "CALIBRE_DIR", tmp_path)
    fake = SimpleNamespace(ki=ki, ran=[], replies={
        "tasklist": "INFO: No tasks are running",
        "calibre-customize": "File type  DeACSM  (0, 0, 16)  False\nFile type  DeDRM  (10, 0, 9)  False\n"})

    def run(args, **kw):
        name = Path(args[0]).stem
        fake.ran.append((name, *args[1:]))
        return SimpleNamespace(stdout=fake.replies.get(name, ""), stderr="", returncode=0)
    monkeypatch.setattr(ki.subprocess, "run", run)
    return fake


def _acsm(tmp_path) -> Path:
    f = tmp_path / "URLLink1.acsm"
    f.write_text("licence", encoding="utf-8")
    return f


def test_kobo_without_calibre_stops_with_the_missing_path(tmp_path, monkeypatch):
    import kobo_import as ki
    monkeypatch.setattr(ki, "CALIBRE_DIR", tmp_path / "nowhere")
    monkeypatch.setattr(ki.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="", stderr="", returncode=0))
    acsm = _acsm(tmp_path)
    for command in (lambda: ki.cmd_check(None),
                    lambda: ki.cmd_fulfil(SimpleNamespace(acsm=[str(acsm)], delete=True)),
                    lambda: ki.cmd_export(SimpleNamespace(ids="1", dest=str(tmp_path / "out")))):
        with pytest.raises(SystemExit, match="not found — install Calibre"):
            command()
    assert acsm.exists()


def test_kobo_fulfil_needs_both_plugins_and_a_closed_gui(calibre, tmp_path):
    args = SimpleNamespace(acsm=[str(_acsm(tmp_path))], delete=True)
    calibre.replies["calibre-customize"] = "File type  DeACSM  (0, 0, 16)  False\n"
    with pytest.raises(SystemExit, match="both DeACSM and DeDRM"):
        calibre.ki.cmd_fulfil(args)
    calibre.replies["tasklist"] = "calibre.exe   4242 Console"
    with pytest.raises(SystemExit, match="GUI is open"):
        calibre.ki.cmd_fulfil(args)
    assert not any(name == "calibredb" for name, *_ in calibre.ran)


def test_kobo_fulfil_reports_an_adobe_error_and_keeps_the_licence_file(calibre, tmp_path, capsys):
    acsm = _acsm(tmp_path)
    calibre.replies["calibredb"] = "Fulfilling...\nE_ADEPT_REQUEST_EXPIRED http://acs.kobo.com\n"
    assert calibre.ki.cmd_fulfil(SimpleNamespace(acsm=[str(acsm)], delete=True)) == 1
    out = capsys.readouterr().out
    assert "fulfilled=False dedrm=False ids=-" in out and "E_ADEPT_REQUEST_EXPIRED" in out
    assert acsm.exists()                              # --delete applies to fulfilled files only


def test_kobo_fulfil_fails_and_keeps_the_licence_until_the_drm_is_stripped(calibre, tmp_path, capsys):
    fulfilled = "File successfully fulfilled\nAdded book ids: 12\n"
    acsm = _acsm(tmp_path)
    args = SimpleNamespace(acsm=[str(acsm)], delete=True)
    calibre.replies["calibredb"] = fulfilled + "Executing plugin DeDRM\nUltimately failed to decrypt\n"
    assert calibre.ki.cmd_fulfil(args) == 1 and acsm.exists()
    out = capsys.readouterr().out
    assert "fulfilled=True dedrm=False ids=12" in out and "FAILED for 1 of 1 file(s), .acsm kept: URLLink1.acsm" in out
    calibre.replies["calibredb"] = fulfilled + "Executing plugin DeDRM\nPlugin returned path /x.epub\n"
    assert calibre.ki.cmd_fulfil(SimpleNamespace(acsm=[str(acsm)], delete=False)) == 0 and acsm.exists()
    assert calibre.ki.cmd_fulfil(args) == 0 and not acsm.exists()
    out = capsys.readouterr().out
    assert "fulfilled=True dedrm=True ids=12" in out and "export --ids 12`" in out and "FAILED" not in out


def test_asyncio_is_left_clean():
    # the Jev test runs an event loop via asyncio.run; make sure none is left set
    with pytest.raises(RuntimeError):
        asyncio.get_running_loop()
