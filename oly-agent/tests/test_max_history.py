# tests/test_max_history.py
"""FEAT-12 / FEAT-13: the max history every max write feeds, the PR timeline and
its projection, the sparklines, and logging a meet. No DB: SQL runs against
Postgres in test_web_sql.py."""

import asyncio
import json
import re
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from tests.factories import FakeConn, web_client
from web.queries import competition as cq
from web.queries import max_history as mh
from web.queries import program as pq

from shared.constants import PROJECTION_MAX_AGE_DAYS, PROJECTION_MIN_POINTS, PROJECTION_MIN_SPAN_DAYS
from shared.schema_enums import MAX_SOURCES

TODAY = date(2026, 6, 1)


def _run(coro):
    return asyncio.run(coro)


def _row(name, kg, day, source="manual"):
    return {"exercise_name": name, "weight_kg": Decimal(str(kg)), "set_on": day, "source": source}


def _result(**kw):
    """A stored meet: 70 ✓ 73 ✗ 73 ✓ / 90 ✓ 94 ✗ –, total 163."""
    row = {"id": 4, "meet_date": date(2026, 5, 30), "name": "Spring Open", "bodyweight_kg": Decimal("80.4"),
           "weight_class": "81", "notes": None, "target_snatch_kg": Decimal(72), "target_cj_kg": Decimal(95),
           "target_total_kg": Decimal(167), "best_snatch_kg": Decimal(73), "best_cj_kg": Decimal(90),
           "total_kg": Decimal(163)}
    for lift, attempts in (("snatch", ((70, True), (73, False), (73, True))), ("cj", ((90, True), (94, False), (None, None)))):
        for n, (kg, made) in enumerate(attempts, 1):
            row[f"{lift}_{n}_kg"], row[f"{lift}_{n}_made"] = kg and Decimal(kg), made
    return {**row, **kw}


def test_sources_mirror_the_migration():
    source = (Path(__file__).parents[1] / "migrations/versions/0033_max_history_meets.py").read_text(encoding="utf-8")
    assert MAX_SOURCES == tuple(re.findall(r"'(\w+)'", re.search(r"source IN \((.*?)\)", source).group(1)))


# ── Feeding the history ──────────────────────────────────────────────────────

@pytest.mark.parametrize("source", ["manual", "meet"])
def test_every_max_write_appends_to_the_history_on_the_same_connection(source):
    conn = FakeConn((r"FROM exercises", [{"id": 11, "name": "Snatch"}]))
    with patch.dict(pq._exercise_id_cache, clear=True):
        assert _run(pq.upsert_athlete_max(conn, 1, "Snatch", 80.0, TODAY, source=source)) == (True, None)
    [(_, args)] = conn.sent(r"INSERT INTO athlete_max_history")
    assert args == (1, 11, TODAY, source, 80.0)


def test_setup_and_the_log_page_feed_the_history_too():
    from web.queries import log_session, setup
    conn = FakeConn((r"FROM exercises", [{"id": 11, "name": "Snatch"}]))
    _run(setup.create_maxes(conn, 1, [("Snatch", 80.0), ("Nope", 1.0)], TODAY))
    assert [a[3] for _, a in conn.sent(r"INSERT INTO athlete_max_history")] == ["manual"]
    conn = FakeConn((r"FROM session_exercises", [{"exercise_id": 11, "is_max_attempt": True, "exercise_name": "Snatch",
                                                  "absolute_weight_kg": Decimal(80)}]))
    assert _run(log_session.maybe_promote_max(conn, 1, 5, 82.0, TODAY)).promoted
    assert [a[3] for _, a in conn.sent(r"INSERT INTO athlete_max_history")] == ["max_test"]


# ── Records and totals ───────────────────────────────────────────────────────

