"""COACH-2: a coach account works on linked athletes — the acting dependency,
the /coach routes, login-detail guards and the coaching banner."""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).parent.parent))

from fastapi.testclient import TestClient
from tests.test_web_routers import _full_athlete, _make_session_cookie, _render_base, app

ACTING = {"athlete_id": 1, "athlete_name": "Paul", "acting_athlete_id": 7, "acting_athlete_name": "Sam"}


def _client(session: dict, follow=True) -> TestClient:
    c = TestClient(app, follow_redirects=follow)
    c.cookies.set("session", _make_session_cookie(session))
    return c


# ── The dependency ───────────────────────────────────────────────────────────

def _resolve(session: dict, linked: bool, method: str = "GET") -> int:
    from web.auth import get_current_athlete_id
    with patch("web.queries.coach.is_linked", new=AsyncMock(return_value=linked)):
        return asyncio.run(get_current_athlete_id(SimpleNamespace(session=session, method=method), conn=object(),
                                                  account=session["athlete_id"]))


def test_acting_resolves_to_the_coached_athlete_only_while_linked():
    assert _resolve({"athlete_id": 1}, linked=False) == 1                  # not coaching: no DB check
    session = dict(ACTING)
    assert _resolve(session, linked=True) == 7
    assert _resolve(session, linked=False) == 1                            # link revoked mid-session
    assert "acting_athlete_id" not in session and "acting_athlete_name" not in session


def test_every_athlete_page_reads_the_coached_athlete():
    with patch("web.queries.coach.is_linked", new=AsyncMock(return_value=True)), \
         patch("web.queries.profile.get_athlete", new=AsyncMock(return_value=_full_athlete())) as get_athlete, \
         patch("web.queries.profile.get_active_goal", new=AsyncMock(return_value=None)):
        r = _client(ACTING).get("/profile")
    assert r.status_code == 200
    get_athlete.assert_awaited_with(get_athlete.await_args.args[0], 7)
    assert "You are coaching" in r.text and 'action="/profile/password"' not in r.text


# ── Login details stay with the account ─────────────────────────────────────

def test_password_and_username_changes_are_refused_while_coaching():
    for path, form in (("/profile/password", {"current_password": "x", "new_password": "longenough1",
                                              "confirm_password": "longenough1"}),
                       ("/profile/username", {"new_username": "someone", "confirm_password_u": "x"})):
        with patch("web.queries.coach.is_linked", new=AsyncMock(return_value=True)), \
             patch("web.queries.profile.update_password", new=AsyncMock()) as upd:
            r = _client(ACTING, follow=False).post(path, data=form)
        assert r.status_code == 303 and r.headers["location"] == "/profile?error=own_account", path
        upd.assert_not_awaited()


# ── /coach routes ────────────────────────────────────────────────────────────

def test_switch_refuses_an_athlete_who_is_not_linked():
    with patch("web.queries.coach.is_linked", new=AsyncMock(return_value=False)):
        r = _client({"athlete_id": 1}, follow=False).post("/coach/switch", data={"athlete_id": "9"})
    assert r.status_code == 303 and "error=" in r.headers["location"]


def test_switch_then_back_to_me():
    c = _client({"athlete_id": 1, "athlete_name": "Paul"}, follow=False)
    athletes = [{"id": 7, "name": "Sam"}]
    with patch("web.queries.coach.is_linked", new=AsyncMock(return_value=True)), \
         patch("web.queries.coach.list_coached_athletes", new=AsyncMock(return_value=athletes)):
        r = c.post("/coach/switch", data={"athlete_id": "7"})
        assert r.status_code == 303 and r.headers["location"] == "/"
        with patch("web.queries.profile.get_athlete", new=AsyncMock(return_value=_full_athlete())) as ga, \
             patch("web.queries.profile.get_active_goal", new=AsyncMock(return_value=None)):
            c.get("/profile")
            assert ga.await_args.args[1] == 7
            c.post("/coach/switch", data={"athlete_id": "0"})
            c.get("/profile")
            assert ga.await_args.args[1] == 1


