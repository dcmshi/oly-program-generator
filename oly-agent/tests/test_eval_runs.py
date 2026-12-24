# tests/test_eval_runs.py
"""
FEAT-37: recording eval runs (`eval.runs`), what each harness records, the
/admin/eval page, and the offline fixture's ranking order. No DB, no paid call.
"""

import importlib.util
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from eval import dosing_report, judge_holdout, model_baseline, program_judge, run_eval, runs
from tests.factories import FakeConn, web_client
from web.queries import eval_runs as er

BASELINE = {"n_queries": 3, "ndcg_at_k": 0.80, "nrecall_at_k": 0.60,
            "by_kind": {"fault": {"n_queries": 1, "ndcg_at_k": 0.9, "nrecall_at_k": 0.7},
                        "session": {"n_queries": 2, "ndcg_at_k": 0.75, "nrecall_at_k": 0.55}},
            "gate": {"top_k": 5, "hybrid": False, "rerank": None},
            "golden_meta": {"built_at": "2026-12-10T05:11:59+00:00", "embedding_model": "emb"}}
GOLDEN = {"meta": {"built_at": "2026-12-10T05:11:59+00:00"}, "queries": [
    {"id": "session:a", "kind": "session", "query": "q", "grades": {"1": 2, "2": 0}},
    {"id": "fault:b", "kind": "fault", "query": "r", "grades": {"3": 1, "4": 2}}]}


@pytest.fixture
def recording(monkeypatch):
    """Recording on, into a mocked connection."""
    monkeypatch.setenv("EVAL_RUNS_RECORD", "1")
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchone.return_value = (7,)
    with patch.object(runs, "_connect", return_value=conn):
        conn.inserted = lambda: [c.args[1] for c in cur.execute.call_args_list if "INSERT INTO eval_runs" in c.args[0]]
        conn.cur = cur
        yield conn


@pytest.fixture
def recorded(monkeypatch):
    """What the harnesses pass to record_run."""
    calls = []

    def record(kind, config, metrics, cost_usd=None, **kw):
        json.dumps([config, metrics], default=str)
        calls.append({"kind": kind, "config": config, "metrics": metrics, "cost": cost_usd, **kw})
    monkeypatch.setattr(runs, "record_run", record)
    return calls


# ── record_run ───────────────────────────────────────────────────────────────

def test_a_run_is_stored_once_with_its_sha_and_models(recording):
    with patch.object(runs, "git_sha", return_value="abc"):
        assert runs.record_run(runs.RUN_EVAL, {"top_k": 5}, {"kappa": float("nan"), "n": 1}, 0.25,
                               models=["b", None, "a", "a"]) == 7
    [(kind, started, finished, config, metrics, sha, models, cost, notes)] = recording.inserted()
    assert (kind, sha, models, cost, notes) == (runs.RUN_EVAL, "abc", ["a", "b"], 0.25, None)
    assert started == finished and json.loads(config) == {"top_k": 5}
    assert json.loads(metrics) == {"kappa": None, "n": 1}               # JSONB has no NaN
    recording.commit.assert_called_once()
    recording.close.assert_called_once()


def test_recording_never_fails_the_harness(recording, caplog):
    recording.cur.execute.side_effect = RuntimeError('relation "eval_runs" does not exist')
    assert runs.record_run(runs.RUN_EVAL, {}, {}) is None
    assert "not recorded" in caplog.text and "does not exist" in caplog.text
    recording.commit.assert_not_called()
    recording.close.assert_called_once()
    with patch.object(runs, "_connect", side_effect=OSError("connection refused")):
        assert runs.record_run(runs.RUN_EVAL, {}, {}) is None
    assert runs.record_run("typo", {}, {}) is None


def test_the_suite_and_an_opted_out_run_record_nothing(monkeypatch):
    with patch.object(runs, "_connect") as connect:
        assert runs.record_run(runs.RUN_EVAL, {}, {}) is None            # conftest sets EVAL_RUNS_RECORD=0
    connect.assert_not_called()


def test_git_sha_outside_a_repo_is_none(tmp_path):
    with patch.object(runs, "_HERE", tmp_path), patch.dict("os.environ", {"GIT_CEILING_DIRECTORIES": str(tmp_path.parent)}):
        assert runs.git_sha() is None
    with patch("subprocess.run", side_effect=FileNotFoundError("git")):
        assert runs.git_sha() is None