def test_records_skip_the_first_value_estimates_and_lower_maxes():
    rows = [_row("Snatch", 70, date(2026, 1, 1)), _row("Snatch", 90, date(2026, 1, 5), "estimated"),
            _row("Snatch", 68, date(2026, 2, 1)), _row("Snatch", 72.5, date(2026, 3, 1), "meet"),
            _row("Back Squat", 120, date(2026, 3, 2)), _row("Snatch", 74, date(2026, 4, 1))]
    assert mh.personal_records(rows) == [
        {"date": date(2026, 4, 1), "lift": "Snatch", "kg": 74.0, "delta": 1.5, "meet": False},
        {"date": date(2026, 3, 1), "lift": "Snatch", "kg": 72.5, "delta": 2.5, "meet": True}]


def test_a_total_needs_both_lifts_and_carries_the_other_forward():
    d = [date(2026, 1, n) for n in range(1, 5)]
    rows = [_row("Snatch", 70, d[0]), _row("Clean & Jerk", 90, d[1]), _row("Back Squat", 150, d[2]),
            _row("Snatch", 72, d[3])]
    assert mh.total_points(rows) == [(d[1], 160.0), (d[3], 162.0)]


def test_goal_total_falls_back_to_the_two_lifts():
    assert mh.goal_total(None) is None
    assert mh.goal_total({"target_snatch_kg": 80}) is None
    assert mh.goal_total({"target_snatch_kg": Decimal(80), "target_cj_kg": 100, "target_total_kg": None}) == 180.0
    assert mh.goal_total({"target_snatch_kg": 80, "target_cj_kg": 100, "target_total_kg": 185}) == 185.0


# ── The projection ───────────────────────────────────────────────────────────

def _climb(*kgs, every=30, last=TODAY):
    return [(last - timedelta(days=every * (len(kgs) - 1 - i)), float(kg)) for i, kg in enumerate(kgs)]


def test_projection_gives_a_date_inside_its_range():
    p = mh.project_total(_climb(160, 163, 165, 168, 170), 175.0, TODAY)
    assert TODAY < p["date"] and p["early"] < p["date"] < p["late"]
    assert 2.0 < p["per_month"] < 3.0 and p["points"] == 5
    assert abs((p["date"] - TODAY).days - 60) < 10                     # 5 kg at 2.5 kg a month
    assert all(q["low"] < q["y"] < q["high"] for q in p["line"])
    assert p["line"][-1]["low"] >= 175.0 - 0.1                          # drawn as far as the late end


@pytest.mark.parametrize(("points", "target"), [
    (_climb(160, 163, 166), 175),                                      # too few
    (_climb(160, 162, 164, 166, every=20), 175),                       # too short: 60 days
    (_climb(160, 163, 165, 168, last=TODAY - timedelta(days=PROJECTION_MAX_AGE_DAYS + 1)), 175),   # stale
    (_climb(170, 168, 166, 165), 175),                                 # falling
    (_climb(166, 166, 166, 166), 175),                                 # flat
    (_climb(160, 163, 165, 168), 168),                                 # already lifted
    (_climb(160, 163, 165, 168), 400),                                 # years away
    (_climb(160, 170, 158, 166), 175),                                 # too noisy for a late end
    (_climb(160, 163, 165, 168), None),                                # no goal
    ([], 175),
])
def test_no_projection_rather_than_a_misleading_one(points, target):
    assert mh.project_total(points, target, TODAY) is None


def test_the_documented_minimums():
    assert (PROJECTION_MIN_POINTS, PROJECTION_MIN_SPAN_DAYS) == (4, 84)


# ── Sparklines ───────────────────────────────────────────────────────────────

def test_sparklines_need_two_days_and_stay_inside_the_box():
    d = date(2026, 1, 1)
    rows = [_row("Snatch", 70, d), _row("Snatch", 75, d + timedelta(days=10)), _row("Snatch", 73, d + timedelta(days=20)),
            _row("Clean & Jerk", 90, d), _row("Back Squat", 150, d), _row("Back Squat", 150, d + timedelta(days=9)),
            _row("Front Squat", 110, d, "estimated"), _row("Front Squat", 120, d + timedelta(days=9))]
    lines = mh.build_sparklines(rows)
    assert [s["name"] for s in lines] == ["Snatch", "Back Squat"]
    assert (lines[0]["last_kg"], lines[0]["delta"], lines[1]["delta"]) == (73.0, 3.0, 0.0)
    for s in lines:
        for x, y in (map(float, p.split(",")) for p in s["points"].split()):
            assert 0 <= x <= s["width"] and 0 <= y <= s["height"]


