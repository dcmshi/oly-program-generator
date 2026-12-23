# tests/test_plan_compare.py
"""FEAT-33 (preview and compare plans, free) and FEAT-29 (the emphasis hint)."""

import asyncio
from contextlib import ExitStack
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from models import AthleteContext
from tests.factories import web_client
from web import plan_compare as pc
from web.deps import limiter
from web.emphasis import suggest_emphasis
from web.plan_compare import PlanOptions
from web.queries.dashboard import get_lift_ratios

ATHLETE = {"id": 1, "name": "T", "level": "intermediate", "sessions_per_week": 4, "lift_emphasis": "balanced",
           "timezone": "UTC", "exercise_preferences": {"avoid": ["Good Morning"], "prefs": {"volume_table": "prilepin"}}}
DONE = {"id": 3, "phase": "accumulation", "duration_weeks": 4, "outcome_summary": {}}


def _ctx(**over):
    return AthleteContext(**{"athlete": ATHLETE, "level": "intermediate", "maxes": {"snatch": 100.0}, "active_goal": None,
                             "previous_program": DONE, "recent_logs": [], "technical_faults": [], "injuries": [],
                             "sessions_per_week": 4, "weeks_to_competition": None, **over})


@pytest.fixture(autouse=True)
def _no_rate_limit():
    was, limiter.enabled = limiter.enabled, False
    yield
    limiter.enabled = was


def _skeletons(*options, ctx=None):
    """`skeletons` with the real plan() and macrocycle; only the reads are faked."""
    conn = MagicMock()
    with patch("shared.db.get_connection", return_value=conn), patch("plan.fetch_all", return_value=[]), \
         patch("web.plan_compare.assess", return_value=ctx or _ctx()):
        return pc.skeletons("db", 1, list(options)), conn


# ── The skeletons ────────────────────────────────────────────────────────────

def test_the_plans_are_read_only_and_leave_nothing_open():
    _, conn = _skeletons(PlanOptions())
    conn.set_session.assert_called_once_with(readonly=True)
    assert conn.rollback.called and conn.close.called
    assert not conn.commit.called and not conn.cursor.called


def test_nothing_here_can_generate():
    """No job, no LLM client, no orchestrator: only worker.py may import that one."""
    web = Path(pc.__file__).parent
    for name in ("plan_compare.py", "routers/plan_compare.py", "emphasis.py"):
        text = (web / name).read_text(encoding="utf-8")
        for banned in ("import orchestrator", "from orchestrator", "shared.llm", "web.jobs", "import jobs", "INSERT", "UPDATE "):
            assert banned not in text, (name, banned)


def test_the_options_reach_the_plan():
    [auto, forced], _ = _skeletons(PlanOptions(), PlanOptions(
        weeks=4, volume_table="medvedev", coach={"phase": "realization", "sessions_per_week": 3, "intensity_cap": 80}))
    assert auto["facts"]["Phase"] == "Intensification" and auto["facts"]["Volume table"] == "Prilepin"
    assert (auto["facts"]["Days a week"], len(auto["days"])) == ("4", 4)
    assert forced["facts"]["Phase"] == "Realization" and forced["facts"]["Volume table"] == "Medvedyev"
    assert len(forced["weeks"]) == 4 and len(forced["days"]) == 3
    assert all(float(w["intensity"].split("–")[1].rstrip("%")) <= 80 for w in forced["weeks"])
    # every weekly number comes from the plan itself
    assert int(forced["facts"]["Competition-lift reps"]) == sum(int(w["reps"]) for w in forced["weeks"])
    assert ATHLETE["exercise_preferences"]["prefs"] == {"volume_table": "prilepin"}       # the profile row isn't edited


def test_a_macrocycle_shows_its_blocks_and_the_first_ones_weeks():
    meet = (date.today() + timedelta(weeks=16, days=3)).isoformat()
    [plan], _ = _skeletons(PlanOptions(macrocycle=True, coach={"competition_date": meet}))
    blocks = plan["facts"]["Macrocycle"].split(" → ")
    assert len(blocks) >= 3 and blocks[-1].startswith("Realization")
    assert blocks[0] == f"{plan['facts']['Phase']} {len(plan['weeks'])} wk"
    assert plan["facts"]["Weeks to the meet"] == "16" and "block 1" in plan["notes"][0]