def test_grant_checks_the_username():
    c = _client({"athlete_id": 1}, follow=False)
    with patch("web.queries.coach.find_account_by_username", new=AsyncMock(return_value=None)):
        assert "error=no_account" in c.post("/coach/grant", data={"coach_username": "nobody"}).headers["location"]
    with patch("web.queries.coach.find_account_by_username",
               new=AsyncMock(return_value={"id": 1, "name": "Me", "username": "me"})):
        assert "error=own_account" in c.post("/coach/grant", data={"coach_username": "me"}).headers["location"]
    with patch("web.queries.coach.find_account_by_username",
               new=AsyncMock(return_value={"id": 3, "name": "Paul", "username": "paul"})), \
         patch("web.queries.coach.grant", new=AsyncMock(return_value=True)) as grant:
        assert "msg=granted" in c.post("/coach/grant", data={"coach_username": "paul"}).headers["location"]
    grant.assert_awaited_once()
    assert grant.await_args.args[1:] == (1, 3)                               # (athlete = me, coach = Paul)


def test_coach_routes_act_as_the_account_not_the_coached_athlete():
    """Granting while coaching Sam must grant on the coach's own account."""
    with patch("web.queries.coach.is_linked", new=AsyncMock(return_value=True)), \
         patch("web.queries.coach.find_account_by_username",
               new=AsyncMock(return_value={"id": 3, "name": "Kim", "username": "kim"})), \
         patch("web.queries.coach.grant", new=AsyncMock(return_value=True)) as grant:
        _client(ACTING, follow=False).post("/coach/grant", data={"coach_username": "kim"})
    assert grant.await_args.args[1] == 1


def test_add_athlete_validates_and_creates():
    c = _client({"athlete_id": 1}, follow=False)
    with patch("web.queries.coach.create_managed_athlete", new=AsyncMock(return_value=12)) as create:
        assert "error=" in c.post("/coach/athletes", data={"name": "Sam", "level": "pro"}).headers["location"]
        r = c.post("/coach/athletes", data={"name": " Sam ", "level": "beginner", "sessions_per_week": "99",
                                            "bodyweight_kg": "500", "biological_sex": "x"})
    assert "msg=added" in r.headers["location"]
    kw = create.await_args.kwargs
    assert kw == {"name": "Sam", "level": "beginner", "sessions_per_week": 4, "bodyweight_kg": None,
                  "biological_sex": None}


def test_removing_the_coached_athlete_stops_acting():
    c = _client(ACTING, follow=False)
    with patch("web.queries.coach.is_linked", new=AsyncMock(return_value=True)), \
         patch("web.queries.coach.remove_athlete", new=AsyncMock(return_value="deleted")):
        r = c.post("/coach/remove", data={"athlete_id": "7"})
    assert "msg=deleted" in r.headers["location"]
    with patch("web.queries.coach.is_linked", new=AsyncMock(return_value=True)), \
         patch("web.queries.profile.get_athlete", new=AsyncMock(return_value=_full_athlete())) as ga, \
         patch("web.queries.profile.get_active_goal", new=AsyncMock(return_value=None)):
        c.get("/profile")
    assert ga.await_args.args[1] == 1


def test_coach_page_lists_both_sides():
    athletes = [{"id": 7, "name": "Sam O'Neil", "level": "beginner", "sessions_per_week": 3, "origin": "created",
                 "has_login": False, "active_program": None}]
    coaches = [{"id": 3, "name": "Kim", "username": "kim", "origin": "granted", "created_at": None}]
    nothing = {k: [] for k in ("people", "programs", "sessions", "entries", "flagged")}
    with patch("web.queries.coach.list_coached_athletes", new=AsyncMock(return_value=athletes)), \
         patch("web.queries.coach.get_roster_data", new=AsyncMock(return_value=nothing)), \
         patch("web.queries.coach.list_coaches", new=AsyncMock(return_value=coaches)):
        html = _client({"athlete_id": 1}).get("/coach").text
    assert "Coach Sam" in html and "no login (added by you)" in html and "Remove access" in html
    assert "confirm(this.dataset.confirm)" in html and "O&#39;Neil" in html     # the name never reaches inline JS raw


# ── Queries ──────────────────────────────────────────────────────────────────

