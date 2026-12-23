"""FEAT-6: coach labels — the rubric's pair canonicalisation, the export, the page."""

from unittest.mock import patch

import pytest
from coach_rubric import COACH_RUBRIC_KEYS, canonical_pair


def test_canonical_pair_maps_sides_onto_the_lower_id():
    a, b, crit, a_left = canonical_pair(12, 7, {"overall": "left", "progression": "right", "dosing": "tie"})
    assert (a, b, a_left) == (7, 12, False)
    assert crit == {"overall": "b", "progression": "a", "dosing": "tie"}      # left was 12 = B
    a, b, crit, a_left = canonical_pair(7, 12, {"overall": "left"})
    assert (a, b, crit, a_left) == (7, 12, {"overall": "a"}, True)


def test_canonical_pair_refuses_bad_input():
    with pytest.raises(ValueError):
        canonical_pair(7, 7, {"overall": "left"})
    with pytest.raises(ValueError):
        canonical_pair(7, 8, {"overall": "a"})


def test_export_fills_every_criterion():
    from eval.export_coach_labels import labels_json
    out = labels_json([{"program_a_id": 3, "program_b_id": 9, "preferred": "b", "criteria": '{"dosing": "a"}',
                        "note": "n", "coach_account_id": 1, "shown_a_left": True, "updated_at": None}])
    entry = out["3-9"]
    assert entry["preferred"] == "b" and set(entry["criteria"]) == set(COACH_RUBRIC_KEYS)
    assert entry["criteria"]["dosing"] == "a" and entry["criteria"]["progression"] == "tie"


def test_export_keeps_every_grade_that_lost_its_programs():
    """A deleted account's grades have no pair to be keyed by; two must not collide."""
    from eval.export_coach_labels import labels_json
    gone = {"program_a_id": None, "program_b_id": None, "coach_account_id": None, "criteria": {},
            "compared": {"a": {"model": "m"}}}
    out = labels_json([{**gone, "id": 4, "preferred": "a"}, {**gone, "id": 5, "preferred": "tie"},
                       {**gone, "id": 6, "preferred": "b", "program_b_id": 9}])
    assert {k: v["preferred"] for k, v in out.items()} == {"deleted-4": "a", "deleted-5": "tie", "deleted-6": "b"}
    assert out["deleted-4"]["compared"] == {"a": {"model": "m"}}


# ── web ──────────────────────────────────────────────────────────────────────

def _client():
    from tests.test_web_routers import _client as client
    return client


@pytest.fixture(autouse=True)
def _table_ready():
    with patch("web.queries.labels.table_ready", return_value=True):
        yield


def test_page_says_to_migrate_before_the_table_exists():
    with patch("web.queries.labels.table_ready", return_value=False):
        r = _client().get("/labels")
        posted = _client().post("/labels", data={"left_id": 1, "right_id": 2, "overall": "tie"})
    assert r.status_code == 200 and "needs a database update" in r.text and "make migrate" not in r.text
    assert posted.status_code == 503


_PROGRAMS = [{"id": 12, "name": "Gen", "status": "draft", "phase": "accumulation", "duration_weeks": 4,
              "created_at": None},
             {"id": 7, "name": "Coach", "status": "completed", "phase": "general_prep", "duration_weeks": 11,
              "created_at": None}]


def test_compare_page_shows_both_programs_and_the_rubric():
    with patch("web.queries.labels.labelable_programs", return_value=_PROGRAMS), \
         patch("web.queries.labels.recent_labels", return_value=[]), \
         patch("web.queries.labels.get_label", return_value=None), \
         patch("web.queries.labels.program_view", side_effect=lambda c, pid: f"W1 D1 view of {pid}"):
        r = _client().get("/labels?x=7&y=12")
    assert r.status_code == 200
    assert "view of 7" in r.text and "view of 12" in r.text
    assert all(f'name="crit_{k}"' in r.text for k in COACH_RUBRIC_KEYS)


def test_compare_refuses_a_program_of_another_athlete():
    with patch("web.queries.labels.labelable_programs", return_value=_PROGRAMS), \
         patch("web.queries.labels.recent_labels", return_value=[]):
        r = _client().get("/labels?x=7&y=99")
    assert r.status_code == 200 and "Pick two different programs" in r.text


def test_save_stores_against_the_lower_id():
    with patch("web.queries.labels.labelable_programs", return_value=_PROGRAMS), \
         patch("web.queries.labels.save_label", return_value=None) as save:
        r = _client().post("/labels", data={"left_id": 12, "right_id": 7, "overall": "right",
                                            "crit_progression": "left", "note": " fine "},
                           follow_redirects=False)
    assert r.status_code == 303
    _conn, account, a, b, preferred, criteria, note, a_left = save.call_args.args
    assert (a, b, preferred, note, a_left) == (7, 12, "a", "fine", False)
    assert criteria["progression"] == "b" and criteria["dosing"] == "tie"
    with patch("web.queries.labels.labelable_programs", return_value=_PROGRAMS), \
         patch("web.queries.labels.save_label") as save:
        assert _client().post("/labels", data={"left_id": 12, "right_id": 99, "overall": "tie"}).status_code == 404
    assert not save.called
