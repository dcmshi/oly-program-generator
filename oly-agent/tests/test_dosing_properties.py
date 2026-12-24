# tests/test_dosing_properties.py
"""
TEST-7: properties of the code that sets the numbers — dosing.dose_session,
shared/prilepin.py, shared/volume_tables.py — over seeded random sessions
(no hypothesis dependency). Each failure message carries the session.
"""

import copy
import random

import pytest
from complexes import annotate_complexes, comp_reps_per_set, counts_as_competition_lift
from dosing import dose_session

from shared.constants import (
    CLASSIC_LIFT_REPS_PER_SET,
    CLEAN_AND_JERK_MAX_REPS,
    DOSING_MAX_SETS,
    DOSING_VOLUME_TOLERANCE,
    MIN_SESSION_REPS,
    VARIANT_LIFT_REPS_PER_SET,
    WARMUP_VOLUME_EXCLUSION_PCT,
)
from shared.exercise_mapping import is_classic_lift
from shared.prilepin import PRILEPIN_ZONES, compute_session_rep_target, get_prilepin_data, get_prilepin_zone
from shared.volume_tables import MEDVEDEV_MONTHLY_NL, VOLUME_TABLES, medvedev_weekly_comp_reps, session_rep_target

_COMP = [("Snatch", "snatch"), ("Clean & Jerk", "clean_and_jerk"), ("Clean", "clean"),
         ("Power Snatch", "snatch"), ("Hang Power Clean (above knee)", "clean"), ("Power Clean", "clean")]
_STRENGTH = [("Back Squat", "back_squat"), ("Front Squat", "front_squat"),
             ("Snatch Pull", "snatch"), ("Clean Pull", "clean")]
_ACCESSORY = ["Back Extension", "Plank", "Pull-Up"]
_COMPLEX = {"id": 3, "name": "Snatch + Overhead Squat", "total_reps_per_set": 3, "intensity_reference": "snatch",
            "exercises_ordered": [{"exercise_name": "Snatch", "reps": 1}, {"exercise_name": "Overhead Squat", "reps": 2}]}
_PHASES = list(CLASSIC_LIFT_REPS_PER_SET)


def _row(name, ref, sets, reps, pct, order):
    return {"exercise_name": name, "intensity_reference": ref, "sets": sets, "reps": reps, "intensity_pct": pct,
            "rpe_target": 7.5, "exercise_order": order}


def _case(rng: random.Random) -> tuple[list[dict], dict, int]:
    """One session as a model might write it (often outside the plan) and its week."""
    floor = rng.choice([50, 55, 60, 65, 70, 75, 80, 85])
    ceiling = min(100, floor + rng.choice([5, 8, 10, 12]))
    phase = rng.choice(_PHASES)
    week = {"intensity_floor": float(floor), "intensity_ceiling": float(ceiling), "reps_per_set_range": [2, 5],
            "classic_reps_per_set_range": list(CLASSIC_LIFT_REPS_PER_SET[phase]),
            "variant_reps_per_set_range": list(VARIANT_LIFT_REPS_PER_SET[phase]),
            "is_deload": rng.random() < 0.25, "volume_table": rng.choice(VOLUME_TABLES),
            "strength_targets": {"squat": {"floor": 70, "ceiling": 80, "reps": (3, 5)},
                                 "pull": {"floor": 85, "ceiling": 95, "reps": (2, 4)}}}
    if rng.random() < 0.2:                           # a beginner learning the lifts: the week's range
        week["classic_reps_per_set_range"] = week["variant_reps_per_set_range"] = None
    rows: list[dict] = []
    for _ in range(rng.randint(1, 3)):
        name, ref = rng.choice(_COMP)
        if rng.random() < 0.5:                       # a warm-up under the week's floor
            rows.append(_row(name, ref, rng.randint(1, 3), rng.randint(1, 4), float(floor - rng.randint(3, 15)), 0))
        for _ in range(rng.randint(1, 2)):
            rows.append(_row(name, ref, rng.randint(1, 8), rng.randint(1, 6),
                             float(rng.randint(floor, ceiling + 6)), 0))
    if rng.random() < 0.3:
        rows.append(_row(_COMPLEX["name"], "snatch", rng.randint(1, 6), 3, float(rng.randint(floor, ceiling + 6)), 0))
    for name, ref in rng.sample(_STRENGTH, rng.randint(0, 2)):
        rows.append(_row(name, ref, rng.randint(2, 6), rng.randint(1, 8), float(rng.randint(60, 110)), 0))
    rows.append(_row(rng.choice(_ACCESSORY), None, 3, 12, None, 0))
    for i, r in enumerate(rows):
        r["exercise_order"] = i + 1
    return annotate_complexes(rows, [_COMPLEX]), week, rng.randint(4, 40)