def test_remove_deletes_only_an_unreachable_created_athlete():
    from web.queries import coach as q

    def run(row):
        with patch("web.queries.coach.async_fetch_one", new=AsyncMock(return_value=row)), \
             patch("web.queries.coach.async_fetch_all", new=AsyncMock(return_value=[{"id": 70}])), \
             patch("web.queries.coach.async_execute", new=AsyncMock()) as ex:
            out = asyncio.run(q.remove_athlete(object(), 1, 7))
        return out, [c.args[1].split()[0:3] for c in ex.await_args_list]

    assert run(None) == (None, [])
    assert run({"origin": "created", "has_login": False, "other_coaches": 0})[0] == "deleted"
    assert run({"origin": "created", "has_login": False, "other_coaches": 0})[1] == [
        ["DELETE", "FROM", "coach_labels"], ["DELETE", "FROM", "athletes"]]
    for row in ({"origin": "granted", "has_login": True, "other_coaches": 0},
                {"origin": "created", "has_login": True, "other_coaches": 0},          # they set up a login since
                {"origin": "created", "has_login": False, "other_coaches": 1}):        # another coach still has them
        out, calls = run(row)
        assert out == "unlinked" and calls == [["DELETE", "FROM", "coach_athletes"]], row


# ── Nav ──────────────────────────────────────────────────────────────────────

def test_banner_only_while_coaching():
    assert "Back to me" not in _render_base({"athlete_id": 1, "athlete_name": "Paul"})
    html = _render_base(ACTING)
    assert "Coaching <span" in html and "Sam" in html and "Back to me" in html and 'href="/coach"' in html


# ── BUG-41: a revoked link must not turn a write into one on the coach ───────

def _revoked():
    return patch("web.queries.coach.is_linked", new=AsyncMock(return_value=False))


def test_a_form_for_an_athlete_who_revoked_access_is_refused():
    c = _client(ACTING, follow=False)
    with _revoked(), patch("web.queries.profile.update_profile", new=AsyncMock()) as upd:
        r = c.post("/profile/update", data={"name": "Sam", "level": "beginner"})
    assert r.status_code == 409 and "nothing was saved" in r.text and "<html" in r.text
    upd.assert_not_awaited()
    # the acting keys are gone, so the next page is the coach's own, without the banner
    with patch("web.queries.profile.get_athlete", new=AsyncMock(return_value=_full_athlete())) as ga, \
         patch("web.queries.profile.get_active_goal", new=AsyncMock(return_value=None)):
        page = c.get("/profile")
    assert ga.await_args.args[1] == 1 and "Back to me" not in page.text


def test_an_htmx_write_after_a_revoke_goes_to_the_coach_page():
    with _revoked(), patch("web.jobs.submit_generation", new=AsyncMock()) as submit:
        r = _client(ACTING, follow=False).post("/generate/run", data={}, headers={"HX-Request": "true"})
    assert r.status_code == 409 and r.headers["HX-Redirect"] == "/coach?error=access_ended"
    submit.assert_not_awaited()                                            # no paid run for the coach


def test_a_page_view_after_a_revoke_just_shows_the_coachs_own():
    with _revoked(), \
         patch("web.queries.profile.get_athlete", new=AsyncMock(return_value=_full_athlete())) as ga, \
         patch("web.queries.profile.get_active_goal", new=AsyncMock(return_value=None)):
        r = _client(ACTING).get("/profile")
    assert r.status_code == 200 and ga.await_args.args[1] == 1


# ── BUG-47 / SEC-4: messages come from codes, and are shown ──────────────────

def test_the_own_account_message_is_shown_on_the_profile():
    with patch("web.queries.coach.is_linked", new=AsyncMock(return_value=True)), \
         patch("web.queries.profile.get_athlete", new=AsyncMock(return_value=_full_athlete())), \
         patch("web.queries.profile.get_active_goal", new=AsyncMock(return_value=None)):
        c = _client(ACTING)
        r = c.post("/profile/password", data={"current_password": "x", "new_password": "longenough1",
                                              "confirm_password": "longenough1"})
        assert r.status_code == 200 and "Switch back to your own account to change login details." in r.text
        assert "Pay the attacker" not in c.get("/profile?error=Pay+the+attacker").text


