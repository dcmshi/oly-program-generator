# tests/test_log_page.py
"""The training-log page (UX-17, 26, 27, 28, 31, 43, 54, 61, BUG-49, FEAT-14),
from the request through the real query functions to an in-memory stand-in for
the three tables they touch."""

import re
from datetime import date
from decimal import Decimal
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from tests.test_web_routers import _check_label_targets, _make_session_cookie
from web.app import app
from web.deps import get_db
from web.queries import log_session as q

TODAY = date(2026, 12, 22)


def _exercise(id_, name, **over):
    return {"id": id_, "exercise_order": id_, "exercise_name": name, "sets": 4, "reps": 2,
            "intensity_pct": Decimal("80.0"), "intensity_reference": "snatch",
            "absolute_weight_kg": Decimal("100.0"), "rest_seconds": 150, "rpe_target": Decimal("8.0"),
            "is_max_attempt": False, "selection_rationale": None, "complex_id": None, "notes": None,
            "exercise_id": 7, **over}


class FakeConn:
    """Answers the log page's SQL from lists."""

    def __init__(self, exercises, warmups="prescribed", current_max=None):
        self.exercises, self.warmups, self.current_max = exercises, warmups, current_max
        self.log, self.entries, self.maxes_written = None, [], []

    async def fetchrow(self, sql, *args):
        if "session_version" in sql:                                       # the login check (SEC-1)
            return {"session_version": 0, "is_admin": False}
        if "FROM program_sessions ps" in sql:
            return {"id": 1, "week_number": 2, "day_number": 3, "session_label": "Snatch Day", "program_id": 4,
                    "estimated_duration_minutes": 75, "focus_area": None, "program_name": "Block",
                    "athlete_id": 1, "warmups": self.warmups} if args[0] == 1 else None
        if "DELETE FROM training_logs" in sql:
            fields = ("overall_rpe", "session_duration_minutes", "bodyweight_kg", "sleep_quality", "stress_level",
                      "athlete_notes")
            if self.entries or any(self.log[f] is not None for f in fields):
                return None
            self.log = None
            return {"id": args[0]}
        if "INSERT INTO training_logs" in sql:
            if self.log is None:
                self.log = {"id": 10, "athlete_id": args[0], "session_id": args[1], "log_date": args[2],
                            "overall_rpe": None, "session_duration_minutes": None, "bodyweight_kg": None,
                            "sleep_quality": None, "stress_level": None, "athlete_notes": None}
            return dict(self.log)
        if "FROM training_logs" in sql:
            return self.log
        if "SELECT 1 FROM session_exercises" in sql:
            return {"?column?": 1} if any(e["id"] == args[0] for e in self.exercises) else None
        if "FROM session_exercises" in sql:
            return next((e for e in self.exercises if e["id"] == args[0]), None)
        if "FROM training_log_exercises" in sql:
            return next((e for e in self.entries if e["id"] == args[0]), None)
        if "FROM athlete_maxes" in sql:
            return {"weight_kg": self.current_max} if self.current_max else None
        raise AssertionError(sql)

    async def fetch(self, sql, *args):
        if "FROM generation_log" in sql:                                   # the session's logged retrieval set
            assert args == (4, 2, 3)
            return [{"week_number": 2, "day_number": 3, "outcome": "success", "retrieval_set": [
                {"label": "C1", "source_id": 8}, {"label": "C2", "source_id": 9}]}]
        if "FROM sources" in sql:
            return [{"id": 8, "title": "Uncited Book", "author": None, "source_type": "book"},
                    {"id": 9, "title": "Managing the Training", "author": "R. Roman", "source_type": "book"}]
        return self.exercises if "FROM session_exercises" in sql else list(self.entries)

    async def fetchval(self, sql, *args):
        if "INSERT INTO training_logs" in sql:
            await self.fetchrow(sql, *args)
            return 10
        assert "INSERT INTO training_log_exercises" in sql, sql
        cols = ("log_id", "session_exercise_id", "exercise_name", "sets_completed", "reps_per_set", "weight_kg", "rpe",
                "make_rate", "technical_notes", "prescribed_weight_kg", "weight_deviation_kg", "rpe_deviation",
                "video_url")
        self.entries.append({"id": 50 + len(self.entries), "sets": None, **dict(zip(cols, args, strict=True))})
        return self.entries[-1]["id"]

    def _entry(self, tle_id):
        return next(e for e in self.entries if e["id"] == tle_id)

    async def execute(self, sql, *args):
        if "INSERT INTO training_log_sets" in sql:
            tle_id, numbers, *columns = args
            assert numbers == list(range(1, len(numbers) + 1))
            self._entry(tle_id)["sets"] = [dict(zip(("weight_kg", "reps", "makes", "miss_type"), row, strict=True))
                                           for row in zip(*columns, strict=True)]
        elif "DELETE FROM training_log_sets" in sql:
            self._entry(args[0])["sets"] = None
        elif "UPDATE training_log_exercises" in sql:
            self._entry(args[9]).update(zip(
                ("sets_completed", "reps_per_set", "weight_kg", "rpe", "make_rate", "technical_notes",
                 "weight_deviation_kg", "rpe_deviation", "video_url"), args, strict=False))
        elif "UPDATE training_logs" in sql:
            self.log.update(zip(("log_date", "overall_rpe", "session_duration_minutes", "bodyweight_kg",
                                 "sleep_quality", "stress_level", "athlete_notes"), args, strict=False))
        elif "DELETE" in sql:
            self.entries = [e for e in self.entries if e["id"] != args[0]]
        else:
            raise AssertionError(sql)