# ── The meet form ────────────────────────────────────────────────────────────

FORM = {"name": "Spring Open", "meet_date": "2026-05-30", "unit": "kg", "bodyweight": "80.4", "weight_class": "81",
        "snatch_1_kg": "70", "snatch_1_result": "made", "snatch_2_kg": "73", "snatch_2_result": "missed",
        "snatch_3_kg": "73", "snatch_3_result": "made", "cj_1_kg": "90", "cj_1_result": "made",
        "cj_2_kg": "94", "cj_2_result": "missed", "cj_3_kg": "", "cj_3_result": "made"}


def test_a_meet_parses_with_a_repeated_miss_and_a_skipped_attempt():
    data, errors = cq.parse_meet_form(FORM, TODAY)
    assert errors == {}
    assert (data["snatch_3_kg"], data["snatch_3_made"], data["cj_3_kg"], data["cj_3_made"]) == (73.0, True, None, None)
    assert (cq.best_made(data, "snatch"), cq.best_made(data, "cj")) == (73.0, 90.0)
    assert set(cq._COLUMNS) - set(data) == {"target_snatch_kg", "target_cj_kg", "target_total_kg"}


def test_pounds_mean_the_whole_kilo_that_was_loaded():
    data, errors = cq.parse_meet_form({**FORM, "unit": "lb", "bodyweight": "177", "snatch_1_kg": "154", "snatch_2_kg": "161",
                                       "snatch_3_kg": "161", "cj_1_kg": "198", "cj_2_kg": "220"}, TODAY)
    assert errors == {}
    assert [data[f"{a}_kg"] for a in cq.ATTEMPTS] == [70.0, 73.0, 73.0, 90.0, 100.0, None]
    assert data["bodyweight_kg"] == 80.3


@pytest.mark.parametrize(("change", "field"), [
    ({"name": " "}, "name"), ({"meet_date": "2026-06-02"}, "meet_date"), ({"meet_date": "soon"}, "meet_date"),
    ({"bodyweight": "800"}, "bodyweight"), ({"snatch_2_kg": "69"}, "snatch"),
    ({"snatch_2_result": "made"}, "snatch"),                           # the same weight again after making it
    ({"snatch_3_kg": "72"}, "snatch"), ({"cj_1_kg": "900"}, "cj"), ({"cj_1_kg": "nan"}, "cj"),
    ({f"{a}_kg": "" for a in cq.ATTEMPTS}, "snatch"),
])
def test_a_meet_form_mistake_names_its_field(change, field):
    assert list(cq.parse_meet_form({**FORM, **change}, TODAY)[1]) == [field]


def test_targets_are_copied_only_from_a_goal_for_that_meet():
    goal = {"competition_date": date(2026, 5, 30), "target_snatch_kg": 72, "target_cj_kg": 95, "target_total_kg": None}
    assert cq.goal_targets(goal, date(2026, 5, 30)) == {"target_snatch_kg": 72, "target_cj_kg": 95, "target_total_kg": 167.0}
    for g in (goal, None):
        assert set(cq.goal_targets(g, date(2026, 5, 1)).values()) == {None}


# ── What a meet does to the maxes ────────────────────────────────────────────

def _apply(kg, stored=None, set_on=date(2026, 3, 1), best_by_then=None):
    data = {**{f"{a}_{p}": None for a in cq.ATTEMPTS for p in ("kg", "made")}, "meet_date": date(2026, 5, 30),
            "snatch_1_kg": kg, "snatch_1_made": True, "cj_1_kg": 100.0, "cj_1_made": False}
    current = [{"exercise_id": 11, "weight_kg": Decimal(stored), "date_achieved": set_on,
                "best_by_then": best_by_then}] if stored else []
    conn = FakeConn((r"best_by_then", current), (r"SELECT weight_kg FROM athlete_maxes", current),
                    (r"FROM exercises", [{"id": 11, "name": "Snatch"}]))
    with patch.dict(pq._exercise_id_cache, clear=True):
        [out] = _run(cq.apply_to_maxes(conn, 1, data))                 # the bombed-out clean & jerk isn't listed
    return out["outcome"], len(conn.sent(r"INSERT INTO athlete_maxes")), \
        [a[3] for _, a in conn.sent(r"INSERT INTO athlete_max_history")]