def test_the_coach_page_shows_codes_not_query_text():
    with patch("web.queries.coach.list_coached_athletes", new=AsyncMock(return_value=[])), \
         patch("web.queries.coach.list_coaches", new=AsyncMock(return_value=[])):
        c = _client({"athlete_id": 1})
        spoofed = c.get("/coach?msg=Pay+the+attacker&error=Call+this+number").text
        assert "Pay the attacker" not in spoofed and "Call this number" not in spoofed
        assert "Access removed." in c.get("/coach?msg=revoked").text
        assert "You no longer coach that athlete" in c.get("/coach?error=access_ended").text


def test_every_code_the_coach_routes_send_has_a_message():
    import inspect
    import re

    from web.routers import coach
    src = inspect.getsource(coach)
    assert set(re.findall('_back[(]error="([a-z_]+)"', src)) <= set(coach._ERRORS)
    assert set(re.findall('_back[(]msg="([a-z_]+)"', src)) | {"already_granted", "deleted", "unlinked"} \
        == set(coach._MESSAGES)


# ── BUG-41: a form opened for one athlete, submitted while on another ────────

def _form_routes():
    """(method path) of every write that acts on the current athlete and whose
    URL names no program, session or log. /labels posts program ids, which it
    checks against the athlete's own."""
    from web.auth import get_current_athlete_id, get_form_athlete_id

    def calls(dep):
        return {dep.call}.union(*(calls(d) for d in dep.dependencies))
    found = {}
    for r in _all_routes(app.routes):
        if r.methods <= {"GET", "HEAD"} or "{" in r.path or r.path == "/labels":
            continue
        deps = calls(r.dependant)
        if get_current_athlete_id in deps:
            found[r.path] = get_form_athlete_id in deps
    return found


def _all_routes(routes):
    for r in routes:
        if hasattr(r, "dependant"):
            yield r
        inner = getattr(r, "original_router", None) or getattr(r, "router", None)
        if inner is not None:
            yield from _all_routes(inner.routes)


def test_every_unscoped_write_checks_the_form_and_every_form_carries_the_field():
    import re
    routes = _form_routes()
    assert set(routes) == {"/profile/update", "/profile/goals", "/program/maxes/update", "/program/maxes/delete",
                           "/import/preview", "/import", "/generate/run", "/generate/preview", "/coach/presets", "/competition/results"}
    assert all(routes.values()), routes
    seen = set()
    for page in (Path(__file__).parent.parent / "web" / "templates").rglob("*.html"):
        for form in re.findall("<form.*?</form>", page.read_text(encoding="utf-8"), re.S):
            target = re.search('(?:action|hx-post)="([^"]+)"', form)
            if target and target.group(1) in routes and "method=\"get\"" not in form:
                seen.add(target.group(1))
                assert "partials/athlete_field.html" in form, (page.name, target.group(1))
    # FEAT-21's Save is a button inside the Generate form, which carries the field
    [generate] = re.findall('<form[^>]*hx-post="/generate/run"(?:(?!</form>).)*coach_presets.html.*?</form>',
                            (Path(__file__).parent.parent / "web/templates/generate.html").read_text(encoding="utf-8"), re.S)
    assert "partials/athlete_field.html" in generate
    assert 'hx-post="/generate/preview"' in generate             # FEAT-33's button, in the same form
    assert seen == set(routes) - {"/coach/presets", "/generate/preview"}


# path → (form, what must not run)
_WRITES = {
    "/profile/update": ({"name": "Sam", "level": "beginner"}, "web.queries.profile.update_profile"),
    "/profile/goals": ({"goal": "general_strength"}, "web.queries.profile.upsert_goal"),
    "/program/maxes/update": ({"exercise_name": "Snatch", "weight_kg": "60"}, "web.queries.program.upsert_athlete_max"),
    "/program/maxes/delete": ({"exercise_name": "Snatch"}, "web.queries.program.delete_athlete_max"),
    "/import/preview": ({}, "web.routers.import_program._with_conn"),
    "/import": ({"text": "x", "filename": "p.md", "name": "P", "phase": "accumulation"},
                "web.routers.import_program._with_conn"),
    "/generate/run": ({}, "web.jobs.submit_generation"),
    "/generate/preview": ({}, "web.routers.plan_compare.skeletons"),
    "/competition/results": ({"name": "Open", "meet_date": "2026-03-01", "snatch_1_kg": "60"},
                             "web.queries.competition.save_result"),
}