@pytest.fixture
def page():
    """page(exercises, unit=…) → (client, conn)."""
    previous = app.dependency_overrides.get(get_db)

    def build(exercises, unit="kg", **conn_args):
        conn = FakeConn(exercises, **conn_args)

        async def override():
            yield conn
        app.dependency_overrides[get_db] = override
        client = TestClient(app)
        client.cookies.set("session", _make_session_cookie(
            {"athlete_id": 1, "athlete_name": "T", "unit": unit, "bar_kg": 20}))
        return client, conn

    async def write_max(conn, athlete_id, exercise_id, weight_kg, achieved, notes=None, source="manual"):
        assert source == "max_test"
        conn.maxes_written.append((weight_kg, achieved))

    with patch("web.routers.log_session.get_athlete_timezone", return_value="UTC"), \
         patch("web.routers.log_session.today_in_tz", return_value=TODAY), \
         patch("web.jobs.running_regeneration", return_value=None), \
         patch("web.queries.program._write_athlete_max", write_max):
        yield build
    if previous is not None:
        app.dependency_overrides[get_db] = previous


def _words(html):
    return " ".join(re.sub(r"<[^>]+>", " ", html).split())


URL = "/log/session/1/exercise"


# ── UX-17 / 26 / 27: the prescription first ──────────────────────────────────

def test_the_page_opens_on_the_prescription(page):
    client, conn = page([
        _exercise(1, "Snatch", notes="Pause at the knee", selection_rationale="Builds position [C2]."),
        _exercise(2, "Back Squat", intensity_reference="back_squat", rest_seconds=None)])
    r = client.get("/log/1")
    text = _words(r.text)
    assert r.status_code == 200 and conn.log is None                       # opening it logs nothing
    assert "4×2 @ 100 kg" in text and "Pause at the knee" in text
    assert "20 bar + 25·15 a side" in text
    assert "Builds position. Managing the Training · R. Roman" in text and "[C2]" not in text
    assert "Uncited Book" not in text
    assert 'data-rest="150"' in r.text and r.text.count("data-rest=") == 1 and "Rest 2:30" in text
    assert r.text.count("✓ As prescribed") == 2 and "0 of 2 logged" in text
    assert "Finish session" in text and f'value="{TODAY}"' in r.text
    _check_label_targets(r.text, "/log/1")


def test_an_undone_entry_shows_its_why_with_the_sources_again(page):
    client, conn = page([_exercise(1, "Snatch", selection_rationale="Builds position [C2].")])
    r = client.post(URL, data={"session_exercise_id": "1", "as_prescribed": "1"})
    assert "Managing the Training" not in r.text                           # a logged row has no "Why"
    r = client.delete("/log/10/exercise/50?row=1")
    assert r.status_code == 200 and "Managing the Training · R. Roman" in _words(r.text)