# ── --import-baseline ────────────────────────────────────────────────────────

@pytest.fixture
def frozen(tmp_path):
    base, golden = tmp_path / "baseline.json", tmp_path / "golden.json"
    base.write_text(json.dumps(BASELINE), encoding="utf-8")
    golden.write_text(json.dumps(GOLDEN), encoding="utf-8")
    return ["--import-baseline", "--baseline", str(base), "--golden", str(golden)]


def test_import_baseline_inserts_the_frozen_numbers_once(recording, frozen, capsys):
    recording.cur.fetchone.side_effect = [None, (1,)]
    assert runs.main(frozen) == 0
    [(kind, started, finished, config, metrics, *_)] = recording.inserted()
    assert kind == runs.RUN_EVAL and started == finished == datetime(2026, 12, 10, 5, 11, 59, tzinfo=UTC)
    metrics = json.loads(metrics)
    assert metrics["gate_summary"] == {"n_queries": 3, "ndcg_at_k": 0.8, "nrecall_at_k": 0.6}
    assert metrics["golden"]["grades"] == {"0": 1, "1": 1, "2": 2} and metrics["golden"]["graded_pairs"] == 4
    assert json.loads(config)["production"] is True
    recording.cur.fetchone.side_effect = [(1,)]
    assert runs.main(frozen) == 0 and "already imported as run 1" in capsys.readouterr().out
    assert len(recording.inserted()) == 1


def test_import_baseline_dry_run_touches_nothing(frozen, capsys):
    with patch.object(runs, "_connect") as connect:
        assert runs.main([*frozen, "--dry-run"]) == 0
    connect.assert_not_called()
    assert json.loads(capsys.readouterr().out)["metrics"]["by_kind"].keys() == {"fault", "session"}


# ── What each harness records ────────────────────────────────────────────────

def _run_eval(tmp_path, *argv, results=((1, 3), (2, 4))):
    golden, base = tmp_path / "golden.json", tmp_path / "baseline.json"
    golden.write_text(json.dumps(GOLDEN), encoding="utf-8")
    base.write_text(json.dumps(BASELINE), encoding="utf-8")
    loader = MagicMock()
    loader.similarity_search.side_effect = lambda query, **kw: [
        {"id": i, "source_id": 1, "raw_content": ""} for i in (results[0] if query == "q" else results[1])]
    with patch("loaders.vector_loader.VectorLoader", return_value=loader), patch("shared.config.Settings") as settings, \
         patch.object(run_eval, "GOLDEN_PATH", golden):
        settings.return_value.embedding_model = "emb"
        return run_eval.main(["--golden", str(golden), "--baseline", str(base), *argv])


def test_run_eval_records_the_gate_even_when_it_fails(tmp_path, recorded):
    assert _run_eval(tmp_path, results=((9,), (9,))) == 1
    [r] = recorded
    assert r["kind"] == runs.RUN_EVAL and r["config"]["production"] is True and r["cost"] == 0
    assert r["config"]["golden_built_at"] == GOLDEN["meta"]["built_at"] and len(r["metrics"]["regressed"]) == 2
    assert set(r["metrics"]["by_kind"]) == {"fault", "session"} and r["started_at"] is not None


@pytest.mark.parametrize("argv", [["--hybrid"], ["--top-k", "3"], ["--rrf-k", "10"]])
def test_an_ablation_is_not_a_production_run(tmp_path, recorded, argv):
    _run_eval(tmp_path, *argv)
    assert recorded[0]["kind"] == runs.RUN_EVAL and recorded[0]["config"]["production"] is False


def test_composed_and_rerank_have_kinds_of_their_own(tmp_path, recorded):
    with patch.object(run_eval, "evaluate_composed", return_value=([], {})):
        assert _run_eval(tmp_path, "--composed") == 0
    reranker = MagicMock(top_n=15, model="rr", calls=0, failures=0, cost_usd=0.0)
    reranker.rerank.side_effect = lambda q, results, top_k: results
    with patch("rerank.ListwiseReranker.from_settings", return_value=reranker):
        _run_eval(tmp_path, "--rerank")
    assert [r["kind"] for r in recorded] == [runs.RUN_EVAL_COMPOSED, runs.RUN_EVAL_RERANK]
    assert recorded[1]["models"] == ["emb", "rr"]


