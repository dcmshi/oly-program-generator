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


# ── BUG-40: the import routes get a body cap sized for the advertised limit ──

_PREVIEW = {"kind": "csv", "weeks": 1, "sessions": 1, "sessions_per_week": 1, "rows": 2,
            "unmapped": [], "previous": [], "default_name": "block (imported)"}


def _csv_of(size: int) -> str:
    """A CSV of about `size` bytes: the sample sheet, padded with exercise rows."""
    row = "Back Squat,75,4x5,,,,,\n"
    return CSV + row * ((size - len(CSV)) // len(row))


def _patched_conn():
    return patch("web.routers.import_program._with_conn",
                 side_effect=lambda fn, *a, **k: _PREVIEW if fn is pi.preview else 77)


def test_a_105_kb_csv_previews():
    """It used to get a bare `413 Request body too large (max 64 KB)`."""
    body = _csv_of(105 * 1024).encode()
    assert len(body) > 100 * 1024
    with _patched_conn():
        r = _client().post("/import/preview", files={"file": ("block.csv", body, "text/csv")})
    assert r.status_code == 200 and "block (imported)" in r.text and 'name="text"' in r.text
    assert 'action="/import" enctype="multipart/form-data"' in r.text     # confirm is no longer urlencoded


def test_a_file_over_the_limit_gets_the_import_page_error():
    limit_kb = pi.IMPORT_MAX_BYTES // 1024
    for size in (pi.IMPORT_MAX_BYTES + 2048,          # reaches the router's own check
                 3 * pi.IMPORT_MAX_BYTES):            # past the middleware cap: sent back to the page
        with _patched_conn() as wc:
            r = _client().post("/import/preview", files={"file": ("block.csv", _csv_of(size).encode(), "text/csv")})
        assert r.status_code == 200 and f"The file is over {limit_kb} KB." in r.text, size
        assert "Import a program" in r.text and not wc.called, size


def test_confirm_takes_a_file_near_the_limit_as_the_browser_posts_it():
    """The confirm form is multipart and a browser sends the hidden field with
    CRLF line ends — bigger than the file, and still accepted."""
    text = _csv_of(pi.IMPORT_MAX_BYTES - 1024)
    posted = text.replace("\n", "\r\n")
    assert len(text.encode()) <= pi.IMPORT_MAX_BYTES < len(posted.encode())
    fields = {"text": (None, posted), "filename": (None, "block.csv"), "name": (None, "Block"),
              "phase": (None, "general_prep"), "mode": (None, "train")}
    with _patched_conn() as wc:
        r = _client().post("/import", files=fields, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/program/77"
    assert wc.call_args.args[3] == posted and wc.call_args.kwargs["name"] == "Block"


def test_confirm_refuses_text_over_the_limit():
    fields = {"text": (None, _csv_of(pi.IMPORT_MAX_BYTES + 2048)), "filename": (None, "block.csv"),
              "name": (None, "Block"), "phase": (None, "general_prep")}
    with _patched_conn() as wc:
        r = _client().post("/import", files=fields, follow_redirects=False)
    assert r.status_code == 200 and f"The file is over {pi.IMPORT_MAX_BYTES // 1024} KB." in r.text
    assert not wc.called


def test_other_posts_keep_the_64_kb_cap():
    with patch("web.queries.profile.update_profile", return_value=None) as update:
        r = _client().post("/profile/update", data={"name": "x" * (65 * 1024), "level": "intermediate"})
    assert r.status_code == 413 and "max 64 KB" in r.text and not update.called
    # and a GET /import with no flag shows no error
    assert "The file is over" not in _client().get("/import").text


# ── BUG-43: what the database would reject is refused at the preview ─────────

def _md(day_body: str, weeks: int = 1, days: int = 1) -> str:
    return "".join(f"**Week {w + 1}**\n" + f"**Day 1**\n{day_body}\n" * days for w in range(weeks))


@pytest.mark.parametrize(("text", "why"), [
    (_md("Back Squat 75% 4x5", weeks=17), "17 weeks"),
    (_md("Back Squat 75% 4x5", days=2), "appears twice"),
    (_md("Back Squat 0% 4x5"), "usable intensity"),
    (_md("Back Squat 75% 99999999999x5"), "out of range"),
    (_md("S" * 201 + ": 3x5"), "exercise name is over 200"),
    (_md("Back Squat 75% 4x5" + chr(0)), "NUL"),
    ("**Week 1**\n", "no training days"),
], ids=["17-weeks", "day-twice", "zero-pct", "huge-sets", "long-name", "nul", "no-days"])
def test_md_values_the_database_rejects(text, why):
    with pytest.raises(pi.ImportRefused, match=why):
        pi.parse("md", text)


@pytest.mark.parametrize(("text", "why"), [
    (CSV.replace("Snatch,70", "Snatch,nan"), "usable intensity"),
    (CSV.replace("Snatch,70", "Snatch,-5"), "usable intensity"),
    (CSV.replace("Week 1 - BASE", "Week 1 - " + "B" * 220), "heading is over 200"),
    (CSV.replace("Snatch", "S" * 140_000), "field larger"),
], ids=["nan-pct", "negative-pct", "long-label", "huge-field"])
def test_csv_values_the_database_rejects(text, why):
    with pytest.raises(pi.ImportRefused, match=why):
        pi.parse("csv", text)


def test_the_limits_themselves_import():
    assert len(pi.parse("md", _md("Back Squat 75% 4x5", weeks=16)).weeks) == 16
    top = pi.parse("csv", CSV.replace("Snatch,70", "Snatch,130")).sessions[0][1].exercises[0]
    assert top.intensity_pct == 120.0                                       # clamped, with a note, as before
    assert pi.csvi._to_int("1e999") is None


def test_the_clis_refuse_it_before_opening_a_connection(tmp_path):
    """BUG-43: they used to stop on the database's constraint error."""
    import import_program_csv
    import import_program_md
    md, sheet = tmp_path / "long.md", tmp_path / "long.csv"
    md.write_text(_md("Back Squat 75% 4x5", weeks=17), encoding="utf-8")
    header, rest = CSV.split("Week 1 - BASE\n")
    sheet.write_text(header + "".join(f"Week {n} - BASE\n{rest}" for n in range(1, 18)), encoding="utf-8")
    for module, path in ((import_program_md, md), (import_program_csv, sheet)):
        with patch.object(module, "get_connection") as connect, pytest.raises(SystemExit, match="17 weeks"):
            module.main(["--file", str(path), "--athlete-id", "1"])
        assert not connect.called


def test_a_nul_in_the_program_name_is_refused():
    with pytest.raises(pi.ImportRefused, match="program name"):
        pi.import_program(MagicMock(), 1, "md", MD, "f.md", name="a" + chr(0), phase="accumulation")


def _confirm(fn):
    """POST /import with the real `_with_conn` over a fake connection and `fn` as the import."""
    conn = MagicMock()
    with patch("shared.db.get_connection", return_value=conn), \
         patch("web.routers.import_program._import", side_effect=fn), \
         patch.object(pi, "preview", return_value=_PREVIEW):
        r = _client().post("/import", data={"text": CSV, "filename": "block.csv", "name": "Block",
                                            "phase": "general_prep"}, follow_redirects=False)
    return r, conn


def test_a_constraint_failure_is_an_import_error_not_a_500():
    import psycopg2
    from psycopg2 import errors
    r, conn = _confirm(errors.CheckViolation("violates check constraint secret_check"))
    assert r.status_code == 200 and "a value the database can&#39;t store" in r.text
    assert "secret_check" not in r.text and conn.rollback.called and conn.close.called
    # an outage is not the file's fault: it must not be blamed on it
    with pytest.raises(psycopg2.OperationalError):
        _confirm(psycopg2.OperationalError("server closed the connection"))


def test_confirming_an_unreadable_file_shows_the_reason():
    """The error page previews the file again, which raised a second time (500)."""
    with patch("shared.db.get_connection", return_value=MagicMock()), \
         patch("shared.db.fetch_one", return_value={"timezone": "UTC"}):
        r = _client().post("/import", data={"text": "just some text", "filename": "p.md", "name": "P",
                                            "phase": "accumulation"})
    assert r.status_code == 200 and "Couldn&#39;t read the file" in r.text
