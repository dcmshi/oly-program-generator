# web/coach_presets.py
"""Saved coach briefs (FEAT-21): a stored constraint set → the Generate form's
pre-fill, checked against today's rules rather than those it was saved under."""

from datetime import date

from coach import CoachConstraintError, CoachConstraints
from web.formparse import parse_int
from web.options import FAULT_OPTIONS, STRENGTH_LIMITER_OPTIONS
from web.queries import coach as q

PRESET_NAME_MAX = 80        # the CHECK in migration 0032

# An injury list belongs to one athlete. Applied to another it would replace
# theirs, so the program would be written around the wrong injury.
_ATHLETE_ONLY = ("injuries",)
_VOCABULARY = {"strength_limiters": {v for _, v in STRENGTH_LIMITER_OPTIONS},
               "technical_faults": {v for _, v in FAULT_OPTIONS}}


def storable(constraints: dict | None) -> dict:
    """What a brief keeps of a parsed coach form."""
    return {k: v for k, v in (constraints or {}).items() if k not in _ATHLETE_ONLY}


def load_constraints(stored: dict | None) -> tuple[CoachConstraints | None, str | None]:
    """(constraints, None), or (None, why it can't be used any more)."""
    data = storable(stored)
    try:
        constraints = CoachConstraints.from_json(data)
    except CoachConstraintError as e:
        return None, str(e)
    except (TypeError, ValueError):
        return None, "It holds a value that can't be read."
    for key, known in _VOCABULARY.items():
        gone = sorted(set(getattr(constraints, key) or []) - known)
        if gone:
            return None, f"Unknown {key.replace('_', ' ')}: {', '.join(gone)}."
    return constraints, None


def fill_form(defaults: dict, constraints: CoachConstraints, today: date) -> tuple[dict, str | None]:
    """The form's pre-fill with the brief over the athlete's profile, plus a
    notice when a part of it was left out (a meet date that has passed)."""
    fields, notice = constraints.overrides(), None
    meet = fields.get("competition_date")
    if meet and meet < today:
        del fields["competition_date"]
        notice = "Its meet date has passed, so it was left out."
    return {**defaults, **fields, "note": constraints.note}, notice


def described(preset: dict) -> dict:
    """The row with `error`: why it no longer validates, else None."""
    return {**preset, "error": load_constraints(preset["constraints"])[1]}


async def preset_context(conn, account_id: int, raw_preset_id: str, defaults: dict, today: date) -> dict:
    """The Generate page's context for the brief bar, plus `coach` (the
    pre-fill) when a brief is chosen. One that no longer validates, or isn't
    this account's, fills nothing in and says why."""
    presets = await q.list_presets(conn, account_id)
    out: dict = {"presets": presets, "preset_id": None, "preset_name_max": PRESET_NAME_MAX,
                 "preset_error": None, "preset_notice": None}
    if not raw_preset_id.strip():
        return out
    chosen = next((p for p in presets if p["id"] == parse_int(raw_preset_id)), None)
    if chosen is None:
        return {**out, "preset_error": "That saved brief no longer exists. The profile's values are shown."}
    constraints, error = load_constraints(chosen["constraints"])
    if constraints is None:
        return {**out, "preset_error": f"“{chosen['name']}” can't be used any more, so the profile's values are "
                                       f"shown. {error} Delete it on the Coach page and save a new one."}
    coach, notice = fill_form(defaults, constraints, today)
    return {**out, "preset_id": chosen["id"], "coach": coach,
            "preset_notice": f"Filled in from “{chosen['name']}”." + (f" {notice}" if notice else "")}