def test_as_prescribed_creates_the_log_and_answers_with_the_row(page):
    client, conn = page([_exercise(1, "Snatch"), _exercise(2, "Power Snatch")])
    r = client.post(URL, data={"session_exercise_id": "1", "exercise_name": "Snatch", "as_prescribed": "1"})
    assert r.status_code == 200 and conn.log["log_date"] == TODAY and conn.log["overall_rpe"] is None
    entry = conn.entries[0]
    assert (entry["sets_completed"], entry["reps_per_set"], entry["weight_kg"]) == (4, [2, 2, 2, 2], 100)
    assert entry["rpe"] is None and entry["rpe_deviation"] is None         # nor an RPE: a tap measures nothing
    text = _words(r.text)
    assert "RPE not logged" in text and "RPE 8.0" in text and "None" not in text      # the target is still shown
    assert entry["prescribed_weight_kg"] == 100 and entry["weight_deviation_kg"] == 0
    assert entry["make_rate"] is None                                      # the tap states no make rate
    assert r.text.lstrip().startswith("<li id=\"ex-1\"") and 'id="ex-2"' not in r.text
    assert "finish-session" not in r.text                                  # nothing typed elsewhere is replaced
    assert 'id="log-status" hx-swap-oob="innerHTML"' in r.text and "1 of 2 logged" in _words(r.text)
    assert 'tabindex="-1" autofocus' in r.text                             # htmx focuses it after the swap


def test_an_rpe_is_stored_only_when_the_athlete_enters_one(page):
    client, conn = page([_exercise(1, "Snatch")])
    assert re.search(r'id="ex-1-rpe"[^>]*value=""', client.get("/log/1").text)       # the target isn't prefilled
    base = {"sets_completed": "4", "reps_per_set": "2,2,2,2", "weight_kg": "95"}
    client.post(URL, data={**base, "session_exercise_id": "1", "rpe": ""})
    assert conn.entries[0]["rpe"] is None and conn.entries[0]["rpe_deviation"] is None
    r = client.post("/log/10/exercise/50", data={**base, "rpe": "9"})
    assert conn.entries[0]["rpe"] == 9 and conn.entries[0]["rpe_deviation"] == 1 and "RPE 9.0" in r.text
    r = client.post("/log/10/exercise/50", data={**base, "rpe": ""})                  # and can be taken back
    assert conn.entries[0]["rpe"] is None and conn.entries[0]["rpe_deviation"] is None and "RPE not logged" in r.text


def test_the_adaptation_skips_entries_without_an_rpe():
    """NULLs are left out of the mean: one row 2 over target among nine taps
    reads +2, not +0.2; with no RPE at all nothing is cut."""
    import asyncio

    from redose import adaptation_from_logs
    from web.queries import adapt

    def metrics(deviations):
        rows = [{"log_id": i, "session_id": i, "deviation": d, "make_rate": None} for i, d in enumerate(deviations, 1)]
        with patch.object(adapt, "async_fetch_all", return_value=rows):
            return asyncio.run(adapt.log_metrics(None, 1, 0))

    mixed = metrics([Decimal("2.0")] + [None] * 9)
    assert mixed["rpe_deviations"] == [2.0] and mixed["logged_sessions"] == 10
    adaptation = adaptation_from_logs(mixed["rpe_deviations"], [], 10)
    assert adaptation is not None and adaptation.avg_rpe_deviation == 2.0
    untold = metrics([None] * 10)
    assert untold["rpe_deviations"] == [] and adaptation_from_logs([], [], 10) is None


def test_a_double_tap_stores_one_entry(page):
    client, conn = page([_exercise(1, "Snatch")])
    data = {"session_exercise_id": "1", "exercise_name": "Snatch", "as_prescribed": "1"}
    client.post(URL, data=data)
    r = client.post(URL, data=data)
    assert r.status_code == 200 and len(conn.entries) == 1 and "already logged" in r.text


def test_a_row_swapped_since_the_page_opened_is_refused(page):
    client, conn = page([_exercise(1, "Power Snatch")])
    for data in ({"session_exercise_id": "1", "exercise_name": "Snatch"}, {"session_exercise_id": "99"}):
        r = client.post(URL, data={**data, "as_prescribed": "1"}, headers={"HX-Request": "true"})
        assert r.status_code == 409 and "changed" in r.text and conn.log is None and not conn.entries