def test_a_first_program_says_why_it_is_shorter_than_asked():
    [plan], _ = _skeletons(PlanOptions(weeks=8), ctx=_ctx(previous_program=None))
    assert len(plan["weeks"]) < 8 and "You asked for 8 weeks" in plan["notes"][0]


def test_one_impossible_option_set_does_not_lose_the_other():
    soon = (date.today() + timedelta(days=9)).isoformat()
    [bad, good], _ = _skeletons(PlanOptions(macrocycle=True, coach={"competition_date": soon}), PlanOptions())
    assert "too close for a macrocycle" in bad["error"] and good["weeks"]


# ── What differs ─────────────────────────────────────────────────────────────

def test_the_same_options_give_the_same_plan():
    (a, b), _ = _skeletons(PlanOptions(), PlanOptions())
    assert pc.compare(a, b)["same"]


def test_differences_are_named():
    (a, b), _ = _skeletons(PlanOptions(weeks=4), PlanOptions(weeks=5, coach={"intensity_cap": 75, "sessions_per_week": 3}))
    result = pc.compare(a, b)
    assert not result["same"]
    facts = {r["label"]: r["differs"] for r in result["facts"]}
    assert facts["Length"] and facts["Days a week"] and not facts["Volume table"]
    assert "intensity" in result["weeks"][0]["differs"]
    assert result["weeks"][4]["a"] is None and result["weeks"][4]["differs"] == ["only in plan B"]
    assert [(r["day"], r["b"], r["differs"]) for r in result["days"]][-1] == (4, None, True)


# ── The pages ────────────────────────────────────────────────────────────────

def _call(method, url, *, plans=None, goal=None, **kw):
    client = web_client({"athlete_id": 1, "athlete_name": "T"}, follow=False)
    with ExitStack() as stack:
        stack.enter_context(patch("web.queries.profile.get_athlete", new=AsyncMock(return_value=dict(ATHLETE))))
        stack.enter_context(patch("web.queries.profile.get_active_goal", new=AsyncMock(return_value=goal)))
        run = stack.enter_context(patch("web.routers.plan_compare.skeletons", return_value=plans))
        submit = stack.enter_context(patch("web.jobs.submit_generation", new=AsyncMock()))
        r = client.request(method, url, **kw)
        assert not submit.called
    return r, run


def test_the_compare_page_opens_on_the_profile_and_plans_nothing():
    meet = date.today() + timedelta(days=60)
    r, run = _call("GET", "/generate/compare", goal={"competition_date": meet})
    assert r.status_code == 200 and not run.called
    assert r.text.count(f'value="{meet.isoformat()}"') == 2 and "Comparison" not in r.text


def test_comparing_sends_both_option_sets_and_says_what_differs():
    plans, _ = _skeletons(PlanOptions(), PlanOptions(volume_table="medvedev", coach={"intensity_cap": 75}))
    r, run = _call("GET", "/generate/compare", plans=plans, params={
        "a_sessions": "4", "b_weeks": "5", "b_volume_table": "medvedev", "b_cap": "75%", "b_macrocycle": "on"})
    assert r.status_code == 200, r.text
    assert run.call_args.args[1:] == (1, [
        PlanOptions(coach={"sessions_per_week": 4}),
        PlanOptions(weeks=5, macrocycle=True, volume_table="medvedev", coach={"intensity_cap": 75})])
    assert "≠ differs" in r.text and "Medvedyev" in r.text and "intensity" in r.text
    assert 'name="b_weeks" id="b_weeks" min="2" max="8" step="1" placeholder="auto" value="5"' in " ".join(r.text.split())


@pytest.mark.parametrize(("params", "says"), [
    ({"a_weeks": "99"}, "Block length must be"), ({"b_sessions": "x"}, "Days a week must be"),
    ({"b_phase": "deload"}, "Unknown phase"), ({"a_meet": "2020-01-01"}, "in the past"), ({"a_meet": "soon"}, "YYYY-MM-DD"),
    ({"a_volume_table": "x"}, "Unknown volume table"), ({"a_cap": "20"}, "Intensity cap must be"),
    ({"b_phase": "realization", "b_macrocycle": "on"}, "Leave the phase on auto"),
])
def test_a_bad_option_is_explained_and_nothing_is_planned(params, says):
    r, run = _call("GET", "/generate/compare", params=params)
    assert r.status_code == 200 and says in r.text and not run.called


