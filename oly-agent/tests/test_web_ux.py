# tests/test_web_ux.py
"""The shared UI pieces and the pages around the log flow: the component layer
(UX-62 / 63 / 66), the job pill (UX-21), the history index (UX-23), the
generate page's estimate and refusals (UX-32 / 36 / 50), the coach's switcher
(UX-35), setup (UX-34 / 44 / 45) and the glossary (UX-72)."""

import asyncio
import re
from contextlib import ExitStack
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from tests.test_web_routers import (
    _athlete_timezone_utc,  # noqa: F401  (the autouse fixture that answers the shared queries)
    _client,
    _generate_page_patches,
    _make_session_cookie,
    _program,
    _render_base,
    _setup_form,
)
from web.app import app
from web.queries.program import generation_stats  # bound here: the shared fixture patches the module's

_WEB = Path(__file__).parent.parent / "web"
_TEMPLATES = {p.relative_to(_WEB / "templates").as_posix(): p.read_text(encoding="utf-8")
              for p in (_WEB / "templates").rglob("*.html")}


# ── The component layer ──────────────────────────────────────────────────────

def test_component_classes_are_in_the_compiled_css():
    css = (_WEB / "static" / "tailwind.css").read_text(encoding="utf-8")
    for cls in ("btn-primary", "btn-secondary", "btn-danger", "btn-warn", "btn-sm", "link", "field", "field-label"):
        assert re.search(rf"\.{cls}[{{,]", css), cls
    assert "prefers-reduced-motion" in css                              # UX-57


def test_templates_use_the_components_not_copies_of_them():
    for name, text in _TEMPLATES.items():
        if name == "share_page.html":
            continue
        assert "focus:ring-navy" not in text and "bg-white" not in text, name
        assert not re.search(r'class="[^"]*\bbg-navy\b[^"]*\bhover:bg-navy-700\b', text), name
        assert "h1 class=\"text-xl" not in text, name                    # UX-62: one h1 size
    assert [n for n, t in _TEMPLATES.items() if 'fill="#FBBF24"' in t] == ["partials/logo.html"]


def test_post_forms_submit_once():
    """UX-46: every full page carries the guard (login and setup don't extend base)."""
    for name in ("base.html", "login.html", "setup.html"):
        assert "partials/submit_guard.html" in _TEMPLATES[name], name


def test_errors_stay_until_dismissed():
    """UX-57: the error toast had an 8-second timer."""
    toast = _TEMPLATES["base.html"].split('id="htmx-error-toast"')[1].split("partials/submit_guard")[0]
    assert "setTimeout" not in toast


# ── Nav ──────────────────────────────────────────────────────────────────────

def test_nav_reaches_history_the_profile_and_the_orphan_pages():
    html = _render_base({"athlete_id": 1})                               # no athlete_name in the session
    assert html.count('href="/profile"') == 2 and html.count('href="/history"') == 2
    for href in ("/competition", "/import", "/labels"):
        assert f'href="{href}"' in html, href
    assert 'hx-get="/generate/pill"' in html
    anonymous = _render_base({})
    assert "/generate/pill" not in anonymous and 'href="/labels"' not in anonymous


def _pill(job, job_id="j1", progress=None):
    with patch("web.jobs.get_inflight_job_id", return_value=job_id), \
         patch("web.jobs.get_job_status", return_value=job), \
         patch("web.jobs.get_progress", return_value=progress), \
         patch("web.queries.program.get_program_head", return_value=_program(status="draft", id=9)):
        return _client.get("/generate/pill")


def test_pill_polls_only_while_a_job_runs():
    none = _pill(None, job_id=None)
    assert none.status_code == 204 and not none.content                  # htmx swaps nothing: no poll
    running = {"status": "running", "program_id": None, "error": None, "duration_seconds": None}
    r = _pill(running, progress={"program_id": 9, "saved": 9, "planned": 24, "spent": 0.1})
    assert "Generating 9/24" in r.text and 'hx-get="/generate/status/j1?pill=1"' in r.text
    done = _pill({"status": "done", "program_id": 9, "error": None, "duration_seconds": 5})
    assert "Program ready" in done.text and 'href="/program/9"' in done.text and "hx-get" not in done.text
    regen = _pill({**running, "regen": {"program_id": 4, "week": 1, "day": 2}})
    assert "Regenerating" in regen.text and 'href="/program/4"' in regen.text


def test_the_status_route_answers_with_the_pill_when_asked():
    with patch("web.jobs.get_job_status", return_value={"status": "failed", "error": "Job not found"}):
        r = _client.get("/generate/status/j1?pill=1")
    assert 'id="job-pill"' in r.text and "Generation failed" in r.text and "gen-status" not in r.text