def test_first_save_is_refused_while_the_session_regenerates(page):
    """BUG-42 holds on the new route too."""
    client, conn = page([_exercise(1, "Snatch")])
    with patch("web.jobs.running_regeneration", return_value={"program_id": 4, "week": 2, "day": 3}):
        r = client.post(URL, data={"session_exercise_id": "1", "as_prescribed": "1"})
    assert r.status_code == 409 and conn.log is None


def test_another_athletes_session_is_not_found(page):
    client, conn = page([_exercise(1, "Snatch")])
    client.cookies.set("session", _make_session_cookie({"athlete_id": 2, "athlete_name": "U"}))
    assert client.post(URL, data={"session_exercise_id": "1", "as_prescribed": "1"}).status_code == 404
    assert conn.log is None


def test_an_extra_exercise_replaces_only_the_extras(page):
    client, conn = page([_exercise(1, "Snatch")])
    r = client.post(URL, data={"exercise_name": "Plank", "sets_completed": "3", "reps_per_set": "", "weight_kg": ""})
    assert conn.entries[0]["session_exercise_id"] is None and conn.entries[0]["weight_kg"] == 0
    assert r.text.lstrip().startswith("<section id=\"extra-exercises\"") and "no load" in r.text
    _check_label_targets(client.get("/log/1").text, "/log/1")


def test_finish_saves_the_session_fields_in_the_viewers_unit(page):
    client, conn = page([_exercise(1, "Snatch"), _exercise(2, "Clean")], unit="lb")
    client.post(URL, data={"session_exercise_id": "1", "as_prescribed": "1"})
    r = client.post("/log/1", data={"finish": "1", "unit": "lb", "overall_rpe": "8", "bodyweight": "176.4",
                                    "log_date": "2026-12-21"})
    assert conn.log["overall_rpe"] == 8 and conn.log["bodyweight_kg"] == 80.0
    assert conn.log["log_date"] == date(2026, 12, 21)
    assert r.text.lstrip().startswith("<section id=\"finish-session\"") and 'value="176.4"' in r.text
    assert "1 prescribed exercise not logged" in _words(r.text) and "exercise-log-area" not in r.text


def test_an_open_tab_from_before_the_redesign_still_works(page):
    """It sends kilos with no unit, a make rate in per cent, and swaps the area."""
    client, conn = page([_exercise(1, "Snatch")], unit="lb")
    r = client.post("/log/1", data={"overall_rpe": "7", "log_date": str(TODAY), "bodyweight": "80"})
    assert conn.log and 'id="exercise-log-area"' in r.text
    r = client.post("/log/10/exercise", data={"exercise_name": "Snatch", "session_exercise_id": "1", "weight_kg": "95",
                                              "sets_completed": "4", "reps_per_set": "2,2,2,2", "make_rate": "75"})
    assert 'id="exercise-log-area"' in r.text
    assert conn.entries[0]["weight_kg"] == 95 and conn.entries[0]["make_rate"] == 0.75


# ── UX-28: pounds in, kilos stored ───────────────────────────────────────────

def test_a_pounds_viewer_types_pounds(page):
    client, conn = page([_exercise(1, "Snatch"), _exercise(2, "Power Snatch")], unit="lb")
    html = client.get("/log/1").text
    assert "Weight (lb)" in html and "Weight (kg)" not in html and 'value="220"' in html
    base = {"unit": "lb", "sets_completed": "4", "reps_per_set": "2,2,2,2"}
    client.post(URL, data={**base, "session_exercise_id": "1", "weight_kg": "220"})
    assert conn.entries[0]["weight_kg"] == 100 and conn.entries[0]["weight_deviation_kg"] == 0
    r = client.post(URL, data={**base, "session_exercise_id": "2", "weight_kg": "225"})
    assert conn.entries[1]["weight_kg"] == 102.1 and "225 lb" in r.text
    # saving the entry again with the shown number changes nothing
    client.post("/log/10/exercise/51", data={**base, "weight_kg": "225"})
    assert conn.entries[1]["weight_kg"] == 102.1


# ── UX-43: made __ of __ ─────────────────────────────────────────────────────

@pytest.mark.parametrize("makes, attempts, stored", [
    ("", "", None), ("6", "", 0.75), ("0", "", 0.0), ("3", "4", 0.75), ("9", "", None), ("", "8", None)])
