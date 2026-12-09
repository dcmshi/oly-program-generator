"""Display units and plate loading (UX-5).

Loads are kg everywhere in the database and the pipeline; only rendering
changes. The viewer's choice (`exercise_preferences.prefs.display_unit` /
`bar_kg`, copied into the session at login and on a profile save) is put in
context variables by `AuthMiddleware`, and the Jinja filters read them, so no
route has to pass a unit to its template.
"""

from contextvars import ContextVar

from shared.constants import DISPLAY_UNITS, LB_PER_KG, PLATE_BARS_KG, PLATES_KG

display_unit_var: ContextVar[str] = ContextVar("display_unit", default="kg")
bar_kg_var: ContextVar[int | None] = ContextVar("bar_kg", default=None)


def unit_prefs(prefs: dict | None) -> tuple[str, int | None]:
    """(unit, bar kg or None) from a prefs dict; anything unknown → kg / no bar."""
    prefs = prefs if isinstance(prefs, dict) else {}
    raw_unit = prefs.get("display_unit")
    unit = str(raw_unit) if raw_unit in DISPLAY_UNITS else "kg"
    bar = prefs.get("bar_kg")
    return unit, (int(bar) if isinstance(bar, (int, float)) and int(bar) in PLATE_BARS_KG else None)


def fmt_weight(kg, unit: str | None = None) -> str:
    if kg is None:
        return "—"
    unit = unit or display_unit_var.get()
    if unit == "lb":
        return f"{round(float(kg) * LB_PER_KG):g} lb"
    return f"{float(kg):g} kg"   # a Decimal keeps its trailing ".0" under :g


def fmt_weight_delta(kg, unit: str | None = None) -> str:
    """A signed difference ("+2.5 kg", "−6 lb")."""
    if kg is None:
        return "—"
    v = float(kg)
    unit = unit or display_unit_var.get()
    shown = round(v * LB_PER_KG) if unit == "lb" else v
    sign = "+" if v > 0 else ("−" if v < 0 else "")
    return f"{sign}{abs(shown):g} {unit}"


def plates_per_side(kg, bar: int | None = None) -> list[float] | None:
    """Plates for one side of the bar, heaviest first (greedy over PLATES_KG);
    None with no bar chosen, a load lighter than the bar, or a remainder the
    plates can't make."""
    bar = bar if bar is not None else bar_kg_var.get()
    if bar is None or kg is None:
        return None
    side = (float(kg) - bar) / 2
    if side < 0:
        return None
    out: list[float] = []
    for p in PLATES_KG:
        while side >= p - 1e-9:
            out.append(p)
            side -= p
    return out if side < 0.05 else None


def fmt_plates(kg, bar: int | None = None) -> str:
    """"20 bar + 25·10·2.5 a side" — "" when there's nothing to show."""
    bar = bar if bar is not None else bar_kg_var.get()
    plates = plates_per_side(kg, bar)
    if plates is None:
        return ""
    if not plates:
        return f"empty {bar} kg bar"
    return f"{bar} bar + {'·'.join(f'{p:g}' for p in plates)} a side"
