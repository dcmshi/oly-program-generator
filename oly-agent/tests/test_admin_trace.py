# tests/test_admin_trace.py
"""
FEAT-36: the generation trace — what a run and its attempts record, how the
viewer lays them out, and the two admin routes.
"""

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from run_trace import RunTrace
from tests.factories import FakeConn, web_client
from web.queries.trace import build_runs, get_attempt_detail, group_sessions, totals

from shared.constants import PROMPT_STATIC_DYNAMIC_MARKER
from shared.llm import served_provider

START = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)


def _attempt(id=1, week=1, day=1, number=1, *, at_s=10.0, took_ms=4000, stage="generate", status="success", **extra):
    return {"id": id, "week_number": week, "day_number": day, "attempt_number": number, "stage": stage,
            "status": status, "model": "openai/gpt-6.1-sol", "provider": "OpenAI", "duration_ms": took_ms,
            "input_tokens": 2500, "output_tokens": 900, "estimated_cost_usd": 0.02, "validation_errors": None,
            "error_message": None, "logged_at": START + timedelta(seconds=at_s), "cache_read_tokens": 4000,
            "cache_creation_tokens": 0, "validation_warnings": None, "dosing_edits": None, "kept": False,
            "superseded": False, "outcome": None, **extra}


def _run(steps, kind="generate", start=START, duration_ms=100_000):
    return {"kind": kind, "started_at": start.isoformat(), "duration_ms": duration_ms,
            "steps": [{"step": n, "start_ms": s, "duration_ms": d, **e} for n, s, d, e in steps]}


# ── Recording ────────────────────────────────────────────────────────────────

def test_a_run_appends_its_steps_to_the_program():
    trace, conn = RunTrace("resume"), MagicMock()
    with trace.step("assess"):
        pass
    with pytest.raises(ValueError), trace.step("plan"):
        raise ValueError("no plan")
    with patch("run_trace.execute") as execute:
        trace.save(conn)
        execute.assert_not_called()                 # no program row yet: nowhere to store it
        trace.program_id = 7
        trace.save(conn)
    _, sql, (stored, program_id) = execute.call_args.args
    [run] = json.loads(stored)
    assert program_id == 7 and "generation_params->'trace'" in sql
    assert run["kind"] == "resume" and datetime.fromisoformat(run["started_at"]).tzinfo is not None
    assert [(s["step"], s.get("failed")) for s in run["steps"]] == [("assess", None), ("plan", True)]
    assert all(s["duration_ms"] >= 0 for s in run["steps"])


def test_a_trace_that_cannot_be_stored_never_fails_the_run():
    trace, conn = RunTrace(), MagicMock()
    trace.program_id = 7
    with patch("run_trace.execute", side_effect=RuntimeError("gone")):
        trace.save(conn)
    conn.commit.assert_not_called()


def test_served_provider_reads_openrouters_field_only():
    assert served_provider(SimpleNamespace(model_extra={"provider": "DeepInfra"})) == "DeepInfra"
    for other in (SimpleNamespace(model_extra={}), SimpleNamespace(), MagicMock()):
        assert served_provider(other) is None


def test_an_attempts_row_carries_stage_duration_and_provider():
    from generate import _call_llm, _log_generation

    response = SimpleNamespace(content=[SimpleNamespace(type="text", text="[]")], stop_reason="end_turn",
                               usage=SimpleNamespace(input_tokens=1, output_tokens=1, model_extra={}),
                               model_extra={"provider": "DeepInfra"})
    with patch("generate.create_message_with_retries", return_value=response), \
         patch("generate.time.perf_counter", side_effect=[5.0, 7.5]):
        used = _call_llm(MagicMock(), model="m").used
    assert (used.provider, used.duration_ms) == ("DeepInfra", 2500)
    with patch("generate.create_message_with_retries", side_effect=TimeoutError), \
         patch("generate.time.perf_counter", side_effect=[5.0, 6.0]):
        failed = _call_llm(MagicMock(), model="m").used
    assert (failed.provider, failed.duration_ms) == (None, 1000)       # a failed call took time too

    conn = MagicMock()
    _log_generation(conn, 1, 1, 1, 1, "m", "p", "r", None, 1, 1, "success", stage="repair",
                    duration_ms=used.duration_ms, provider=used.provider)
    sql, params = conn.cursor.return_value.__enter__.return_value.execute.call_args.args
    columns = [c.strip() for c in re.search(r"INSERT INTO generation_log\s*\((.*?)\)", sql, re.S).group(1).split(",")]
    assert columns[-1] == "created_at" and "clock_timestamp()" in sql
    row = dict(zip(columns[:-1], params, strict=True))
    assert (row["stage"], row["duration_ms"], row["provider"]) == ("repair", 2500, "DeepInfra")


