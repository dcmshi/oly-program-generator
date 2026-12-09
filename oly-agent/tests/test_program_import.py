"""FEAT-5: import a program file from text (program_import.py) and its web routes."""

from datetime import date
from unittest.mock import MagicMock, patch

import program_import as pi
import pytest

MD = """**Week 1**
**Day 1**
**Power Snatch** 60% 3x2, 70% 3x2
Back Squat 75% 4x5
**Day 2**
**Clean** 70% 4x2
"""

CSV = """GENERAL STRENGTH BLOCK 1
Week 1 - BASE
Day 1,%,Reps,%,Reps,Total Reps,Avg Intensity %,Volume
Snatch,70,3x2,75,2x2,,,
Back Squat,75,4x5,,,,,
,,,,,30,,
"""


def test_detect_kind():
    assert pi.detect_kind("Block.CSV") == "csv"
    assert pi.detect_kind("8-Week 4 Day.md") == "md" and pi.detect_kind("notes.txt") == "md"
    assert pi.detect_kind("program.xlsx") is None and pi.detect_kind("") is None


def test_parse_both_kinds_and_refuse_garbage():
    assert len(pi.parse("md", MD).sessions) == 2
    assert len(pi.parse("csv", CSV).sessions) == 1
    with pytest.raises(pi.ImportRefused, match="Couldn't read"):
        pi.parse("md", "just some text")


def test_preview_counts_and_previous_imports():
    with patch.object(pi.program_store, "exercise_lookup", return_value={"power snatch": 1, "back squat": 2}), \
         patch.object(pi.csvi, "find_previous_import", return_value=[12]) as prev:
        p = pi.preview(MagicMock(), 1, "md", MD, "8-Week Plan.md")
    assert (p["weeks"], p["sessions"], p["rows"]) == (1, 2, 4)
    assert p["previous"] == [12] and prev.call_args.kwargs["source"] == "md_import"
    assert p["default_name"] == "8-Week Plan (imported)"


def _import(kind, text, **kw):
    with patch.object(pi.csvi, "find_previous_import", return_value=kw.pop("previous", [])), \
         patch.object(pi, "fetch_all", return_value=kw.pop("logged", [])), \
         patch.object(pi.csvi, "delete_import") as delete, \
         patch.object(pi.csvi, "write_program", return_value=99) as write:
        pid = pi.import_program(MagicMock(), 1, kind, text, "f." + kind, name="N", phase="accumulation",
                                today=date(2026, 12, 9), **kw)
    return pid, write, delete


def test_train_import_is_a_draft_starting_today():
    pid, write, delete = _import("md", MD)
    assert pid == 99 and not delete.called
    kw = write.call_args.kwargs
    assert kw["status"] == "draft" and kw["start_date"] == date(2026, 12, 9) and not kw["log_as_completed"]
    assert kw["source"] == "md_import"


def test_history_import_is_completed_with_logs_ending_a_week_ago():
    _pid, write, _ = _import("csv", CSV, mode="history")
    kw = write.call_args.kwargs
    assert kw["log_as_completed"] and kw["start_date"] == date(2026, 12, 2)       # 1 week before today
    assert "status" not in kw                                                     # write_program's default: completed


def test_refusals():
    with pytest.raises(pi.ImportRefused, match="Only a CSV"):
        _import("md", MD, mode="history")
    with pytest.raises(pi.ImportRefused, match="already imported"):
        _import("md", MD, previous=[12])
    with pytest.raises(pi.ImportRefused, match="training logs"):
        _import("md", MD, previous=[12], replace=True, logged=[{"id": 12}])
    _pid, _write, delete = _import("md", MD, previous=[12], replace=True)
    assert delete.call_args.args[1] == [12]


# ── web ──────────────────────────────────────────────────────────────────────

def _client():
    from tests.test_web_routers import _client as client
    return client


def test_upload_preview_then_confirm_redirects_to_the_program():
    client = _client()
    preview = {"kind": "md", "weeks": 1, "sessions": 2, "sessions_per_week": 2, "rows": 4,
               "unmapped": ["Odd Lift"], "previous": [], "default_name": "plan (imported)"}
    with patch("web.routers.import_program._with_conn",
               side_effect=lambda fn, *a, **k: preview if fn is pi.preview else 77) as wc:
        r = client.post("/import/preview", files={"file": ("plan.md", MD.encode(), "text/markdown")})
        assert r.status_code == 200 and "2 sessions" in r.text and "Odd Lift" in r.text
        assert 'name="text"' in r.text and "plan (imported)" in r.text
        r2 = client.post("/import", data={"text": MD, "filename": "plan.md", "name": "Plan", "phase": "accumulation",
                                          "mode": "train"}, follow_redirects=False)
    assert r2.status_code == 303 and r2.headers["location"] == "/program/77"
    assert wc.call_args.kwargs["mode"] == "train" and wc.call_args.kwargs["name"] == "Plan"


def test_upload_rejects_other_files():
    r = _client().post("/import/preview", files={"file": ("plan.xlsx", b"PK", "application/octet-stream")})
    assert r.status_code == 200 and ".csv sheet" in r.text