def test_a_meet_raises_a_max_and_never_lowers_one():
    assert _apply(73.0, "70") == ("pr", 1, ["meet"])
    assert _apply(73.0) == ("first", 1, ["meet"])
    assert _apply(70.0, "70") == _apply(65.0, "70") == ("kept", 0, [])


def test_a_meet_from_before_the_current_max_only_joins_the_history():
    later = date(2026, 5, 31)
    assert _apply(73.0, "70", later) == ("older", 0, ["meet"])
    assert _apply(65.0, "70", later) == ("kept", 0, ["meet"])
    assert _apply(65.0, "70", later, best_by_then=Decimal(66)) == ("kept", 0, [])     # wasn't a max then either


def test_an_implausible_jump_changes_nothing():
    assert _apply(170.0, "70") == ("implausible", 0, [])


# ── The pages ────────────────────────────────────────────────────────────────

@pytest.fixture
def client():
    from web.deps import limiter
    was, limiter.enabled = limiter.enabled, False
    with patch("web.queries.dashboard.get_athlete_timezone", new=AsyncMock(return_value="UTC")), \
         patch("web.queries.program.get_athlete_maxes", new=AsyncMock(return_value=[])), \
         patch("web.queries.profile.get_active_goal", new=AsyncMock(return_value=None)):
        yield web_client({"athlete_id": 1, "athlete_name": "T"})
    limiter.enabled = was


def _words(html):
    return " ".join(re.sub(r"<[^>]+>", " ", html).split())


def test_logging_a_meet_shows_the_pr_and_the_result_against_the_goal(client):
    outcomes = [{"lift": "Snatch", "kg": 73.0, "prev_kg": 70.0, "outcome": "pr"},
                {"lift": "Clean & Jerk", "kg": 99.0, "prev_kg": 101.0, "outcome": "older"}]
    with patch.object(cq, "save_result", new=AsyncMock(return_value=4)) as save, \
         patch.object(cq, "apply_to_maxes", new=AsyncMock(return_value=outcomes)), \
         patch.object(cq, "list_results", new=AsyncMock(return_value=[_result()])):
        r = client.post("/competition/results", data=FORM)
    assert r.status_code == 200 and save.await_args.args[1] == 1
    text = _words(r.text)
    assert "New PR — Snatch: 73 kg" in text and "+3 kg from previous best (70 kg)" in text
    assert "(101 kg) was set after this meet, so it stays" in text
    assert "goal 72 kg · reached" in text and "goal 95 kg · −5 kg" in text and "163 kg goal 167 kg · −4 kg" in text
    assert "Spring Open" in text and r.text.count('name="form_athlete_id"') == 1


def test_a_bombed_out_lift_has_no_total(client):
    row = _result(best_cj_kg=None, total_kg=None, cj_1_made=False)
    with patch.object(cq, "list_results", new=AsyncMock(return_value=[row])):
        text = _words(client.get("/competition").text)
    assert "no total goal 167 kg · missed" in text


def test_a_rejected_meet_keeps_what_was_typed_and_writes_nothing(client):
    with patch.object(cq, "save_result", new=AsyncMock()) as save, patch.object(cq, "apply_to_maxes", new=AsyncMock()) as apply:
        r = client.post("/competition/results", data={**FORM, "snatch_2_kg": "69"})
        assert not save.called and "Snatch attempt 2 has to be heavier" in r.text and 'id="snatch-error"' in r.text
        assert 'value="69"' in r.text and 'value="Spring Open"' in r.text and "Nothing was saved" in r.text
        save.return_value = None                                       # the date already has a meet
        r = client.post("/competition/results", data=FORM)
    assert "already logged a meet on this date" in r.text and not apply.called