def test_make_rate_from_makes(page, makes, attempts, stored):
    client, conn = page([_exercise(1, "Snatch")])
    r = client.post(URL, data={"session_exercise_id": "1", "sets_completed": "4", "reps_per_set": "2,2,2,2",
                               "weight_kg": "100", "makes": makes, "attempts": attempts})
    assert conn.entries[0]["make_rate"] == stored
    assert ("make rate wasn't saved" in r.text) is (makes == "9")


def test_editing_an_entry_keeps_a_percentage_it_cannot_show_exactly():
    entry = {"make_rate": Decimal("0.80"), "reps_per_set": [3, 3, 3]}
    assert q.shown_makes(entry["make_rate"], entry["reps_per_set"]) == (7, 9)
    form = {"makes": "7", "attempts": "9"}
    assert q._entered_make_rate(form, [3, 3, 3], entry) == 0.8
    assert q._entered_make_rate({**form, "makes": "8"}, [3, 3, 3], entry) == pytest.approx(8 / 9)
    assert q.shown_makes(Decimal("0.80"), None) == (80, 100) and q.shown_makes(None, [3]) is None


# ── UX-31 / BUG-49: max attempts ─────────────────────────────────────────────

def _max_day():
    return [_exercise(1, "Snatch", sets=1, reps=1, is_max_attempt=True)]


def _lift(client, weight, unit="kg"):
    return client.post(URL, data={"session_exercise_id": "1", "sets_completed": "1", "reps_per_set": "1",
                                  "weight_kg": weight, "unit": unit})


def test_a_max_attempt_asks_for_the_lift(page):
    client, _ = page(_max_day())
    html = client.get("/log/1").text
    assert "✓ As prescribed" not in html and "Enter your lift" in html


def test_a_new_max_is_announced(page):
    client, conn = page(_max_day(), current_max=Decimal("100.0"))
    text = _words(_lift(client, "104").text)
    assert conn.maxes_written == [(104, TODAY)]
    assert "New PR — Snatch: 104 kg" in text and "+4 kg from 100 kg" in text


def test_a_pounds_pr_is_promoted_in_kilos(page):
    client, conn = page(_max_day(), unit="lb", current_max=Decimal("100.0"))
    text = _words(_lift(client, "231", "lb").text)
    assert conn.maxes_written == [(104.8, TODAY)] and "New PR — Snatch: 231 lb" in text


@pytest.mark.parametrize("current", [Decimal("100.0"), None])
def test_an_implausible_jump_is_logged_but_not_promoted(page, current):
    """220 typed as kilos for a 100 kg lift; with no recorded max the
    prescribed attempt is the yardstick."""
    client, conn = page(_max_day(), current_max=current)
    r = _lift(client, "220")
    assert conn.entries[0]["weight_kg"] == 220 and conn.maxes_written == []
    assert "max not updated" in r.text and "New PR" not in r.text


def test_a_corrected_entry_promotes_and_announces(page):
    client, conn = page(_max_day(), current_max=Decimal("100.0"))
    _lift(client, "220")
    r = client.post("/log/10/exercise/50", data={"weight_kg": "102", "sets_completed": "1", "reps_per_set": "1"})
    assert conn.maxes_written == [(102, TODAY)] and "New PR" in r.text
    assert r.text.lstrip().startswith('<div id="tle-50"')


@pytest.mark.parametrize("weight", ["nan", "inf", "-5", ""])
def test_a_weight_that_is_no_weight_never_promotes(page, weight):
    client, conn = page(_max_day(), current_max=Decimal("100.0"))
    assert _lift(client, weight).status_code == 200
    assert conn.entries[0]["weight_kg"] == 0 and conn.maxes_written == []


# ── editing and removing ─────────────────────────────────────────────────────

def test_removing_an_entry_brings_the_row_back_and_focuses_it(page):
    client, conn = page([_exercise(1, "Snatch"), _exercise(2, "Clean")])
    r = client.post(URL, data={"session_exercise_id": "2", "as_prescribed": "1"})
    url = re.search(r'hx-delete="([^"]+)"', r.text).group(1)
    r = client.delete(url)
    assert url == "/log/10/exercise/50?row=2" and conn.entries == []
    assert re.search(r'<li id="ex-2" tabindex="-1" autofocus', r.text) and r.text.count(" autofocus") == 1
    assert "0 of 2 logged" in _words(r.text)