def test_stages_mirror_the_migration_check():
    from shared.schema_enums import GENERATION_STAGES
    source = (Path(__file__).parents[1] / "migrations" / "versions" / "0028_generation_trace.py").read_text(encoding="utf-8")
    assert GENERATION_STAGES == tuple(re.findall(r"'(\w+)'", re.search(r"stage IN \((.*?)\)", source).group(1)))


# ── Laying it out ────────────────────────────────────────────────────────────

def test_attempts_sit_under_the_step_that_made_them():
    trace = [_run([("generate", 2000, 60_000, {}), ("repair", 70_000, 20_000, {})])]
    attempts = [_attempt(1, at_s=12, took_ms=10_000), _attempt(2, at_s=80, took_ms=5000, stage="repair")]
    [run] = build_runs(trace, attempts)
    assert [r["name"] if r["kind"] == "step" else r["attempt"]["id"] for r in run["rows"]] == ["generate", 1, "repair", 2]
    assert (run["rows"][1]["left"], run["rows"][1]["width"]) == (2.0, 10.0)      # started at 2 s, took 10 of 100 s


def test_an_attempt_belongs_to_the_run_it_was_made_in():
    later = START + timedelta(hours=1)
    trace = [_run([("generate", 0, 100_000, {})], kind="resume", start=later),
             _run([("generate", 0, 100_000, {})])]
    attempts = [_attempt(1, at_s=50), _attempt(2, at_s=3650), _attempt(3, at_s=1800), _attempt(4, at_s=-600)]
    first, second = build_runs(trace, attempts)
    assert [a["id"] for a in first["attempts"]] == [1] and [a["id"] for a in second["attempts"]] == [2]
    assert (first["kind"], second["kind"]) == ("generate", "resume")
    # 3 and 4 fall in no recorded run (a killed one, or before the trace existed)


def test_bars_stay_inside_the_run():
    trace = [_run([("generate", 0, 100_000, {})])]
    for a in (_attempt(at_s=2, took_ms=9000), _attempt(at_s=104, took_ms=1000), _attempt(took_ms=None)):
        row = build_runs(trace, [a])[0]["rows"][1]
        assert row["left"] >= 0 and row["width"] >= 0 and row["left"] + row["width"] <= 100


def test_sessions_and_totals():
    attempts = [_attempt(1, status="validation_error"), _attempt(2, number=2, outcome="success"),
                _attempt(3, day=2, estimated_cost_usd=None, input_tokens=None)]
    one, two = group_sessions(attempts)
    assert [a["id"] for a in one["attempts"]] == [1, 2] and one["outcome"] == "success" and two["outcome"] is None
    assert totals(None, attempts)["explain_usd"] is None
    t = totals([_run([("explain", 0, 5, {"cost_usd": 0.01})])], attempts)
    assert t["sessions_usd"] == pytest.approx(0.04) and t["explain_usd"] == 0.01 and t["input_tokens"] == 5000


# ── Routes ───────────────────────────────────────────────────────────────────

PROGRAM = {"id": 5, "name": "P", "phase": "accumulation", "status": "draft", "athlete_name": "Sam",
           "trace": None, "audit": None, "repair": None}


def _get(path, *rules, admin=True):
    conn = FakeConn((r"SELECT session_version, is_admin", [{"session_version": 0, "is_admin": admin}]), *rules)
    from web.app import app
    from web.deps import get_db
    before = app.dependency_overrides.get(get_db)
    try:
        return web_client({"athlete_id": 1, "athlete_name": "T"}, conn=conn).get(path), conn
    finally:
        if before is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = before