def test_removing_a_meet_is_limited_to_the_athletes_own(client):
    conn = FakeConn((r"DELETE FROM competition_results", [{"meet_date": date(2026, 5, 30)}]))
    assert _run(cq.delete_result(conn, 1, 4)) is True
    [(_, args)] = conn.sent(r"DELETE FROM athlete_max_history")
    assert args == (1, date(2026, 5, 30)) and conn.sent(r"DELETE FROM competition_results")[0][1] == (4, 1)
    assert _run(cq.delete_result(FakeConn(), 1, 4)) is False
    with patch.object(cq, "delete_result", new=AsyncMock(return_value=False)):
        assert client.post("/competition/results/4/delete").status_code == 404
    with patch.object(cq, "delete_result", new=AsyncMock(return_value=True)):
        assert "Result removed" in client.post("/competition/results/4/delete").text


def test_the_form_starts_on_the_goals_meet_once_it_is_due(client):
    goal = {"competition_date": date(2020, 1, 4), "competition_name": "Old Open", "target_snatch_kg": None,
            "target_cj_kg": None, "target_total_kg": None}
    with patch("web.queries.profile.get_active_goal", new=AsyncMock(return_value=goal)):
        assert 'value="2020-01-04"' in client.get("/competition").text
        with patch.object(cq, "list_results", new=AsyncMock(return_value=[_result(meet_date=date(2020, 1, 4))])):
            assert 'value="2020-01-04"' not in client.get("/competition").text


def _history(client, rows, results=(), goal=None):
    timeline = mh.build_timeline(rows, list(results), goal, TODAY)
    with patch.object(mh, "load_timeline", new=AsyncMock(return_value=timeline)), \
         patch("web.routers.history.list_logged_exercises", new=AsyncMock(return_value=[])):
        r = client.get("/history")
    assert r.status_code == 200
    return r.text


def test_the_timeline_draws_records_meets_and_the_projection(client):
    rows = [_row("Clean & Jerk", 90, date(2026, 1, 1))]
    rows += [_row("Snatch", kg, day) for day, kg in _climb(70, 72, 75, 78, 80)]
    goal = {"target_snatch_kg": 85, "target_cj_kg": 90}
    html = _history(client, rows, [_result(name="</script><b>x")], goal)
    data = json.loads(re.search(r'id="max-timeline-data">(.*?)</script>', html, re.S).group(1))
    assert [p["y"] for p in data["lifts"][0]["points"]] == [70.0, 72.0, 75.0, 78.0, 80.0]
    assert [(m["lift"], m["y"]) for m in data["meets"]] == [("Snatch", 73.0), ("Clean & Jerk", 90.0)]
    assert data["target"] == 175.0 and data["line"]
    text = _words(html)
    assert "On course for a 175 kg total" in text and "not a promise" in text and 'id="total-chart"' in html
    assert "1 Jun 2026 Snatch 80 kg +2 kg" in text


def test_the_timeline_below_its_minimums_says_less(client):
    assert "Maxes over time" not in _history(client, [])
    html = _history(client, [_row("Snatch", 70, date(2026, 1, 1))], goal={"target_total_kg": 200})
    assert "starts with your second" in html and "<canvas" not in html and "On course" not in html


def test_the_dashboard_strip_is_text_with_a_hidden_drawing(client):
    d = date(2026, 1, 1)
    lines = mh.build_sparklines([_row("Snatch", 70, d), _row("Snatch", 75, d + timedelta(days=40))])
    with patch.object(mh, "load_sparklines", new=AsyncMock(return_value=lines)), \
         patch("web.queries.dashboard.get_active_program", new=AsyncMock(return_value=None)), \
         patch("web.queries.dashboard.get_goal_progress", new=AsyncMock(return_value=None)), \
         patch("web.queries.dashboard.get_lift_ratios", new=AsyncMock(return_value=[])):
        html = client.get("/").text
        assert "+5 kg since 1 Jan 2026" in _words(html) and "<polyline" in html and "chart.umd" not in html
        with patch.object(pq, "delete_athlete_max", new=AsyncMock()):
            swapped = client.post("/program/maxes/delete", data={"exercise_name": "Snatch"}).text
    assert 'id="max-sparklines" hx-swap-oob="true"' in swapped