def test_undoing_the_only_entry_unlogs_the_session(page):
    """An empty log would count as a trained session and block a swap or a
    regenerate; one with session details stays."""
    client, conn = page([_exercise(1, "Snatch")])
    tap = {"session_exercise_id": "1", "as_prescribed": "1"}
    client.post(URL, data=tap)
    client.delete("/log/10/exercise/50?row=1")
    assert conn.log is None
    client.post(URL, data=tap)                                             # and the page carries on
    client.post("/log/1", data={"finish": "1", "overall_rpe": "7"})
    client.delete("/log/10/exercise/50?row=1")
    assert conn.log is not None and conn.entries == []


def test_both_entry_call_sites_link_back_to_the_session(page):
    client, _ = page([_exercise(1, "Snatch")])
    added = client.post(URL, data={"session_exercise_id": "1", "as_prescribed": "1"}).text
    edited = client.post("/log/10/exercise/50", data={"weight_kg": "90", "sets_completed": "4"}).text
    assert "back=/log/1" in added and "back=/log/1" in edited


# ── FEAT-14: warm-up ramp ────────────────────────────────────────────────────

def test_warmup_ramp_only_for_athletes_who_warm_up_alone(page):
    exercises = [_exercise(1, "Snatch"), _exercise(2, "Power Snatch"),
                 _exercise(3, "Clean", intensity_reference="clean"),
                 _exercise(4, "Back Squat", intensity_reference="back_squat")]
    client, _ = page(exercises, warmups="own")
    assert client.get("/log/1").text.count("Warm-up sets") == 2            # first snatch, first clean
    client, _ = page(exercises)
    assert "Warm-up sets" not in client.get("/log/1").text

    ramp = q.warmup_ramps({"exercises": exercises, "warmups": "own"})[1]
    kgs = [w["kg"] for w in ramp]
    assert kgs == sorted(set(kgs)) and kgs[0] == 62 and kgs[-1] == 90      # 50 % of 125 → 90 % of the working 100


def test_no_ramp_where_the_program_has_its_own():
    own = {"warmups": "own"}
    written = [_exercise(1, "Snatch", intensity_pct=Decimal("55")), _exercise(2, "Snatch")]
    assert q.warmup_ramps({**own, "exercises": written}) == {}
    assert q.warmup_ramps({**own, "exercises": _max_day()}) == {}
    assert q.warmup_ramps({**own, "exercises": [_exercise(1, "Snatch + Overhead Squat", complex_id=3)]}) == {}


def test_a_complex_shows_its_scheme_once(page):
    client, conn = page([_exercise(1, "Snatch + Overhead Squat", reps=3, complex_id=3, notes="complex 1+2")])
    text = _words(client.get("/log/1").text)
    assert "4×(1+2)" in text and "complex 1+2" not in text
    client.post(URL, data={"session_exercise_id": "1", "as_prescribed": "1"})
    assert conn.entries[0]["reps_per_set"] == [3, 3, 3, 3]


# ── FEAT-9: set by set ───────────────────────────────────────────────────────

def _sets(*rows, **over):
    """Form fields for (weight, reps, result[, made[, miss]]) rows, over the
    whole-entry fields the page sends along."""
    form = {"by_set": "1", "sets_completed": "4", "reps_per_set": "2,2,2,2", "weight_kg": "100", "makes": "", **over}
    for n, row in enumerate(rows, 1):
        form.update({f"set_{n}_{k}": v for k, v in zip(("weight", "reps", "result", "made", "miss"), row, strict=False)})
    return form


def _entry_numbers(entry):
    return entry["sets_completed"], entry["reps_per_set"], entry["weight_kg"], entry["make_rate"]


def test_the_row_offers_its_prescribed_sets_unticked(page):
    client, _ = page([_exercise(1, "Snatch"), _exercise(2, "Back Squat", intensity_reference="back_squat")], unit="lb")
    html = client.get("/log/1").text
    assert html.count("data-set-row=") == 8 and not re.search(r'name="by_set"[^>]*checked', html)
    assert re.search(r'id="ex-1-set_4_weight"[^>]*value="220"', html) and "Lost behind" in html
    squat = html[html.index('id="ex-2"'):html.index('id="extra-exercises"')]
    assert 'set_1_result"' in squat and "How?" not in squat                # a missed squat has no kind to pick
    assert 'name="by_set"' not in html[html.index('id="extra-exercises"'):html.index('id="finish-session"')]
    _check_label_targets(html, "/log/1")


