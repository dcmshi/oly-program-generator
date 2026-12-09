# oly-agent/competition_day.py
"""Competition day in code (FEAT-7): attempts and a warm-up timeline.

For each lift: three attempts planned back from the third — the goal's target
when it is within reach of the best lift, else the best — with a
non-increasing jump series capped at the corpus's second → third limits; then
the warm-up singles from 50 % of the best up to the last warm-up below the
opener, each placed by how many platform attempts before the opener it goes.
Every number is in `shared/constants.py` with the principle ids it rests on.
Pure: the web page (`/competition`) supplies the maxes and the goal.
"""

from __future__ import annotations

from shared.constants import (
    COMP_ATTEMPT_ROUND_KG,
    COMP_JUMP_SHARE,
    COMP_MINUTES_PER_ATTEMPT,
    COMP_THIRD_JUMP_MAX_KG,
    COMP_THIRD_MAX_OVER_BEST,
    COMP_WARMUP_ATTEMPTS_BETWEEN,
    COMP_WARMUP_BUFFER_ATTEMPTS,
    COMP_WARMUP_LAST_OF_OPENER,
    COMP_WARMUP_SETS,
    COMP_WARMUP_START_PCT,
)

LIFTS: tuple[str, ...] = ("snatch", "clean_and_jerk")


def _kg(x: float) -> float:
    return round(x / COMP_ATTEMPT_ROUND_KG) * COMP_ATTEMPT_ROUND_KG


def plan_attempts(lift: str, best: float, target: float | None = None) -> dict:
    """``{"third", "second", "first", "jumps", "third_basis", "opener_pct"}``.

    The third attempt is the target when best ≤ target ≤ best × COMP_THIRD_MAX_OVER_BEST,
    else the best. Jump 2 (second → third) = COMP_JUMP_SHARE of the third, at
    least 1 kg, at most the lift's cap; jump 1 ≥ jump 2 (a decreasing series)."""
    if best <= 0:
        raise ValueError("a best lift is needed")
    basis = "best"
    third = best
    if target is not None and best <= target <= best * COMP_THIRD_MAX_OVER_BEST:
        third, basis = target, "goal"
    third = _kg(third)
    j2 = min(COMP_THIRD_JUMP_MAX_KG[lift], max(COMP_ATTEMPT_ROUND_KG, _kg(third * COMP_JUMP_SHARE)))
    j1 = max(j2, _kg(third * COMP_JUMP_SHARE * 4 / 3))
    second = third - j2
    first = second - j1
    return {"lift": lift, "first": first, "second": second, "third": third, "jumps": (j1, j2),
            "third_basis": basis, "opener_pct": round(first / best * 100, 1)}


def warmup_plan(lift: str, best: float, opener: float) -> list[dict]:
    """Warm-up sets, lightest first: ``{"kg", "reps", "attempts_out", "minutes_out"}``.

    COMP_WARMUP_SETS sets evenly spaced from COMP_WARMUP_START_PCT of the best
    to the last warm-up (COMP_WARMUP_LAST_OF_OPENER × opener); the first two
    are doubles, the rest singles. The last goes COMP_WARMUP_BUFFER_ATTEMPTS
    platform attempts before the opener, each earlier one
    COMP_WARMUP_ATTEMPTS_BETWEEN attempts before the next."""
    start = _kg(best * COMP_WARMUP_START_PCT / 100)
    last = _kg(opener * COMP_WARMUP_LAST_OF_OPENER[lift])
    n = COMP_WARMUP_SETS
    if last <= start:
        weights = [last]
    else:
        step = (last - start) / (n - 1)
        weights = []
        for i in range(n):
            w = _kg(start + step * i)
            if not weights or w > weights[-1]:
                weights.append(w)
    sets = []
    for i, w in enumerate(weights):
        out = COMP_WARMUP_BUFFER_ATTEMPTS + COMP_WARMUP_ATTEMPTS_BETWEEN * (len(weights) - 1 - i)
        sets.append({"kg": w, "reps": 2 if i < 2 and len(weights) > 3 else 1, "attempts_out": out,
                     "minutes_out": round(out * COMP_MINUTES_PER_ATTEMPT)})
    return sets


def competition_plan(maxes: dict[str, float], goal: dict | None = None) -> dict:
    """Both lifts' attempts and warm-ups from the athlete's maxes (and the
    goal's targets). A lift with no max is left out, with the reason."""
    goal = goal or {}
    targets = {"snatch": goal.get("target_snatch_kg"), "clean_and_jerk": goal.get("target_cj_kg")}
    lifts, missing = [], []
    for lift in LIFTS:
        best = maxes.get(lift)
        if not best:
            missing.append(lift)
            continue
        raw_target = targets[lift]
        target = float(raw_target) if raw_target is not None else None
        attempts = plan_attempts(lift, float(best), target)
        lifts.append({**attempts, "best": float(best), "target": target,
                      "warmups": warmup_plan(lift, float(best), attempts["first"])})
    total = sum(x["third"] for x in lifts) if len(lifts) == 2 else None
    return {"lifts": lifts, "missing": missing, "planned_total": total,
            "competition_date": goal.get("competition_date"), "competition_name": goal.get("competition_name")}