def test_coach_switcher_lists_the_other_athletes():
    coach = TestClient(app)
    coach.cookies.set("session", _make_session_cookie(
        {"athlete_id": 1, "athlete_name": "Paul", "acting_athlete_id": 7, "acting_athlete_name": "Sam"}))
    athletes = [{"id": 7, "name": "Sam"}, {"id": 8, "name": "Alex <b>"}]
    with patch("web.queries.coach.list_coached_athletes", return_value=athletes):
        r = coach.get("/coach/switcher")
    assert '<option value="7" selected>Sam</option>' in r.text and "Alex &lt;b&gt;" in r.text
    assert 'action="/coach/switch"' in r.text
    with patch("web.queries.coach.list_coached_athletes", return_value=athletes[:1]):
        assert coach.get("/coach/switcher").status_code == 204


# ── History ──────────────────────────────────────────────────────────────────

def test_history_without_an_exercise_is_the_index():
    rows = [{"exercise_name": "Clean & Jerk", "entries": 12, "last_date": date(2026, 12, 1), "best_kg": Decimal("102.5")},
            {"exercise_name": "Plank", "entries": 1, "last_date": date(2026, 11, 1), "best_kg": None}]
    with patch("web.routers.history.list_logged_exercises", return_value=rows):
        text = _client.get("/history").text
    assert "/history?exercise=Clean+%26+Jerk&amp;back=/history" in text
    assert "102.5 kg" in text and "1 Dec 2026" in text
    with patch("web.routers.history.list_logged_exercises", return_value=[]):
        assert "Nothing logged yet" in _client.get("/history").text


def _entry(day, kg):
    return {"log_date": date(2026, 12, day), "program_name": "Block", "week_number": 1, "day_number": 1,
            "sets_completed": 3, "reps_per_set": [2, 2, 2], "weight_kg": kg, "prescribed_weight_kg": None,
            "weight_deviation_kg": None, "rpe": None, "rpe_deviation": None, "make_rate": Decimal("0.5"),
            "technical_notes": None}


def test_history_charts_the_load_oldest_first():
    rows = [_entry(9, Decimal("82.5")), _entry(5, None), _entry(2, Decimal("80"))]          # newest first
    with patch("web.routers.history.get_exercise_history", return_value=rows):
        text = _client.get("/history?exercise=Snatch&back=/history").text
    points = re.search(r"const points = (\[.*?\]);", text)
    assert points and points.group(1).index("2 Dec 2026") < points.group(1).index("9 Dec 2026")
    assert "5 Dec 2026" not in points.group(1)                          # nothing lifted, nothing drawn
    assert "50% made" in text and "← History" in " ".join(text.split())   # UX-60: makes folded in on a phone
    with patch("web.routers.history.get_exercise_history", return_value=rows[:1]):
        assert "weight-chart" not in _client.get("/history?exercise=Snatch").text


# ── Generate ─────────────────────────────────────────────────────────────────

def _generate_page(stats):
    with ExitStack() as stack, \
         patch("web.queries.program.get_all_programs", return_value=[]), \
         patch("web.queries.program.get_macrocycle_view", return_value=None), \
         patch("web.queries.program.generation_stats", return_value=stats), \
         patch("web.jobs.get_inflight_job_id", return_value=None):
        _generate_page_patches(stack)
        return " ".join(_client.get("/generate").text.split())


def test_generate_page_says_what_the_last_program_took():
    text = _generate_page({"program_id": 3, "sessions": 24, "cost": 0.204, "minutes": 4})
    assert "Your last one took 24 sessions, $0.20 and about 4 min." in text
    assert "You can leave the page while it runs." in text
    assert "Your last one" not in _generate_page(None)


def test_generate_refusals_have_a_region_to_land_in():
    text = _generate_page(None)
    assert 'id="gen-errors" role="alert"' in text and "'htmx:beforeSwap'" in text


def test_generation_stats_leaves_out_a_span_a_resume_stretched():
    def run(row):
        with patch("web.async_db.async_fetch_one", new=AsyncMock(return_value=row)):
            return asyncio.run(generation_stats(MagicMock(), 1))
    row = {"program_id": 3, "sessions": 24, "cost": Decimal("0.2"), "seconds": Decimal("250")}
    assert run(row) == {"program_id": 3, "sessions": 24, "cost": 0.2, "minutes": 4}
    assert run({**row, "seconds": Decimal("90000")})["minutes"] is None
    assert run(None) is None


@pytest.mark.parametrize("error, reason, says", [
    ("Job not found", None, "no longer in the queue"),
    ("LLMAccountError: 402 no credit", None, "out of credit"),
    ("Program generation failed. Check server logs for details.", None, "unexpected error"),
    ("Program generation failed.", "Generation Aborted — Time Limit", "longer than one run is allowed"),
])
def test_a_failed_job_says_why_and_keeps_the_raw_text_behind_details(error, reason, says):
    from web.app import templates
    html = templates.get_template("partials/generate_result.html").render(
        job_id="j1", job={"status": "failed", "error": error, "reason": reason, "program_id": 5 if reason else None})
    assert says in html
    assert error in html.split("<details")[1] and error not in html.split("<details")[0]