def test_logging_set_by_set_derives_the_row(page):
    client, conn = page([_exercise(1, "Snatch")])
    r = client.post(URL, data={"session_exercise_id": "1", "exercise_name": "Snatch", **_sets(
        ("90", "2", "made"), ("100", "2", ""), ("105", "2", "missed", "", "forward"), ("110", "1", "missed", "", "behind"),
        ("110", "1", "skipped"))})
    entry = conn.entries[0]
    assert _entry_numbers(entry) == (4, [2, 2, 2, 1], 105, pytest.approx(5 / 7))      # 105: one of its two was made
    assert entry["weight_deviation_kg"] == 5
    assert [(s["makes"], s["miss_type"]) for s in entry["sets"]] == [
        (2, None), (None, None), (1, "forward"), (0, "behind")]
    text = _words(r.text)
    assert "top 105 kg" in text and "5/7 made" in text
    assert "105 kg × 2 1/2 made (lost forward)" in text and "110 kg × 1 missed (lost behind)" in text
    assert re.search(r'name="by_set"[^>]*checked', r.text)                 # Edit opens on the sets


def test_a_tap_and_a_whole_entry_write_no_sets(page):
    client, conn = page([_exercise(1, "Snatch"), _exercise(2, "Clean")])
    client.post(URL, data={"session_exercise_id": "1", "as_prescribed": "1"})
    form = _sets(("50", "1", "missed"))
    del form["by_set"]                                                     # the rows are sent, the box is not ticked
    client.post(URL, data={"session_exercise_id": "2", **form})
    assert [e["sets"] for e in conn.entries] == [None, None]
    assert _entry_numbers(conn.entries[1]) == (4, [2, 2, 2, 2], 100, None)


def test_unmarked_sets_record_no_make_rate(page):
    client, conn = page([_exercise(1, "Snatch")])
    r = client.post(URL, data={"session_exercise_id": "1", **_sets(("100", "2", ""), ("95", "2", ""), makes="9")})
    assert _entry_numbers(conn.entries[0]) == (2, [2, 2], 100, None)
    assert "make rate wasn't saved" not in r.text                          # the hidden pair isn't read


def test_editing_the_sets_derives_again_and_unticking_drops_them(page):
    client, conn = page([_exercise(1, "Snatch")])
    client.post(URL, data={"session_exercise_id": "1", **_sets(("100", "1", "made"), ("105", "1", "missed"))})
    client.post("/log/10/exercise/50", data=_sets(("100", "1", "made"), ("105", "1", "made"), ("107", "1", "missed")))
    assert _entry_numbers(conn.entries[0]) == (3, [1, 1, 1], 105, pytest.approx(2 / 3))
    whole = {"sets_completed": "3", "reps_per_set": "1,1,1", "weight_kg": "105", "makes": "2", "attempts": "3"}
    client.post("/log/10/exercise/50", data=whole)
    assert conn.entries[0]["sets"] is None and conn.entries[0]["make_rate"] == pytest.approx(2 / 3)


def test_sets_in_pounds_keep_their_kilos(page):
    client, conn = page([_exercise(1, "Snatch")], unit="lb")
    client.post(URL, data={"session_exercise_id": "1", **_sets(("220", "2", "made"), ("225", "1", "made"), unit="lb")})
    assert [s["weight_kg"] for s in conn.entries[0]["sets"]] == [100, 102.1]
    client.post("/log/10/exercise/50", data=_sets(("220", "2", "made"), ("225", "1", "made"), unit="lb"))
    assert [s["weight_kg"] for s in conn.entries[0]["sets"]] == [100, 102.1] and conn.entries[0]["weight_kg"] == 102.1


@pytest.mark.parametrize("rows, said", [
    ([("100", "", "made")], "Set 1: enter its reps"), ([("1e9", "1", "")], "Set 1: that weight"),
    ([("100", "2", "made"), ("100", "2", "missed", "2")], "Set 2: a missed set"),
    ([("100", "1", "skipped"), ("", "", "")], "at least one set")])
def test_sets_that_cannot_be_stored_are_refused_before_anything_is_written(page, rows, said):
    client, conn = page([_exercise(1, "Snatch")])
    r = client.post(URL, data={"session_exercise_id": "1", **_sets(*rows)}, headers={"HX-Request": "true"})
    assert r.status_code == 422 and said in r.text and conn.log is None and not conn.entries


