# tests/test_coach_presets.py
"""FEAT-21: saved coach briefs — what one keeps, filling the Generate form from
it, and the routes that save, rename and delete it."""

import re
from datetime import date
from unittest.mock import AsyncMock, patch

import pytest
from tests.test_coach_web import ACTING, _client
from tests.test_web_routers import _full_athlete
from web.coach_presets import fill_form, load_constraints, storable

TODAY = date(2026, 12, 22)


def test_a_brief_never_keeps_injuries():
    assert storable({"injuries": ["knee"], "intensity_cap": 80}) == {"intensity_cap": 80}
    constraints, error = load_constraints({"injuries": ["knee"], "note": "n"})     # nor loads them
    assert error is None and constraints.injuries is None and constraints.note == "n"


@pytest.mark.parametrize("stored, says", [
    ({"intensity_cap": 60}, "between 65% and 100%"),                 # valid when it was saved, under the old minimum
    ({"phase": "deload"}, "Phase must be"),
    ({"sessions_per_week": "four"}, "can't be read"),
    ({"competition_date": "soon"}, "can't be read"),
    ({"tempo": "slow"}, "Unknown coach constraint"),
    ({"technical_faults": ["no_such_fault"]}, "Unknown technical faults: no_such_fault"),
])
def test_a_brief_that_no_longer_validates_says_why(stored, says):
    constraints, error = load_constraints(stored)
    assert constraints is None and says in error


def test_filling_puts_the_brief_over_the_profile():
    defaults = {"sessions_per_week": 5, "injuries": ["knee"], "technical_faults": ["x"], "competition_date": None}
    constraints, _ = load_constraints({"sessions_per_week": 3, "technical_faults": [], "competition_date": "2027-02-01",
                                       "note": "light"})
    filled, notice = fill_form(defaults, constraints, TODAY)
    assert filled == {"sessions_per_week": 3, "injuries": ["knee"], "technical_faults": [],
                      "competition_date": date(2027, 2, 1), "note": "light"} and notice is None
    filled, notice = fill_form(defaults, constraints, date(2027, 3, 1))
    assert filled["competition_date"] is None and "has passed" in notice


# ── The Generate page ────────────────────────────────────────────────────────

PRESETS = [{"id": 5, "name": "Return <to> training", "constraints": {
                "phase": "general_prep", "intensity_cap": 75, "sessions_per_week": 3, "note": "No singles"}},
           {"id": 6, "name": "Old", "constraints": {"intensity_cap": 60}}]


@pytest.fixture
def generate_page():
    with patch("web.queries.coach.is_linked", new=AsyncMock(return_value=True)), \
         patch("web.queries.coach.list_presets", new=AsyncMock(return_value=PRESETS)) as listed, \
         patch("web.queries.program.get_all_programs", new=AsyncMock(return_value=[])), \
         patch("web.queries.program.get_macrocycle_view", new=AsyncMock(return_value=None)), \
         patch("web.queries.program.generation_stats", new=AsyncMock(return_value=None)), \
         patch("web.queries.profile.get_athlete", new=AsyncMock(return_value=_full_athlete())), \
         patch("web.queries.profile.get_active_goal", new=AsyncMock(return_value=None)), \
         patch("web.routers.generate.async_fetch_all", new=AsyncMock(return_value=[])), \
         patch("web.jobs.get_inflight_job_id", new=AsyncMock(return_value=None)):
        def get(preset_id=None):
            r = _client(ACTING).get("/generate" + (f"?preset_id={preset_id}" if preset_id is not None else ""))
            assert r.status_code == 200
            return r.text
        get.listed = listed
        yield get


def _cap(html):
    return re.search(r'name="coach_intensity_cap".*?value="([^"]*)"', html, re.S).group(1)


def test_choosing_a_brief_fills_the_form(generate_page):
    html = generate_page(5)
    assert _cap(html) == "75" and '<option value="general_prep" selected>' in html and ">No singles</textarea>" in html
    assert '<option value="5" selected>Return &lt;to&gt; training</option>' in html and "Filled in from" in html
    assert generate_page.listed.await_args.args[1] == 1           # the login's briefs, while coaching athlete 7


@pytest.mark.parametrize("preset_id, says", [(6, "between 65% and 100%"), (99, "no longer exists"), ("x'", "no longer exists")])
def test_an_unusable_brief_fills_nothing_and_says_why(generate_page, preset_id, says):
    html = generate_page(preset_id)
    assert says in html and _cap(html) == ""
    assert " selected" not in re.search(r'<select name="preset_id".*?</select>', html, re.S).group(0)