# ── Setup ────────────────────────────────────────────────────────────────────

def _post_setup(**fields):
    calls = {}

    async def create(conn, data, password_hash):
        calls["athlete"] = data
        return 7

    async def maxes(conn, athlete_id, pairs, today=None):
        calls["maxes"] = pairs

    async def goal(conn, athlete_id, goal_type, **targets):
        calls["goal"] = targets
    client = TestClient(app, follow_redirects=False)
    with patch("web.queries.setup.username_taken", return_value=False), \
         patch("web.queries.setup.create_athlete", create), \
         patch("web.queries.setup.create_maxes", maxes), \
         patch("web.queries.setup.create_goal", goal):
        return client.post("/setup", data=_setup_form(**fields)), calls


def test_setup_converts_every_weight_from_pounds():
    weights = {"bodyweight_kg": "180", "max_snatch": "220", "goal_type": "competition_prep", "target_cj_kg": "300"}
    r, saved = _post_setup(weight_unit="lb", **weights)
    assert r.status_code == 303
    assert saved["athlete"]["bodyweight_kg"] == 81.6 and saved["maxes"] == [("Snatch", 99.8)]
    assert saved["goal"]["target_cj_kg"] == 136.1 and saved["goal"]["target_snatch_kg"] is None
    _, saved = _post_setup(**{**weights, "bodyweight_kg": "81.5"})
    assert saved["athlete"]["bodyweight_kg"] == 81.5 and saved["maxes"] == [("Snatch", 220.0)]


def test_setup_puts_each_error_beside_its_field():
    r, saved = _post_setup(name="", weight_unit="lb", max_snatch="1200", training_age_years="99")
    assert r.status_code == 422 and not saved
    for field in ("name", "max_snatch", "training_age_years"):
        assert f'aria-describedby="{field}-error"' in r.text and f'id="{field}-error"' in r.text, field
        assert f'href="#{field}"' in r.text, field
    assert "up to 1102 lb" in r.text and 'value="1200"' in r.text        # in the unit typed, and echoed as typed
    assert r.text.count('aria-invalid="true"') == 4                      # three fields and the focus script
    details = re.findall(r"<details[^>]*>", r.text)
    assert "open" in details[0] and "open" not in details[1]             # only the group with an error


def test_setup_starts_with_the_optional_groups_closed():
    text = _client.get("/setup").text
    assert text.count("<details") == 2 and not re.search(r"<details[^>]*\bopen\b", text)
    required = re.findall(r'<(?:input|select)[^>]*name="(\w+)"[^>]*\srequired', text)
    assert required == ["username", "password", "confirm_password", "name", "level"]


# ── Dashboard, glossary, share page ──────────────────────────────────────────

def test_dashboard_without_a_program_is_a_checklist():
    def page(maxes, goal):
        with patch("web.queries.dashboard.get_active_program", return_value=None), \
             patch("web.queries.program.get_athlete_maxes", return_value=maxes), \
             patch("web.queries.dashboard.get_lift_ratios", return_value=[]), \
             patch("web.queries.dashboard.get_goal_progress", return_value=goal):
            return _client.get("/").text
    estimated = {"exercise_name": "Clean", "weight_kg": 90.0, "date_achieved": None, "is_estimated": True}
    fresh = page([estimated], None)
    assert 'href="#maxes"' in fresh and 'id="maxes"' in fresh and 'href="/profile#goals"' in fresh
    assert "· done" not in fresh and 'href="/generate" class="btn-primary"' in fresh
    entered = page([{**estimated, "is_estimated": False}], None)
    assert entered.count("· done") == 1


def test_every_glossary_term_a_page_asks_for_exists():
    from web.app import templates
    known = set(re.findall(r"^  '(\w+)': \(", _TEMPLATES["partials/terms.html"], re.M))
    asked = {t for text in _TEMPLATES.values() for call in re.findall(r"\{\{ terms\.help\((.*?)\) \}\}", text, re.S)
             for t in re.findall(r"'(\w+)'", re.sub(r"program\.status (?:==|in) (?:'\w+'|\([^)]*\))", "", call))}
    assert len(asked) >= 8 and asked <= known, asked - known
    html = templates.get_template("partials/terms.html").module.help(sorted(known))
    assert html.count("<dt") == len(known)


def test_share_page_tabs_follow_the_tab_pattern():
    text = _TEMPLATES["share_page.html"]
    assert "'tabpanel'" in text and 'aria-controls="program"' in text and "ArrowRight" in text
    assert "aria-live" not in text                                       # it announced the whole program