def test_a_plan_that_cannot_be_made_says_why_beside_its_side():
    (good,), _ = _skeletons(PlanOptions())
    r, _ = _call("GET", "/generate/compare", plans=[good, {"error": "too close <b>"}], params={"b_macrocycle": "on"})
    assert r.status_code == 200 and "too close &lt;b&gt;" in r.text and "Comparison" not in r.text


def test_the_preview_reads_the_generate_form():
    plans, _ = _skeletons(PlanOptions(weeks=4))
    r, run = _call("POST", "/generate/preview", plans=plans, data={
        "form_athlete_id": "1", "weeks": "4", "macrocycle_weeks": "12", "coach_mode": "on", "coach_intensity_cap": "80",
        "coach_sessions_per_week": "4", "coach_avoid_exercises": "Good Morning"})
    assert r.status_code == 200 and "not generated yet" in r.text
    assert run.call_args.args[2] == [PlanOptions(weeks=4, coach={"intensity_cap": 80})]     # only what was changed
    r, run = _call("POST", "/generate/preview", plans=plans, data={"weeks": "4", "coach_intensity_cap": "80"})
    assert run.call_args.args[2] == [PlanOptions(weeks=4)]                                  # constraints not ticked


def test_a_preview_refusal_is_a_200_htmx_can_show():
    r, run = _call("POST", "/generate/preview", data={"weeks": "1", "macrocycle": "on", "coach_mode": "on",
                                                      "coach_phase": "realization"})
    assert r.status_code == 200 and 'role="alert"' in r.text and not run.called
    assert "Block length" in r.text and "Leave the coach phase on auto" in r.text


# ── FEAT-29 ──────────────────────────────────────────────────────────────────

def _ratios(**kg):
    names = {"snatch": "Snatch", "cj": "Clean & Jerk", "bs": "Back Squat", "fs": "Front Squat", "clean": "Clean"}
    rows = [{"exercise_name": names[k], "weight_kg": v} for k, v in kg.items()]
    return asyncio.run(get_lift_ratios(None, 1, rows))


@pytest.mark.parametrize(("kg", "emphasis", "because"), [
    ({"snatch": 90, "cj": 125}, "snatch_biased", "Snatch / C&J"),                       # 0.72
    ({"snatch": 110, "cj": 125}, "cj_biased", "Snatch / C&J"),                          # 0.88
    ({"snatch": 95, "cj": 125}, None, None),                                            # 0.76: only just outside
    ({"snatch": 105, "cj": 125}, None, None),                                           # 0.84: only just outside
    ({"snatch": 102, "cj": 125, "fs": 165}, None, None),                                # squat ratios favour no lift
    ({"snatch": 102, "cj": 125, "bs": 180}, None, None),
    ({"snatch": 102, "cj": 125, "bs": 130}, None, None),                                # weak squat: a limiter, not a lift
    ({"snatch": 90, "cj": 125, "fs": 165}, "snatch_biased", "Snatch / C&J"),            # the lifts decide first
    ({}, None, None),
])
def test_the_suggestion_follows_the_dashboards_verdicts(kg, emphasis, because):
    s = suggest_emphasis(_ratios(**kg))
    assert (s and s["emphasis"], s and s["ratio"]["label"]) == (emphasis, because)


def _hint(ratios):
    client = web_client({"athlete_id": 1, "athlete_name": "T"}, follow=False)
    with patch("web.queries.dashboard.get_lift_ratios", new=AsyncMock(return_value=ratios)):
        return " ".join(client.get("/generate/emphasis-hint").text.split())


def test_the_hint_offers_the_field_and_says_where_the_ranges_come_from():
    text = _hint(_ratios(snatch=90, cj=125))
    assert 'data-emphasis="snatch_biased"' in text and "0.72" in text and "Snatch-biased" in text
    assert "Kono: " in text and "Roman: " in text and "Sources: Everett, Takano" in text
    assert "not taken from a cited source" not in text and "hx-" not in text   # it only fills in the form
    neutral = _hint(_ratios(snatch=102, cj=125))
    assert "don't point to one lift" in neutral and "data-emphasis" not in neutral
    assert "record your snatch" in _hint([])
