# oly-agent/volume.py
"""
Working competition-lift reps (REFAC-32): the one count behind the validator's
session volume, dosing, the program audit and eval/dosing_report.
"""

from complexes import comp_reps_per_set, counts_as_competition_lift
from exercise_rows import intensity_pct

from shared.constants import WARMUP_VOLUME_EXCLUSION_PCT
from shared.prilepin import get_prilepin_zone


def volume_zone(ex: dict) -> str | None:
    """The Prilepin zone a row's reps count in, or None when they don't count.

    Only competition lifts count — a complex by its components (PLAN-3a).
    Warm-up ramping isn't training volume: the prompt mandates 2–3 warm-up sets
    at 50–60 % before each comp lift, and counting the 55–60 % ones made
    well-formed sessions warn (audit2-L2). Only that band is excluded; 61–65 %
    working sets still count toward the 55–65 zone (audit3-M1)."""
    if not counts_as_competition_lift(ex):
        return None
    pct = intensity_pct(ex)
    if pct is None or pct <= WARMUP_VOLUME_EXCLUSION_PCT:
        return None
    return get_prilepin_zone(pct)


def counts_for_volume(ex: dict) -> bool:
    return volume_zone(ex) is not None


def session_comp_reps(exercises: list[dict] | None) -> dict[str, int]:
    """Working competition-lift reps per Prilepin zone. A row whose sets or reps
    aren't numbers is skipped (validate's check 0 reports it); missing ones
    count 0."""
    reps: dict[str, int] = {}
    for ex in exercises or []:
        zone = volume_zone(ex)
        if zone is None:
            continue
        try:
            total = int(ex.get("sets") or 0) * comp_reps_per_set(ex)
        except (TypeError, ValueError):
            continue
        reps[zone] = reps.get(zone, 0) + total
    return reps


def total_comp_reps(exercises: list[dict] | None) -> int:
    return sum(session_comp_reps(exercises).values())
