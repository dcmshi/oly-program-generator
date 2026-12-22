# tests/test_units_properties.py
"""TEST-9: properties of web/units.py over the whole range of loads, both units
and every bar, and that one viewer's unit never reaches another's request."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from unittest.mock import patch

import pytest
from web.units import bar_kg_var, display_unit_var, fmt_plates, fmt_weight, fmt_weight_delta, plates_per_side

from shared.constants import LB_PER_KG, PLATE_BARS_KG, PLATES_KG

_LOADS = [x / 2 for x in range(40, 601)]            # 20–300 kg in half kilos


def test_shown_weight_round_trips():
    for kg in _LOADS:
        number, unit = fmt_weight(kg, "kg").split()
        assert unit == "kg" and float(number) == kg
        number, unit = fmt_weight(kg, "lb").split()
        assert unit == "lb" and abs(float(number) - kg * LB_PER_KG) <= 0.5 + 1e-9, kg


@pytest.mark.parametrize("bar", PLATE_BARS_KG)
def test_plates_add_up_to_the_load(bar):
    for kg in _LOADS:
        plates = plates_per_side(kg, bar)
        if kg < bar:
            assert plates is None and fmt_plates(kg, bar) == "", kg
            continue
        if (kg - bar) % (2 * min(PLATES_KG)) == 0:
            assert plates is not None, f"{kg} on a {bar} bar is loadable"
        if plates is None:
            assert fmt_plates(kg, bar) == "", kg
            continue
        assert abs(bar + 2 * sum(plates) - kg) < min(PLATES_KG), (kg, bar, plates)
        assert set(plates) <= set(PLATES_KG) and plates == sorted(plates, reverse=True), (kg, plates)
        assert fmt_plates(kg, bar).startswith(f"{bar} bar + " if plates else "empty"), kg


@pytest.mark.parametrize("unit", ["kg", "lb"])
def test_delta_sign_is_symmetric(unit):
    for i in range(1, 81):
        kg = i / 2
        up, down = fmt_weight_delta(kg, unit), fmt_weight_delta(-kg, unit)
        assert up[0] == "+" and down[0] == "−" and up[1:] == down[1:], (up, down)
    assert fmt_weight_delta(0, unit) == f"0 {unit}"


def test_units_do_not_leak_between_requests():
    """Interleaved requests from a lb viewer and a kg viewer each see their own."""
    from fastapi.testclient import TestClient
    from tests.test_web_routers import _make_session_cookie
    from web.app import app

    maxes = [{"exercise_name": "Snatch", "weight_kg": 100.0, "date_achieved": None, "is_estimated": False}]
    goal = {"competition_date": date(2099, 3, 6), "competition_name": None,
            "target_snatch_kg": None, "target_cj_kg": None}

    def view(i: int) -> tuple[str, str]:
        unit = ("lb", "kg")[i % 2]
        client = TestClient(app)
        client.cookies.set("session", _make_session_cookie(
            {"athlete_id": 1, "athlete_name": "T", "unit": unit, "bar_kg": 20}))
        r = client.get("/competition")
        assert r.status_code == 200
        return unit, r.text

    with patch("web.queries.program.get_athlete_maxes", return_value=maxes), \
         patch("web.queries.profile.get_active_goal", return_value=goal), \
         patch("web.queries.dashboard.get_athlete_timezone", return_value="UTC"):
        pages = [view(i) for i in range(4)]
        with ThreadPoolExecutor(4) as pool:
            pages += pool.map(view, range(12))
    for unit, text in pages:
        assert ("220 lb" in text, "100 kg" in text) == (unit == "lb", unit == "kg")
    assert display_unit_var.get() == "kg" and bar_kg_var.get() is None
