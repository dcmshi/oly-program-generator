# web/emphasis.py
"""Which lift the athlete's ratios point to (FEAT-29) — a hint beside the
coach form's Lift emphasis, never applied on its own.

It adds no number of its own: the ranges, verdicts and the readings it quotes
are `shared.lift_ratios`', as `queries.dashboard.get_lift_ratios` returns them.
"""

_EMPHASIS = {"low": "snatch_biased", "high": "cj_biased"}


def suggest_emphasis(ratios: list[dict]) -> dict | None:
    """{"emphasis", "ratio"}: the coach form's value and the ratio behind it,
    or None when nothing points to one lift.

    Only snatch / C&J can suggest one: it is the only ratio whose sources answer
    a miss by shifting work to one lift (Roman, Drechsler). A lift that lags the
    squat is read as technique, speed or strength, which favours neither. A value
    just outside the range ("below" / "above") suggests nothing.
    """
    lifts = next((r for r in ratios if r["key"] == "snatch_cj"), None)
    emphasis = _EMPHASIS.get(lifts["status"]) if lifts else None
    return {"emphasis": emphasis, "ratio": lifts} if emphasis else None
