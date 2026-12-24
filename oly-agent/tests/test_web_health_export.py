# tests/test_web_health_export.py
"""
TEST-22: /health with Postgres or Redis down, the two CSV exports' content, and
the import page's error branches that test_program_import.py doesn't reach.
"""

import csv
import io
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import program_import as pi
import pytest
from tests.factories import web_client


@pytest.fixture
def client():
    from web.deps import limiter
    was, limiter.enabled = limiter.enabled, False
    yield web_client({"athlete_id": 1, "athlete_name": "T"}, follow=False)
    limiter.enabled = was


# ── /health ──────────────────────────────────────────────────────────────────

def _pool(error=None):
    @asynccontextmanager
    async def acquire():
        yield MagicMock(fetchval=AsyncMock(side_effect=error, return_value=1))
    return MagicMock(acquire=acquire)


def _health(*, db=None, redis=None, db_pool=True, redis_pool=True):
    from web import async_db, jobs
    arq = MagicMock(ping=AsyncMock(side_effect=redis))
    with patch.object(async_db, "_pool", _pool(db) if db_pool else None), \
         patch.object(jobs, "_arq_pool", arq if redis_pool else None):
        return web_client().get("/health")                          # no login: a load balancer asks


def test_health_is_ok_when_both_answer():
    r = _health()
    assert r.status_code == 200 and r.json() == {"status": "ok", "checks": {"db": "ok", "redis": "ok"}}


@pytest.mark.parametrize(("down", "checks"), [
    ({"db": ConnectionError("password=hunter2")}, {"db": "error", "redis": "ok"}),
    ({"redis": ConnectionError("redis://secret@host")}, {"db": "ok", "redis": "error"}),
    ({"db_pool": False}, {"db": "error", "redis": "ok"}),          # never connected at startup
    ({"redis_pool": False}, {"db": "ok", "redis": "error"}),
    ({"db_pool": False, "redis_pool": False}, {"db": "error", "redis": "error"}),
], ids=["db-down", "redis-down", "no-db-pool", "no-redis-pool", "both"])
def test_health_is_503_and_names_what_is_down(down, checks):
    r = _health(**down)
    assert r.status_code == 503 and r.json() == {"status": "degraded", "checks": checks}
    assert "hunter2" not in r.text and "secret" not in r.text       # the page is public


# ── CSV exports ──────────────────────────────────────────────────────────────

_PROGRAM = {"id": 5, "name": "=Block 1", "phase": "accumulation", "status": "active",
            "start_date": date(2026, 3, 2), "duration_weeks": 4, "sessions_per_week": 4}


def _program_row(**kw):
    return {"week_number": 1, "day_number": 2, "session_label": "Snatch", "focus_area": None,
            "session_duration_min": None, "exercise_order": 1, "exercise_name": "Snatch", "sets": 5, "reps": "2",
            "intensity_pct": Decimal("75.0"), "intensity_reference": "snatch", "absolute_weight_kg": Decimal("60.0"),
            "rpe_target": Decimal("7.5"), "rest_seconds": 120, "backoff_sets": None, "backoff_intensity_pct": None,
            "is_max_attempt": False, "notes": None, **kw}


def _csv(response):
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/csv")
    return list(csv.reader(io.StringIO(response.text)))


def test_the_program_export_has_a_header_block_then_one_row_per_exercise(client):
    accessory = _program_row(exercise_order=2, exercise_name="Plank", intensity_pct=None, intensity_reference=None,
                             absolute_weight_kg=None, rpe_target=None, rest_seconds=None)
    test_day = _program_row(week_number=4, is_max_attempt=True, backoff_sets=2, backoff_intensity_pct=Decimal("80"),
                            notes="+1 if fast", session_duration_min=75, focus_area="snatch")
    with patch("web.routers.export.get_program_for_export",
               new=AsyncMock(return_value=(_PROGRAM, [_program_row(), accessory, test_day]))) as get:
        r = client.get("/export/program/5.csv")
    assert get.await_args.args[1:] == (5, 1)                        # scoped to the signed-in athlete
    rows = _csv(r)
    head = dict(row for row in rows[:rows.index([])])
    assert head["program"] == "'=Block 1" and head["start_date"] == "2026-03-02"
    columns, *lines = rows[rows.index([]) + 1:]
    lifts = [dict(zip(columns, line, strict=True)) for line in lines]
    assert [x["exercise"] for x in lifts] == ["Snatch", "Plank", "Snatch"]
    assert (lifts[0]["weight_kg"], lifts[0]["is_max_attempt"], lifts[0]["backoff_sets"]) == ("60.0", "", "")
    assert {lifts[1][k] for k in ("intensity_pct", "weight_kg", "rpe_target", "rest_seconds")} == {""}
    assert lifts[2]["is_max_attempt"] == "yes" and lifts[2]["notes"] == "'+1 if fast"


