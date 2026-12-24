# tests/test_set_log.py
"""Per-set logging away from the log page (FEAT-9): the miss vocabulary against
its migration, what each lift offers, the derivations, history and the CSV."""

import csv
import io
import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from tests.test_web_routers import _make_session_cookie
from web import set_log
from web.app import app
from web.queries.history import compute_history_summary
from web.set_log import LoggedSet

from shared.schema_enums import MISS_TYPES

MIGRATION = Path(__file__).parent.parent / "migrations" / "versions" / "0029_training_log_sets.py"


def test_the_miss_types_mirror_the_migration():
    block = re.search(r"CREATE TYPE miss_type AS ENUM \((.*?)\)", MIGRATION.read_text(encoding="utf-8"), re.S)
    assert block and tuple(re.findall(r"'([a-z_]+)'", block.group(1))) == MISS_TYPES
    assert set(set_log.MISS_TYPE_LABELS) == set(MISS_TYPES)
    offered = [t for types in set_log.MISS_TYPES_BY_LIFT.values() for t in types]
    assert set(offered) == set(MISS_TYPES)                                 # every value can be picked somewhere


@pytest.mark.parametrize("name, lift", [
    ("Snatch", "snatch"), ("Hang Power Snatch (above knee)", "snatch"), ("Power Clean", "clean"),
    ("Clean & Jerk", "clean_and_jerk"), ("Clean + Front Squat + Jerk", "clean_and_jerk"), ("Push Jerk", "jerk"),
    ("Snatch Pull + Snatch", "snatch"), ("Snatch + Overhead Squat", "snatch"), ("Back Squat + Jerk", "jerk"),
    ("Snatch Pull", None), ("Clean Deadlift", None), ("Jerk Dip", None), ("Back Squat", None), ("Plank", None), (None, None)])
def test_miss_types_go_by_the_lift(name, lift):
    assert set_log.miss_lift(name) == lift
    assert bool(set_log.miss_options(name)) is (lift is not None)


def test_a_miss_type_the_lift_does_not_offer_is_not_stored():
    form = {"by_set": "1", "set_1_weight": "100", "set_1_reps": "1", "set_1_result": "missed", "set_1_miss": "behind"}
    assert set_log.entered_sets(form, "Snatch") == [LoggedSet(100, 1, 0, "behind")]
    assert set_log.entered_sets(form, "Clean") == [LoggedSet(100, 1, 0, None)]
    assert set_log.entered_sets({**form, "set_1_result": "made"}, "Snatch") == [LoggedSet(100, 1, 1, None)]


def test_derived_numbers():
    marked_miss_only = [LoggedSet(100, 2), LoggedSet(100, 2), LoggedSet(105, 2, 1), LoggedSet(110, 1, 0)]
    assert set_log.make_rate(marked_miss_only) == 5 / 7                    # not 1/3: the unmarked sets were made
    assert set_log.top_weight(marked_miss_only) == 105
    assert set_log.make_rate([LoggedSet(100, 2)]) is None
    missed = [LoggedSet(100, 1, 0), LoggedSet(102, 1, 0)]
    assert set_log.make_rate(missed) == 0 and set_log.top_weight(missed) == 102


def test_a_whole_entry_as_sets():
    sets = set_log.whole_entry_sets
    assert sets(3, [2], 80) == [LoggedSet(80, 2)] * 3                      # "2" for three sets
    assert sets(2, [3, 1], 80, Decimal("1.00")) == [LoggedSet(80, 3, 3), LoggedSet(80, 1, 1)]
    assert sets(2, [3, 3], 80, Decimal("0.50")) == [LoggedSet(80, 3)] * 2  # which were made isn't known
    assert sets(4, None, 80) == [] and sets(200, [5], 80) == []


ENTRY = {"log_date": date(2026, 12, 9), "program_name": "Block", "week_number": 1, "day_number": 1,
         "sets_completed": 2, "reps_per_set": [2, 1], "weight_kg": Decimal("100.0"), "prescribed_weight_kg": None,
         "weight_deviation_kg": None, "rpe": None, "rpe_deviation": None, "make_rate": Decimal("0.67"),
         "technical_notes": None, "video_url": "https://example.com/v",
         "sets": [{"weight_kg": 100, "reps": 2, "makes": 2, "miss_type": None},
                  {"weight_kg": 102.5, "reps": 1, "makes": 0, "miss_type": "no_pull_under"}]}


@pytest.fixture
def client():
    with TestClient(app) as c:
        c.cookies.set("session", _make_session_cookie({"athlete_id": 1, "athlete_name": "T"}))
        yield c


def test_history_shows_the_sets_and_the_video(client):
    rows = [{**ENTRY, "sets": set_log.stored_sets(ENTRY)}, {**ENTRY, "sets": [], "video_url": None}]
    with patch("web.routers.history.get_exercise_history", return_value=rows):
        html = client.get("/history?exercise=Snatch").text
    text = " ".join(re.sub(r"<[^>]+>", " ", html).split())
    assert "100 kg × 2 made" in text and "102.5 kg × 1 missed (didn&#39;t get under)" in text
    assert html.count('href="https://example.com/v" target="_blank" rel="noopener noreferrer"') == 1


def test_an_entry_missed_throughout_is_no_best():
    missed = {**ENTRY, "weight_kg": Decimal("110"), "make_rate": Decimal("0.00")}
    assert compute_history_summary([missed, ENTRY])["best_kg"] == 100
    assert compute_history_summary([missed])["best_kg"] is None


def test_the_csv_appends_the_sets_and_the_link(client):
    row = {**dict.fromkeys(("session_label", "session_rpe", "duration_min", "bodyweight_kg", "sleep_quality", "stress_level",
                            "session_notes", "exercise_rpe")), "exercise_name": "Snatch", **ENTRY}
    with patch("web.routers.export.get_full_training_log", return_value=[row]):
        header, line = csv.reader(io.StringIO(client.get("/export/log.csv").text))
    assert header[-3:] == ["technical_notes", "sets_detail", "video_url"]
    assert line[-2:] == ["100x2 made; 102.5x1 missed (Didn't get under)", "https://example.com/v"]