def _dosed(n: int = 1500, seed: int = 7):
    """(before, after, week, target, printable context) for n random sessions."""
    rng = random.Random(seed)
    for _ in range(n):
        rows, week, target = _case(rng)
        before = copy.deepcopy(rows)
        after, _ = dose_session(rows, week, target)
        yield before, after, week, target, (
            f"target={target} week={week}\n  before={_show(before)}\n  after ={_show(after)}")


def _show(rows) -> list[str]:
    return [f"{r['exercise_name']} {r['sets']}x{r['reps']}@{r['intensity_pct']}" for r in rows]


def _comp_rows(rows) -> list[dict]:
    """The rows the session volume counts."""
    return [r for r in rows if counts_as_competition_lift(r) and r["intensity_pct"] > WARMUP_VOLUME_EXCLUSION_PCT
            and get_prilepin_zone(r["intensity_pct"])]


def _reps(rows) -> int:
    return sum(r["sets"] * comp_reps_per_set(r) for r in rows)


# ── dose_session ─────────────────────────────────────────────────────────────

def test_no_competition_lift_ends_above_the_ceiling():
    for _, after, week, _, ctx in _dosed():
        for r in after:
            if counts_as_competition_lift(r):
                assert r["intensity_pct"] <= week["intensity_ceiling"], ctx


def test_working_reps_fit_the_range_and_prilepins_per_set_cap():
    for _, after, week, _, ctx in _dosed():
        for r in after:
            if not counts_as_competition_lift(r) or r.get("complex") or r["intensity_pct"] < week["intensity_floor"]:
                continue
            key = "classic_reps_per_set_range" if is_classic_lift(r["exercise_name"]) else "variant_reps_per_set_range"
            lo, hi = week[key] or week["reps_per_set_range"]
            zone = get_prilepin_zone(r["intensity_pct"])
            if zone:
                hi = min(hi, get_prilepin_data(zone)["reps_per_set_high"])
            if r["exercise_name"] == "Clean & Jerk":
                hi = min(hi, CLEAN_AND_JERK_MAX_REPS)
            assert min(lo, hi) <= r["reps"] <= hi, f"{r['exercise_name']} {r['reps']} not in {lo}-{hi}\n{ctx}"


def test_sets_stay_between_one_and_the_maximum():
    for before, after, week, _, ctx in _dosed():
        for b, a in zip(before, after, strict=True):
            assert 1 <= a["sets"] <= max(b["sets"], DOSING_MAX_SETS), ctx
            if week["is_deload"]:
                assert a["sets"] <= b["sets"], f"a deload was filled\n{ctx}"


def test_volume_never_exceeds_the_target_band_or_a_zone_while_a_set_can_go():
    for _, after, week, target, ctx in _dosed():
        rows = _comp_rows(after)
        spare = [r for r in rows if r["intensity_pct"] >= week["intensity_floor"] and r["sets"] > 1]
        assert _reps(rows) <= target * (1 + DOSING_VOLUME_TOLERANCE) or not spare, ctx
        if week["volume_table"] != "prilepin":
            continue
        for zone in {get_prilepin_zone(r["intensity_pct"]) for r in rows}:
            in_zone = [r for r in rows if get_prilepin_zone(r["intensity_pct"]) == zone]
            assert (_reps(in_zone) <= get_prilepin_data(zone)["total_reps_range_high"]
                    or not [r for r in in_zone if any(r is s for s in spare)]), f"{zone}\n{ctx}"


def test_warmups_accessories_and_complex_schemes_are_left_alone():
    for before, after, week, _, ctx in _dosed():
        assert [r["exercise_name"] for r in before] == [r["exercise_name"] for r in after], ctx
        for b, a in zip(before, after, strict=True):
            comp = counts_as_competition_lift(b)
            if b["intensity_pct"] is None or (comp and b["intensity_pct"] < week["intensity_floor"]):
                assert a == b, ctx
            if b.get("complex"):
                assert (a["reps"], a["notes"]) == (b["reps"], b["notes"]), ctx
            if not comp:
                assert a["sets"] == b["sets"], ctx
            assert 5 <= a["rpe_target"] <= 10, ctx


def test_every_change_is_reported():
    rng = random.Random(8)
    for _ in range(500):
        rows, week, target = _case(rng)
        before = copy.deepcopy(rows)
        after, edits = dose_session(rows, week, target)
        assert bool(edits) == (after != before), (edits, _show(before), _show(after))


def _not_idempotent(table: str) -> list[str]:
    out = []
    for _, after, week, target, ctx in _dosed():
        if week["volume_table"] == table:
            again, _ = dose_session(copy.deepcopy(after), week, target)
            if again != after:
                out.append(f"{ctx}\n  again ={_show(again)}")
    return out


@pytest.mark.parametrize("table", VOLUME_TABLES)
def test_dosing_twice_changes_nothing(table):
    bad = _not_idempotent(table)
    assert not bad, f"{len(bad)} sessions moved again; shortest:\n{min(bad, key=len)}"