def test_no_brief_leaves_the_profile_values(generate_page):
    for html in (generate_page(), generate_page("")):
        assert _cap(html) == "" and "Filled in from" not in html and 'role="alert" data-announce' not in html


def test_the_name_box_is_outside_the_generate_form(generate_page):
    """Enter in it must not submit the form, which starts a paid generation."""
    box = re.search(r'<input[^>]*name="preset_name"[^>]*>', generate_page()).group(0)
    assert 'form=""' in box


# ── Save, rename, delete ─────────────────────────────────────────────────────

def _save(form, saved: int | None = 9):
    with patch("web.queries.coach.is_linked", new=AsyncMock(return_value=True)), \
         patch("web.queries.profile.get_athlete", new=AsyncMock(return_value=_full_athlete())), \
         patch("web.queries.profile.get_active_goal", new=AsyncMock(return_value=None)), \
         patch("web.queries.coach.save_preset", new=AsyncMock(return_value=saved)) as save, \
         patch("web.queries.coach.list_presets", new=AsyncMock(return_value=[{"id": 9, "name": "A", "constraints": {}}])):
        r = _client(ACTING).post("/coach/presets", data=form)
    return r, save


def _unchanged(**changes):
    """The form as the profile fills it, with `changes`."""
    from web.coach_form import profile_defaults
    d = profile_defaults(_full_athlete(), None)
    return {"form_athlete_id": "7", "preset_name": "A", "coach_sessions_per_week": str(d["sessions_per_week"]),
            "coach_lift_emphasis": d["lift_emphasis"], "coach_strength_limiters": d["strength_limiters"],
            "coach_technical_faults": d["technical_faults"], "coach_injuries": ", ".join(d["injuries"]),
            "coach_avoid_exercises": ", ".join(d["avoid_exercises"]), **changes}


def test_saving_stores_what_differs_on_the_login():
    r, save = _save(_unchanged(coach_intensity_cap="80", coach_injuries="left wrist", preset_id="4"))
    assert save.await_args.args[1:] == (1, "A", {"intensity_cap": 80}, 4)
    assert "Saved “A”. The injuries were left out." in r.text and '<option value="9" selected>' in r.text


@pytest.mark.parametrize("changes, says", [
    ({}, "Nothing to save"),
    ({"coach_injuries": "left wrist"}, "Nothing to save"),
    ({"preset_name": "  ", "coach_intensity_cap": "80"}, "Give the brief a name"),
    ({"coach_intensity_cap": "50"}, "between 65 and 100"),
])
def test_what_is_not_saved(changes, says):
    r, save = _save(_unchanged(**changes))
    assert r.status_code == 200 and says in r.text
    save.assert_not_awaited()


def test_a_taken_name_is_refused():
    r, _ = _save(_unchanged(coach_intensity_cap="80"), saved=None)
    assert "already have a brief called" in r.text


def test_a_form_for_another_athlete_saves_nothing():
    r, save = _save(_unchanged(coach_intensity_cap="80", form_athlete_id="1"))
    assert r.status_code == 409
    save.assert_not_awaited()


@pytest.mark.parametrize("name, result, where", [("B", "renamed", "msg=brief_renamed"), ("B", "taken", "error=brief_name_taken"),
                                                 ("B", "missing", "error=brief_missing"), (" ", None, "error=brief_name_required")])
def test_rename(name, result, where):
    with patch("web.queries.coach.rename_preset", new=AsyncMock(return_value=result)) as rename:
        r = _client({"athlete_id": 1}, follow=False).post("/coach/presets/rename", data={"preset_id": "5", "name": name})
    assert r.headers["location"] == f"/coach?{where}"
    if result:
        assert rename.await_args.args[1:] == (1, 5, "B")


def test_delete_is_scoped_to_the_login():
    with patch("web.queries.coach.is_linked", new=AsyncMock(return_value=True)), \
         patch("web.queries.coach.delete_preset", new=AsyncMock()) as delete:
        r = _client(ACTING, follow=False).post("/coach/presets/delete", data={"preset_id": "5"})
    assert r.headers["location"] == "/coach?msg=brief_deleted" and delete.await_args.args[1:] == (1, 5)


def test_the_coach_page_lists_briefs_and_marks_a_broken_one():
    with patch("web.queries.coach.list_coached_athletes", new=AsyncMock(return_value=[])), \
         patch("web.queries.coach.list_coaches", new=AsyncMock(return_value=[])), \
         patch("web.queries.coach.list_presets", new=AsyncMock(return_value=PRESETS)):
        html = _client({"athlete_id": 1}).get("/coach").text
    assert "Return &lt;to&gt; training" in html and "Phase:" in html and html.count("Can't be used any more") == 1
