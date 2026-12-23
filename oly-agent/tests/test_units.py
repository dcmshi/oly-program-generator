"""UX-5: display units and plate loading (web/units.py)."""

from datetime import date
from decimal import Decimal
from unittest.mock import patch

from web.units import (
    bar_kg_var,
    display_unit_var,
    entered_kg,
    fmt_plates,
    fmt_weight,
    fmt_weight_delta,
    plates_per_side,
    shown_weight,
    unit_prefs,
)


def test_weight_in_kg_or_lb():
    assert fmt_weight(Decimal("82.50")) == "82.5 kg" and fmt_weight(None) == "—"
    assert fmt_weight(100, "lb") == "220 lb"
    token = display_unit_var.set("lb")
    try:
        assert fmt_weight(60) == "132 lb"
    finally:
        display_unit_var.reset(token)


def test_signed_deltas():
    assert fmt_weight_delta(2.5) == "+2.5 kg" and fmt_weight_delta(-3) == "−3 kg"
    assert fmt_weight_delta(0) == "0 kg" and fmt_weight_delta(-5, "lb") == "−11 lb"
    # BUG-79: a difference that rounds away has no sign
    assert fmt_weight_delta(0.1, "lb") == "0 lb" == fmt_weight_delta(-0.1, "lb")


def test_a_typed_number_becomes_kilos():
    """UX-28: the form's number is in the viewer's unit; the number on screen
    means the load it stands for."""
    assert entered_kg(100, "kg") == 100 and entered_kg(100, None) == 100 and entered_kg(None, "lb") is None
    assert entered_kg(225, "lb") == 102.1                                       # 0.1 kg, like the maxes form
    assert entered_kg(220, "lb") == 99.8 and entered_kg(220, "lb", None, Decimal("100.0")) == 100
    for half_kilos in range(1, 1001):
        kg = half_kilos / 2
        assert entered_kg(shown_weight(kg, "lb"), "lb", kg) == kg


def test_plates_per_side():
    assert plates_per_side(100, 20) == [25, 15]
    assert plates_per_side(20, 20) == [] and fmt_plates(20, 20) == "empty 20 kg bar"
    assert plates_per_side(15, 20) is None                      # lighter than the bar
    assert plates_per_side(102.5, 20) is None                   # 41.25 a side: no 0.25 plate
    assert fmt_plates(87, 15) == "15 bar + 25·10·1 a side"
    assert fmt_plates(100) == ""                                # no bar chosen
    token = bar_kg_var.set(20)
    try:
        assert fmt_plates(70) == "20 bar + 25 a side"
    finally:
        bar_kg_var.reset(token)


def test_unit_prefs_falls_back_safely():
    assert unit_prefs({"display_unit": "lb", "bar_kg": 15}) == ("lb", 15)
    assert unit_prefs({"display_unit": "stone", "bar_kg": 17}) == ("kg", None)
    assert unit_prefs("not a dict") == ("kg", None) and unit_prefs(None) == ("kg", None)


def test_a_pound_session_renders_pounds_and_plates():
    """The middleware puts the session's unit / bar in context for every filter."""
    from fastapi.testclient import TestClient
    from tests.test_web_routers import _make_session_cookie
    from web.app import app

    client = TestClient(app)
    client.cookies.set("session", _make_session_cookie(
        {"athlete_id": 1, "athlete_name": "T", "unit": "lb", "bar_kg": 20}))
    maxes = [{"exercise_name": "Snatch", "weight_kg": 100.0, "date_achieved": None, "is_estimated": False}]
    goal = {"competition_date": date(2027, 3, 6), "competition_name": None,
            "target_snatch_kg": None, "target_cj_kg": None}
    with patch("web.queries.program.get_athlete_maxes", return_value=maxes), \
         patch("web.queries.profile.get_active_goal", return_value=goal), \
         patch("web.queries.dashboard.get_athlete_timezone", return_value="UTC"):
        r = client.get("/competition")
    assert r.status_code == 200
    assert "220 lb" in r.text and "100 kg" not in r.text
    # UX-67: the last-jump limits too (a literal under the filter is folded at compile time)
    assert "at most 11 lb in the snatch and 17 lb in" in r.text
    assert display_unit_var.get() == "kg"                       # reset after the request