def test_dosing_report_records_every_program_it_read(recorded):
    with patch.object(dosing_report, "get_connection"), \
         patch.object(dosing_report, "program_report", side_effect=lambda conn, pid: {"program_id": pid}):
        assert dosing_report.main(["57", "58"]) == 0
    assert [p["program_id"] for p in recorded[0]["metrics"]["programs"]] == [57, 58]


def test_model_baseline_records_a_complete_run_and_keeps_the_partial_of_a_failed_one(tmp_path, recorded):
    def result(cfg, *a):
        if fail and cfg.model == "claude-sonnet-5":
            raise RuntimeError("boom")
        return {"config": cfg.label, "program_id": 9, "wall_s": 3.0, "log": {"sessions": 2, "first_try_ok": 1},
                "calls": {"cost_usd": 0.5, "mean_call_s": 1.0}}
    argv = ["--athlete-id", "2", "--config", "claude-sonnet-4-6", "--config", "claude-sonnet-5", "--out-dir", str(tmp_path)]
    partial = tmp_path / "model_baseline.json.partial.jsonl"
    fail = True
    with patch.object(model_baseline, "run_config", side_effect=result) as run_config:
        assert model_baseline.main(argv) == 1
        assert not recorded and partial.exists()                         # the finished config isn't paid for again
        fail = False
        assert model_baseline.main([*argv, "--resume"]) == 0
        assert run_config.call_count == 3
    [r] = recorded
    assert r["cost"] == 1.0 and [row["first_try_ok"] for row in r["metrics"]["rows"]] == [1, 1] and not partial.exists()


def test_program_judge_records_verdicts_without_the_texts(tmp_path, recorded):
    pair = {"program_a_id": 1, "program_b_id": 2, "criteria": {"overall": "a"}, "order_consistency": 1.0, "orders": {}}
    cited = {"program_id": 1, "pairs": 1, "judged": 1, "supports": 1, "partial": 0, "none": 0,
             "supported_share": 1.0, "details": ["text"]}
    out = tmp_path / "j.json"
    views = [MagicMock(program_id=pid, athlete_id=2, phase="p", duration_weeks=4, sessions_per_week=4) for pid in (1, 2)]
    with patch.object(program_judge, "load_program_view", side_effect=lambda conn, pid: views[pid - 1]), \
         patch("shared.db.get_connection"), patch("shared.llm.create_llm_client"), \
         patch.object(program_judge, "judge_pair", return_value=pair), \
         patch.object(program_judge, "judge_citations", return_value=cited):
        assert program_judge.main(["1", "2", "--dry-run", "--no-compare", "--no-citations"]) == 0
        assert not recorded                                              # a dry run is not a run
        assert program_judge.main(["1", "2", "--model", "m", "--out", str(out)]) == 0
    [r] = recorded
    assert r["models"] == ["m"] and "orders" not in r["metrics"]["pairs"][0] and "details" not in r["metrics"]["citations"][0]


def test_a_citation_batch_answered_in_part_is_asked_for_the_rest_on_resume(tmp_path):
    """BUG-81, in the program judge."""
    from shared.checkpoint import Checkpoint
    pairs = [{"chunk_id": 1, "week": 1, "day": 1, "exercise": "Snatch", "label": "C1", "population": None,
              "prescription": "p", "rationale": "r", "excerpt": "e"} for _ in range(3)]

    def reply(*numbers):
        return json.dumps({"judgments": [{"pair": n, "reason": "r", "support": "supports"} for n in numbers]})
    view = MagicMock(program_id=5)
    with patch.object(program_judge, "citation_pairs", return_value=pairs), \
         patch.object(program_judge, "message_text", side_effect=lambda text: text):
        with patch.object(program_judge, "_call", return_value=reply(0, 1)):
            first = Checkpoint(tmp_path / "j.json", resume=False)
            assert program_judge.judge_citations(None, "m", view, first)["judged"] == 2
            assert first.finish() is False
        with patch.object(program_judge, "_call", return_value=reply(2)) as call:
            again = Checkpoint(tmp_path / "j.json", resume=True)
            assert program_judge.judge_citations(None, "m", view, again)["judged"] == 3
            assert again.finish() is True
    prompt = call.call_args.args[2]
    assert call.call_count == 1 and "[pair 2]" in prompt and "[pair 0] W" not in prompt