def test_the_trace_page_shows_the_run_and_its_attempts():
    explain = {"model": "openai/gpt-6.1-sol", "provider": "OpenAI", "calls": 1, "input_tokens": 3000,
               "output_tokens": 700, "cost_usd": 0.0123}
    audit = {"counts": {"error": 1}, "findings": [
        {"severity": "error", "check": "slots", "message": "no exercises", "week": 1, "day": 2, "exercise": None}]}
    program = {**PROGRAM, "audit": audit,
               "repair": {"targets": ["W1D2"], "repaired": ["W1D2"], "rejected": [], "cost_usd": 0.02},
               "trace": [_run([("assess", 0, 40, {}), ("generate", 50, 60_000, {}),
                               ("repair", 61_000, 9000, {"repaired": ["W1D2"]}),
                               ("explain", 70_000, 9000, explain)])]}
    attempts = [_attempt(1, status="validation_error", validation_errors=["<b>too heavy"], dosing_edits=["Snatch 4 → 5 sets"],
                         kept=True, outcome="flagged"),
                _attempt(2, day=2, superseded=True, status="failed", error_message="boom", provider=None,
                         duration_ms=None, estimated_cost_usd=None)]
    r, conn = _get("/admin/trace/5", (r"FROM generated_programs", [program]), (r"WITH final", attempts))
    assert r.status_code == 200
    for text in ("Explain", "via OpenAI", "1 min 0 s", "&lt;b&gt;too heavy", "Snatch 4 → 5 sets",
                 "kept", "superseded", "boom", "no cost recorded", "Repaired W1D2", "$0.0123",
                 'hx-get="/admin/trace/5/attempt/1"'):
        assert text in r.text, text
    assert not conn.sent(r"prompt_text|raw_response|retrieval_set")      # the large columns wait for a click


def test_a_program_from_before_the_trace_still_renders():
    old = _attempt(stage=None, duration_ms=None, provider=None, cache_read_tokens=None, cache_creation_tokens=None)
    r, _ = _get("/admin/trace/5", (r"FROM generated_programs", [PROGRAM]), (r"WITH final", [old]))
    assert r.status_code == 200 and "No step timings" in r.text and "Attempt 1" in r.text


def test_an_attempts_detail_splits_the_prompt_and_names_the_sources():
    row = {"id": 9, "prompt_text": "RULES" + PROMPT_STATIC_DYNAMIC_MARKER + "Week 2", "raw_response": "{}",
           "retrieval_set": [{"label": "C1", "id": 11, "source_id": 3, "chunk_type": "case_study", "similarity": 0.61},
                             {"label": "C2", "id": 12, "source_id": 4, "similarity": None, "population": "masters"}]}
    rules = ((r"FROM generation_log", [row]), (r"FROM sources", [{"id": 3, "title": "Everett"}]))
    conn = FakeConn(*rules)
    detail = asyncio.run(get_attempt_detail(conn, 5, 9))
    assert detail["static"] == "RULES" and detail["dynamic"] == "## Program Plan\nWeek 2"
    assert [c["title"] for c in detail["chunks"]] == ["Everett", None]
    assert conn.sent("FROM generation_log")[0][1] == (9, 5) and len(conn.sent("FROM sources")) == 1
    r, _ = _get("/admin/trace/5/attempt/9", *rules)
    assert r.status_code == 200 and "<html" not in r.text
    assert "[C1] Everett" in r.text and "Unknown source" in r.text and "for masters athletes" in r.text
    assert "cached prefix" in r.text and "Prompt: this session" in r.text


@pytest.mark.parametrize("path", ["/admin/trace/5", "/admin/trace/5/attempt/9"])
def test_the_trace_is_for_admins_and_existing_rows(path):
    r, conn = _get(path, admin=False)
    assert r.status_code == 403 and not conn.sent("generation_log|generated_programs")
    assert _get(path)[0].status_code == 404