def test_the_program_export_404s_for_another_athletes_program(client):
    with patch("web.routers.export.get_program_for_export", new=AsyncMock(return_value=(None, []))):
        assert client.get("/export/program/99.csv").status_code == 404


def test_the_log_export_leaves_blanks_for_what_was_not_logged(client):
    full = {"log_date": date(2026, 3, 3), "program_name": "Block 1", "week_number": 1, "day_number": 1,
            "session_label": "Snatch", "session_rpe": Decimal("8.0"), "duration_min": 70,
            "bodyweight_kg": Decimal("81.0"), "sleep_quality": 4, "stress_level": 2, "session_notes": None,
            "exercise_name": "Snatch", "sets_completed": 3, "reps_per_set": [2, 2, 1], "weight_kg": Decimal("80.0"),
            "prescribed_weight_kg": Decimal("82.5"), "weight_deviation_kg": Decimal("-2.5"),
            "exercise_rpe": Decimal("8.5"), "rpe_deviation": Decimal("0.5"), "make_rate": Decimal("0.67"),
            "technical_notes": "-soft"}
    empty = {**dict.fromkeys(full), "log_date": date(2026, 3, 4)}   # a session logged with no exercises
    zero = {**full, "make_rate": Decimal("0"), "weight_kg": Decimal("0")}
    with patch("web.routers.export.get_full_training_log", new=AsyncMock(return_value=[full, empty, zero])):
        columns, *lines = _csv(client.get("/export/log.csv"))
    first, blank, missed = (dict(zip(columns, line, strict=True)) for line in lines)
    assert (first["reps"], first["make_rate_pct"], first["technical_notes"]) == ("2,2,1", "67", "'-soft")
    assert first["weight_deviation_kg"] == "-2.5"                   # a number stays a number
    assert set(blank.values()) == {"2026-03-04", ""}
    assert (missed["make_rate_pct"], missed["weight_kg"]) == ("0", "0")     # zero isn't "not logged"


# ── Import errors ────────────────────────────────────────────────────────────

CSV_TEXT = "Exercise,Percentage\nSnatch,70\n"


def _preview(client, content, name="block.csv"):
    return client.post("/import/preview", files={"file": (name, content, "text/csv")})


def test_a_file_that_is_not_utf8_says_so(client):
    r = _preview(client, "Épaulé,70\n".encode("cp1252"))
    assert r.status_code == 200 and "UTF-8" in r.text


def test_a_sheet_with_no_program_in_it_shows_the_parsers_reason(client):
    conn = MagicMock()
    with patch("shared.db.get_connection", return_value=conn), patch("shared.db.fetch_all", return_value=[]):
        r = _preview(client, b"a,b,c\n1,2,3\n")
    assert r.status_code == 200 and "Traceback" not in r.text
    assert 'name="text"' not in r.text                              # no confirm form for a file that didn't parse
    assert not conn.commit.called and conn.close.called


def test_an_importer_crash_rolls_back_and_closes(client):
    conn = MagicMock()
    with patch("shared.db.get_connection", return_value=conn), \
         patch("web.routers.import_program._import", side_effect=RuntimeError("bug in the importer")), \
         pytest.raises(RuntimeError, match="bug in the importer"):
        client.post("/import", data={"text": CSV_TEXT, "filename": "b.csv", "name": "B", "phase": "general_prep"})
    assert conn.rollback.called and conn.close.called and not conn.commit.called


def test_a_refused_import_offers_the_preview_again(client):
    preview = {"kind": "csv", "weeks": 1, "sessions": 1, "sessions_per_week": 1, "rows": 1, "unmapped": [],
               "previous": [], "default_name": "b (imported)"}
    with patch("shared.db.get_connection", return_value=MagicMock()), \
         patch("web.routers.import_program._import", side_effect=pi.ImportRefused("Already imported.")), \
         patch.object(pi, "preview", return_value=preview):
        r = client.post("/import", data={"text": CSV_TEXT, "filename": "b.csv", "name": "B", "phase": "general_prep"})
    assert r.status_code == 200 and "Already imported." in r.text and 'name="text"' in r.text


@pytest.mark.parametrize("fields", [{"phase": "deload"}, {"phase": "nonsense"}, {"filename": "b.exe"}])
def test_a_tampered_confirm_never_reaches_the_importer(client, fields):
    data = {"text": CSV_TEXT, "filename": "b.csv", "name": "B", "phase": "general_prep", **fields}
    with patch("web.routers.import_program._with_conn") as importer:
        r = client.post("/import", data=data)
    assert r.status_code == 200 and "Upload the file again" in r.text and not importer.called