def test_another_logs_entry_keeps_its_sets(page):
    """update_exercise_log deletes sets by entry id, so it has to stop at an
    entry that isn't in the log it was given."""
    client, conn = page([_exercise(1, "Snatch")])
    client.post(URL, data={"session_exercise_id": "1", **_sets(("100", "1", "made"))})
    conn.log["id"] = 11                                                    # entry 50 belongs to log 10
    found = conn.fetchrow

    async def scoped(sql, *args):
        return None if "FROM training_log_exercises" in sql and args[1] != 10 else await found(sql, *args)
    conn.fetchrow = scoped
    assert client.post("/log/11/exercise/50", data=_sets(("50", "1", "missed"))).status_code == 404
    assert conn.entries[0]["sets"][0]["weight_kg"] == 100


# ── FEAT-9: max attempts, attempt by attempt ─────────────────────────────────

def test_max_attempts_start_unloaded(page):
    client, _ = page(_max_day())
    html = client.get("/log/1").text
    assert html.count("data-set-row=") == 6 and 'name="needs_load"' in html
    assert re.search(r'id="ex-1-set_1_weight"[^>]*value=""', html) and re.search(r'id="ex-1-set_1_reps"[^>]*value="1"', html)


@pytest.mark.parametrize("attempts, weight, promoted", [
    ([("100", "1", "made"), ("104", "1", "made"), ("108", "1", "missed", "", "forward"), ("", "1", "")], 104, [(104, TODAY)]),
    ([("104", "1", "missed"), ("104", "1", "missed")], 104, []),            # nothing made, nothing promoted
    ([("98", "1", "made"), ("104", "1", "missed")], 98, []),                # the made one is no PR
    ([("100", "1", "made"), ("220", "1", "made")], 220, []),                # BUG-49 holds
])
def test_only_the_top_made_attempt_is_promoted(page, attempts, weight, promoted):
    client, conn = page(_max_day(), current_max=Decimal("100.0"))
    client.post(URL, data={"session_exercise_id": "1", "needs_load": "1", **_sets(*attempts)})
    assert conn.entries[0]["weight_kg"] == weight and conn.maxes_written == promoted


# ── FEAT-16: a video link ────────────────────────────────────────────────────

def test_a_video_link_is_stored_and_shown_as_a_plain_link(page):
    client, conn = page([_exercise(1, "Snatch")])
    url = "https://example.com/v?a=1&b=2"
    base = {"sets_completed": "4", "reps_per_set": "2,2,2,2", "weight_kg": "100"}
    r = client.post(URL, data={"session_exercise_id": "1", **base, "video_url": f" {url} "})
    assert conn.entries[0]["video_url"] == url
    link = re.search(r'<a href="https://example.com[^>]*>', r.text)
    assert link and 'rel="noopener noreferrer"' in link[0] and "a=1&amp;b=2" in link[0]
    client.post("/log/10/exercise/50", data=base)                          # an older tab doesn't know the field
    assert conn.entries[0]["video_url"] == url
    client.post("/log/10/exercise/50", data={**base, "video_url": ""})
    assert conn.entries[0]["video_url"] is None


@pytest.mark.parametrize("url", [
    "javascript:alert(1)", "data:text/html,x", "//example.com/v", "example.com/v", "https://", "https://a b.com/",
    "https://youtube.com@evil.example/", "https://evil.example\\@youtube.com/", "https://[bad/", "https://e.com/" + "x" * 500])
def test_a_link_that_is_no_web_address_is_refused(page, url):
    client, conn = page([_exercise(1, "Snatch")])
    r = client.post(URL, data={"session_exercise_id": "1", "sets_completed": "1", "video_url": url},
                    headers={"HX-Request": "true"})
    assert r.status_code == 422 and "video link" in r.text and not conn.entries


# ── the CSP and the swap contract ────────────────────────────────────────────

def test_the_live_regions_sit_outside_everything_swapped(page):
    client, _ = page([_exercise(1, "Snatch")])
    html = client.get("/log/1").text
    bar = html.index('id="log-status" role="status"')
    assert bar > html.index('id="finish-session"') > html.index('id="exercise-log-area"')
    assert "sticky bottom-0" in html
    for banned in ("hx-on", "js:", 'hx-vals="javascript'):
        assert banned not in html, banned