def test_a_session_at_its_zone_cap_comes_back_unchanged():
    """BUG-77, the minimal case of the property above: 10 reps at 92 % is the
    zone's maximum and the target of 14 can't be met; 4 + 1 sets became 3 + 2."""
    rows = [_row("Clean", "clean", 4, 2, 92.0, 1), _row("Clean", "clean", 1, 2, 92.0, 2)]
    week = {"intensity_floor": 80.0, "intensity_ceiling": 92.0, "reps_per_set_range": [1, 2]}
    _, edits = dose_session(rows, week, 14)
    assert edits == [] and [r["sets"] for r in rows] == [4, 1]


def test_reps_a_full_zone_cannot_take_go_to_a_row_in_another_zone():
    """BUG-77: the zone's surplus is cut first, then the session is filled up
    where there is room — the 90–100 zone stays at 10, the 80–90 row grows."""
    rows = [_row("Clean", "clean", 7, 2, 92.0, 1), _row("Clean", "clean", 1, 2, 85.0, 2)]
    week = {"intensity_floor": 80.0, "intensity_ceiling": 92.0, "reps_per_set_range": [1, 2]}
    dose_session(rows, week, 18)
    assert [r["sets"] for r in rows] == [5, 3]


# ── Prilepin ─────────────────────────────────────────────────────────────────

def test_prilepin_zones_cover_55_to_100_without_a_gap():
    assert (PRILEPIN_ZONES[0]["low"], PRILEPIN_ZONES[-1]["high"]) == (55, 100)
    for a, b in zip(PRILEPIN_ZONES, PRILEPIN_ZONES[1:], strict=False):
        assert a["high"] == b["low"], (a["zone"], b["zone"])
    keys = [z["zone"] for z in PRILEPIN_ZONES]
    seen = [get_prilepin_zone(p / 10) for p in range(550, 1001)]
    assert None not in seen
    idx = [keys.index(z) for z in seen]
    assert idx == sorted(idx) and set(idx) == set(range(len(keys)))
    assert get_prilepin_zone(54.9) is None and get_prilepin_zone(67.5) == "65-70"
    assert get_prilepin_zone(110) == "90-100"                       # supramaximal pulls


def test_prilepin_allows_no_more_work_as_the_bar_gets_heavier():
    data = [get_prilepin_data(z["zone"]) for z in PRILEPIN_ZONES]
    for field in ("reps_per_set_high", "optimal_total_reps", "total_reps_range_low", "total_reps_range_high"):
        values = [d[field] for d in data]
        assert values == sorted(values, reverse=True), field
    for d in data:
        assert d["total_reps_range_low"] <= d["optimal_total_reps"] <= d["total_reps_range_high"]
    assert get_prilepin_data("no such zone") is None


# ── Volume tables ────────────────────────────────────────────────────────────

def _target_args(rng: random.Random) -> dict:
    floor = rng.uniform(45, 90)
    return {"intensity_floor": floor, "intensity_ceiling": floor + rng.uniform(0, 12),
            "session_volume_share": rng.uniform(0.1, 0.5), "volume_modifier": rng.uniform(0.4, 1.2),
            "sessions_per_week": rng.randint(2, 6), "level": rng.choice(list(MEDVEDEV_MONTHLY_NL)),
            "phase": rng.choice(_PHASES)}


@pytest.mark.parametrize("table", VOLUME_TABLES)
def test_session_target_is_a_floor_bounded_int_that_grows_with_volume(table):
    rng = random.Random(3)
    for _ in range(1000):
        args = _target_args(rng)
        base = session_rep_target(table, **args)
        assert isinstance(base, int) and base >= MIN_SESSION_REPS, args
        for field in ("volume_modifier", "session_volume_share"):
            assert session_rep_target(table, **{**args, field: args[field] * 1.5}) >= base, (field, args)


def test_prilepin_table_is_the_chart_and_the_fallback():
    rng = random.Random(4)
    for _ in range(300):
        args = _target_args(rng)
        chart = compute_session_rep_target(args["intensity_floor"], args["intensity_ceiling"],
                                           args["session_volume_share"], args["volume_modifier"],
                                           args["sessions_per_week"])
        assert session_rep_target("prilepin", **args) == session_rep_target("unknown", **args) == chart


def test_medvedev_sessions_add_up_to_the_week():
    rng = random.Random(5)
    for _ in range(300):
        args = _target_args(rng)
        n = args["sessions_per_week"]
        cuts = [rng.uniform(0.5, 1.5) for _ in range(n)]
        shares = [c / sum(cuts) for c in cuts]
        weekly = medvedev_weekly_comp_reps(args["level"], args["phase"], args["volume_modifier"])
        total = sum(session_rep_target("medvedev", **{**args, "session_volume_share": s}) for s in shares)
        assert abs(total - weekly) <= n / 2, (args, total, weekly)      # one rounding per session