def test_the_holdout_check_records_its_report(tmp_path, recorded):
    pair = {"grade": 2, "golden_v1": 1}
    holdout, out = tmp_path / "h.json", tmp_path / "c.json"
    holdout.write_text(json.dumps({"meta": {"adjudicator": "opus", "seed": 6}, "queries": {"session:a": "q"},
                                   "pairs": {"session:a": {"1": pair}}}), encoding="utf-8")
    judged = {1: MagicMock(model_dump=lambda exclude: {"grade": 2}, grade=2, topic=2, actionable=2, context_fit=2, standalone=1)}
    with patch("shared.llm.create_llm_client"), patch.object(judge_holdout, "_chunk_text", return_value={1: "t"}), \
         patch("eval.build_golden.grade_candidates", return_value={1: 2}), \
         patch.object(judge_holdout, "grade_candidates_v2", return_value=judged):
        assert judge_holdout.main(["check", "--holdout", str(holdout), "--out", str(out), "--model", "m"]) == 0
    [r] = recorded
    assert r["kind"] == runs.JUDGE_HOLDOUT and r["config"]["adjudicator"] == "opus"
    assert r["metrics"]["report"]["v2_model"]["all"]["exact"] == 1.0


# ── The offline fixture's ranking ────────────────────────────────────────────