def _submit(session, path, field, **headers):
    form, target = _WRITES[path]
    body = {**form, **({} if field is None else {"form_athlete_id": field})}
    files = {"file": ("p.md", b"x", "text/markdown")} if path == "/import/preview" else None
    with patch("web.queries.coach.is_linked", new=AsyncMock(return_value=True)), \
         patch(target, new=AsyncMock()) as write:
        r = _client(session, follow=False).post(path, data=body, files=files, headers=headers)
    return r, write


def test_a_stale_form_for_another_athlete_writes_nothing():
    own = {"athlete_id": 1, "athlete_name": "Paul"}
    for path in _WRITES:
        # Sam's form after "Back to me"; the coach's own form after switching to Sam; a blank or junk id
        for session, field in ((own, "7"), (ACTING, "1"), (own, ""), (own, "1; 7")):
            r, write = _submit(session, path, field)
            assert r.status_code == 409 and "opened for another athlete" in r.text and "<html" in r.text, (path, field)
            assert not write.called, (path, field)
        r, write = _submit(own, path, "7", **{"HX-Request": "true"})
        assert r.status_code == 409 and r.headers["HX-Redirect"] == "/coach?error=other_athlete", path
        assert not write.called, path


def test_a_matching_or_missing_field_goes_through():
    for session, athlete in (({"athlete_id": 1}, 1), (ACTING, 7)):
        for field in (str(athlete), None):
            for path in ("/profile/update", "/profile/goals"):
                r, write = _submit(session, path, field)
                assert r.status_code == 303 and write.await_args.args[1] == athlete, (path, field)


def test_the_field_names_the_athlete_the_page_shows():
    import re
    for session, linked, athlete in (({"athlete_id": 1}, True, "1"), (ACTING, True, "7"), (ACTING, False, "1")):
        with patch("web.queries.coach.is_linked", new=AsyncMock(return_value=linked)), \
             patch("web.queries.profile.get_athlete", new=AsyncMock(return_value=_full_athlete())), \
             patch("web.queries.profile.get_active_goal", new=AsyncMock(return_value=None)):
            c = _client(session)
            for page, forms in (("/profile", 2), ("/import", 1)):
                ids = re.findall('name="form_athlete_id" value="([^"]*)"', c.get(page).text)
                assert ids == [athlete] * forms, (page, session, linked)


def test_the_multipart_import_and_the_maxes_partial_carry_the_field():
    from tests.test_program_import import _PREVIEW, CSV
    c = _client({"athlete_id": 1}, follow=False)
    field = 'name="form_athlete_id" value="1"'
    with patch("web.routers.import_program._with_conn", side_effect=[_PREVIEW, 77]):
        r = c.post("/import/preview", data={"form_athlete_id": "1"}, files={"file": ("b.csv", CSV.encode(), "text/csv")})
        assert r.status_code == 200 and field in r.text
        r = c.post("/import", files={k: (None, v) for k, v in {
            "form_athlete_id": "1", "text": CSV, "filename": "b.csv", "name": "B", "phase": "general_prep"}.items()})
    assert r.status_code == 303 and r.headers["location"] == "/program/77"
    maxes = [{"exercise_name": "Snatch", "weight_kg": 60.0, "date_achieved": None, "is_estimated": False}]
    with patch("web.queries.program.delete_athlete_max", new=AsyncMock()), \
         patch("web.queries.program.get_athlete_maxes", new=AsyncMock(return_value=maxes)), \
         patch("web.queries.dashboard.get_goal_progress", new=AsyncMock(return_value=None)), \
         patch("web.queries.dashboard.get_lift_ratios", new=AsyncMock(return_value={})):
        r = c.post("/program/maxes/delete", data={"exercise_name": "Snatch", "form_athlete_id": "1"})
    assert r.status_code == 200 and r.text.count(field) == 2                 # the swapped-in forms keep it


def test_the_coach_page_explains_the_refusal():
    with patch("web.queries.coach.list_coached_athletes", new=AsyncMock(return_value=[])), \
         patch("web.queries.coach.list_coaches", new=AsyncMock(return_value=[])):
        html = _client({"athlete_id": 1}).get("/coach?error=other_athlete").text
    assert "This form was opened for another athlete" in html
