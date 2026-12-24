# oly-agent/exercise_rows.py
"""
Reading one exercise row (REFAC-42): the small helpers validate, dosing, the
audit, the weight resolver and re-dosing each used to carry a copy of. A row is
a dict as the model wrote it or as `session_exercises` stores it.
"""

from shared.formulas import round_kg


def intensity_pct(ex: dict) -> float | None:
    """`intensity_pct` as a float, or None when absent or not a number.

    validate's check 0 files the "not numeric" error; every later reader must
    not crash on the same value before that error is returned (audit2-L3)."""
    try:
        pct = ex.get("intensity_pct")
        return float(pct) if pct is not None else None
    except (TypeError, ValueError):
        return None


def fmt_dose(ex: dict) -> str:
    """"4×3 @ 75%" ("4×3" without a load)."""
    pct = intensity_pct(ex)
    return f"{ex.get('sets')}×{ex.get('reps')}" + (f" @ {pct:g}%" if pct is not None else "")


def kg_for(maxes: dict[str, float], ref: str | None, pct: float | None) -> float | None:
    """The bar for `pct` % of the max `ref`, rounded to the plate increment;
    None without a %, a reference or a max for it.

    One formula on purpose: `max * pct / 100` and `max * (pct / 100)` land on
    different sides of a rounding tie for some loads (30 kg at 102.5 %: 31.0 vs
    30.5), so a re-dose with unchanged maxes used to move rows by 0.5 kg."""
    if not ref or not pct or ref not in maxes:
        return None
    return round_kg(maxes[ref] * (pct / 100))