def _fixture_tool():
    path = Path(__file__).resolve().parents[2] / "tools" / "record_eval_fixture.py"
    spec = importlib.util.spec_from_file_location("oly_record_eval_fixture", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_fixture_follows_the_stored_ranking_of_an_extended_golden_set(tmp_path):
    """--extend appends a new chunk to `snippets`; if it now ranks first, only
    `ranking` says so. Built by build_golden itself, replayed by the tool."""
    from eval import build_golden
    q = {"id": "q1", "kind": "session", "query": "snatch", "preferred_chunk_types": [], "athlete_populations": ["masters"]}
    prior, out = tmp_path / "golden.json", tmp_path / "extended.json"
    prior.write_text(json.dumps({"meta": {"excerpt": "focused"}, "queries": [
        {**q, "grades": {"1": 1, "2": 0}, "snippets": {"1": "a", "2": "b"}}]}), encoding="utf-8")

    def search(query, hybrid, athlete_populations=None, **kw):
        ids = [3, 1] if athlete_populations else [2, 1]                  # chunk 3 is new, and first in production
        return [{"id": i, "raw_content": str(i)} for i in ids]
    loader = MagicMock()
    loader.similarity_search.side_effect = search
    with patch("eval.queries.all_queries", return_value=[q]), patch("loaders.vector_loader.VectorLoader", return_value=loader), \
         patch.object(build_golden, "create_llm_client"), \
         patch.object(build_golden, "grade_candidates", side_effect=lambda c, m, query, cands: {x["id"]: 2 for x in cands}):
        assert build_golden.main(["--judge", "v1", "--extend", str(prior), "--out", str(out), "--model", "m"]) == 0
    golden = json.loads(out.read_text(encoding="utf-8"))
    tool = _fixture_tool()
    assert list(golden["queries"][0]["snippets"]) == ["1", "2", "3"]
    assert tool.rankings(golden) == {"q1": [3, 1, 2]} and tool.rankings(golden, depth=1) == {"q1": [3]}
    assert tool.unranked(golden) == []


def test_the_fixture_names_queries_whose_order_was_lost():
    tool = _fixture_tool()
    old = {"meta": {}, "queries": [{"id": "q1", "snippets": {"5": "", "4": ""}}]}
    assert tool.rankings(old) == {"q1": [5, 4]} and tool.unranked(old) == []       # a fresh build: snippets are in order
    assert tool.unranked({**old, "meta": {"extends": "golden.json"}}) == ["q1"]


# ── Panels ───────────────────────────────────────────────────────────────────

def _run(kind, metrics, config=None, day=10, **extra):
    when = datetime(2026, 12, day, 12, tzinfo=UTC)
    return {"id": day, "kind": kind, "started_at": when, "finished_at": when, "config": config or {}, "metrics": metrics,
            "git_sha": "0123456789", "models": ["emb"], "cost_usd": Decimal("0.0100"), "notes": None, **extra}


def _gate_run(ndcg, nrecall, day, fault=0.9, **config):
    summary = {"n_queries": 3, "ndcg_at_k": ndcg, "nrecall_at_k": nrecall}
    return _run(runs.RUN_EVAL, {"summary": summary, "gate_summary": summary, "by_kind": {
        "fault": {"n_queries": 1, "ndcg_at_k": fault, "nrecall_at_k": 0.7}, "new": {"n_queries": 1, "ndcg_at_k": 0.5}}},
        {"production": True, "golden_built_at": BASELINE["golden_meta"]["built_at"], **config}, day)


def test_the_gate_uses_run_evals_own_tolerance():
    tol = run_eval.REGRESSION_TOLERANCE
    held = er.gate_panel([_gate_run(0.80 - tol / 2, 0.60, 11)], BASELINE)
    assert held["rows"][0]["status"] == "pass" and held["tolerance"] == tol and held["chart"] is None
    panel = er.gate_panel([_gate_run(0.80, 0.60, 11), _gate_run(0.80 - 2 * tol, 0.60, 12, fault=0.5)], BASELINE)
    status = {r["name"]: r["status"] for r in panel["rows"]}
    assert status == {"Gate (all)": "fail", "fault": "fail", "new": None, "session": None}      # latest run; not gated; not run
    assert [s["label"] for s in panel["chart"]["series"]] == ["nDCG", "nRecall", "nDCG baseline", "nRecall baseline"]
    assert panel["chart"]["zero"] is False


def test_the_gate_shows_the_baseline_before_any_run_and_ignores_ablations():
    panel = er.gate_panel([_gate_run(0.1, 0.1, 11, production=False)], BASELINE)
    assert panel["run"] is None and [r["status"] for r in panel["rows"]] == [None] * 3
    assert panel["rows"][0]["cells"][0]["baseline"] == 0.80
    assert er.gate_panel([], None)["rows"] == []
    other = er.gate_panel([_gate_run(0.8, 0.6, 11, golden_built_at="later")], BASELINE)
    assert other["other_golden"] is True


def test_dosing_keeps_the_newest_report_of_each_program():
    def rep(pid, edits):
        return {"program_id": pid, "sessions": 4, "first_try_ok": 3, "dosing_edits_per_session": edits}
    panel = er.dosing_panel([_run(runs.DOSING_REPORT, {"programs": [rep(57, 1.0), rep(58, 2.0)]}, day=10),
                             _run(runs.DOSING_REPORT, {"programs": [rep(57, 0.5)]}, day=11)])
    assert [(r["program_id"], r["dosing_edits_per_session"], r["first_try_pct"]) for r in panel["rows"]] == \
        [(58, 2.0, 75.0), (57, 0.5, 75.0)]
    assert panel["chart"]["labels"] == ["#57", "#58"]


def test_win_rate_leaves_ties_out():
    [a, b] = er.labels_panel([{"id": 1, "name": "A", "pairs": 4, "wins": 2, "ties": 1},
                              {"id": 2, "name": "B", "pairs": 1, "wins": 0, "ties": 1}])
    assert (a["losses"], a["win_pct"]) == (1, 66.7) and b["win_pct"] is None


# ── The page ─────────────────────────────────────────────────────────────────

ADMIN = {"athlete_id": 1, "athlete_name": "T", "is_admin": True}
_ACCOUNT = (r"SELECT session_version, is_admin", [{"session_version": 0, "is_admin": True}])


def _page(*rules, baseline=BASELINE):
    from web.app import app
    before = dict(app.dependency_overrides)
    try:
        with patch.object(er, "load_baseline", return_value=baseline):
            return web_client(ADMIN, conn=FakeConn(_ACCOUNT, *rules)).get("/admin/eval")
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(before)


def _full():
    grade = {"n": 10, "exact": 0.77, "kappa": None, "binary": 0.9, "over": 1, "under": 2}
    side = {"ndcg_at_k": 0.8, "nrecall_at_k": 0.6, "max_source_share": 0.5}
    out = []
    for day in (10, 11):
        out += [
            _gate_run(0.8, 0.6, day), _gate_run(0.7, 0.5, day, production=False, hybrid=True, top_k=5, lexical_weight=0.2),
            _run(runs.RUN_EVAL_RERANK, {"summary": {"ndcg_at_k": 0.81}}, {"production": False, "top_k": 5, "rerank": "rr"}, day),
            _run(runs.RUN_EVAL_COMPOSED, {"by_kind": {k: {"raw": side, "composed": side, "sessions": 4, "ungraded_slots": 0}
                                                      for k in ("all", "session")}}, day=day),
            _run(runs.JUDGE_HOLDOUT, {"report": {"v1_focused": {"all": grade}, "v2_model": {"all": grade}}}, day=day),
            _run(runs.MODEL_BASELINE, {"rows": [{"config": "sol", "sessions": 8, "first_try_ok": 7, "cost_per_session": 0.011,
                                                 "mean_call_s": 9.5, "wall_s": None}]}, day=day),
            _run(runs.PROGRAM_JUDGE, {
                "pairs": [{"program_a_id": 61, "program_b_id": 62, "order_consistency": 0.9,
                           "criteria": {"progression": "a", "selection": "tie", "overall": "a"}}],
                "citations": [{"program_id": 61, "pairs": 5, "judged": 4, "supports": 3, "partial": 1, "none": 0}]}, day=day),
            _run(runs.DOSING_REPORT, {"programs": [
                {"program_id": 50 + day, "sessions": 4, "first_try_ok": 4, "flagged": 0, "dosing_edits_per_session": 1.5,
                 "raw_within_tolerance": "1/4", "dosed_within_tolerance": "4/4", "cost_usd": 0.2}]}, day=day)]
    return out


def test_the_page_renders_every_panel_with_its_chart():
    audits = [{"id": i, "name": f"Block <{i}>", "created_at": datetime(2026, 12, 1, tzinfo=UTC),
               "counts": {"error": 1, "warning": 2, "info": 0}, "checks": {"weekly_volume": 1, "citations": 2}} for i in (66, 65)]
    r = _page((r"to_regclass", [{"ok": True}]), (r"FROM eval_runs", _full()), (r"'audit'->'counts'", audits),
              (r"AS without_programs", [{"without_programs": 3}]),
              (r"FROM coach_labels", [{"id": 61, "name": "P", "pairs": 2, "wins": 1, "ties": 0}]))
    assert r.status_code == 200 and "whose programs are gone: 3." in r.text
    for name in ("gate", "composed", "holdout", "baselines", "judge", "dosing", "audit"):
        assert f'id="chart-{name}"' in r.text, name
    assert "No runs recorded yet" not in r.text and "Block &lt;66&gt;" in r.text
    assert "hybrid, top 5, lexical weight 0.2" in r.text and "rerank rr" in r.text
    assert "citations 2, weekly volume 1" in r.text and "50%" in r.text and ">Pass<" in r.text


@pytest.mark.parametrize("ready", [True, False])
def test_the_page_is_useful_before_any_run_or_the_migration(ready):
    r = _page((r"to_regclass", [{"ok": ready}]), (r"FROM eval_runs", []), (r"'audit'->'counts'", []), (r"FROM coach_labels", []))
    assert r.status_code == 200 and "0.800" in r.text                    # the baseline, from disk
    assert r.text.count("No runs recorded yet") == 6 and "python -m eval.run_eval</code>" in r.text
    assert ("make migrate" in r.text) is not ready
    assert "<canvas" not in r.text and "chart.umd" not in r.text
    assert "No pairs graded yet" in r.text and "programs are gone" not in r.text


def test_no_baseline_file_is_said_not_raised(tmp_path):
    assert er.load_baseline(tmp_path / "none.json") is None
    r = _page((r"to_regclass", [{"ok": True}]), (r"FROM eval_runs", []), (r"'audit'->'counts'", []), (r"FROM coach_labels", []),
              baseline=None)
    assert r.status_code == 200 and "There is no <code>eval/baseline.json</code>" in r.text


def test_the_page_is_for_admins():
    assert web_client({"athlete_id": 1, "athlete_name": "T"}).get("/admin/eval").status_code == 403
