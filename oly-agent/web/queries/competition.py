# web/queries/competition.py
"""Meet results (FEAT-12): the form's rules, storage, and what a meet does to the maxes."""

from __future__ import annotations

from datetime import date

from web.formparse import parse_float, parse_text
from web.options import FIELD_BOUNDS, MAX_KG, VALID_WEIGHT_CLASSES
from web.units import entered_kg

LIFT_NAMES = {"snatch": "Snatch", "cj": "Clean & Jerk"}
ATTEMPTS = [f"{lift}_{n}" for lift in LIFT_NAMES for n in (1, 2, 3)]
_COLUMNS = ["meet_date", "name", "bodyweight_kg", "weight_class",
            *(f"{a}_{part}" for a in ATTEMPTS for part in ("kg", "made")),
            "target_snatch_kg", "target_cj_kg", "target_total_kg", "notes"]


# ── The form ─────────────────────────────────────────────────────────────────

def _attempt_kg(raw: str, unit: str | None) -> float | None:
    """An attempt in kg. Bars are loaded in whole kilos, so pounds mean the
    nearest one: 220 lb is the 100 kg it was announced as, not 99.8."""
    kg = entered_kg(parse_float(raw), unit)
    return float(round(kg)) if kg is not None and unit == "lb" else kg


def parse_meet_form(form: dict[str, str], today: date) -> tuple[dict, dict[str, str]]:
    """(the row's values, {field: message}). An attempt left blank wasn't taken.
    Within a lift the bar goes up, except that a miss may be repeated."""
    unit = form.get("unit")
    errors: dict[str, str] = {}
    data: dict = {"name": parse_text(form.get("name"), 200), "notes": parse_text(form.get("notes"), 2000) or None,
                  "meet_date": None, "weight_class": None, "bodyweight_kg": None}
    if not data["name"]:
        errors["name"] = "Enter the meet's name."
    try:
        data["meet_date"] = date.fromisoformat(form.get("meet_date", ""))
    except ValueError:
        errors["meet_date"] = "Enter the date of the meet."
    else:
        if data["meet_date"] > today:
            errors["meet_date"] = "The meet can't be in the future."
        elif data["meet_date"].year < 1950:
            errors["meet_date"] = "Check the year."
    if form.get("weight_class") in VALID_WEIGHT_CLASSES:
        data["weight_class"] = form["weight_class"]
    if form.get("bodyweight", "").strip():
        kg = entered_kg(parse_float(form["bodyweight"]), unit)
        bounds = FIELD_BOUNDS["bodyweight_kg"]
        if kg is None or not bounds["min"] <= kg <= bounds["max"]:
            errors["bodyweight"] = "Check the bodyweight and its unit."
        else:
            data["bodyweight_kg"] = kg

    for lift, name in LIFT_NAMES.items():
        previous: tuple[float, bool] | None = None
        for n in (1, 2, 3):
            key = f"{lift}_{n}"
            data[f"{key}_kg"] = data[f"{key}_made"] = None
            raw = form.get(f"{key}_kg", "").strip()
            if not raw:
                continue
            kg, made = _attempt_kg(raw, unit), form.get(f"{key}_result") != "missed"
            if kg is None or not 1 <= kg <= MAX_KG:
                errors[lift] = f"{name} attempt {n}: check the weight."
                break
            if previous and (kg < previous[0] or (kg == previous[0] and previous[1])):
                errors[lift] = (f"{name} attempt {n} has to be heavier than the lift made before it."
                                if previous[1] else f"{name} attempt {n} can't be lighter than the attempt before it.")
                break
            data[f"{key}_kg"], data[f"{key}_made"] = kg, made
            previous = (kg, made)
    if "snatch" not in errors and "cj" not in errors and all(data[f"{a}_kg"] is None for a in ATTEMPTS):
        errors["snatch"] = "Enter at least one attempt."
    return data, errors


def best_made(data: dict, lift: str) -> float | None:
    made = [data[f"{lift}_{n}_kg"] for n in (1, 2, 3) if data[f"{lift}_{n}_made"]]
    return float(max(made)) if made else None


def goal_targets(goal: dict | None, meet_date: date) -> dict:
    """The active goal's targets when it is for this meet, copied onto the
    result: the goal row is edited in place for the next one."""
    from web.queries.max_history import goal_total
    if not goal or goal.get("competition_date") != meet_date:
        goal = {}
    return {"target_snatch_kg": goal.get("target_snatch_kg"), "target_cj_kg": goal.get("target_cj_kg"),
            "target_total_kg": goal_total(goal)}


# ── Storage ──────────────────────────────────────────────────────────────────

async def save_result(conn, athlete_id: int, data: dict) -> int | None:
    """The new row's id; None when that date already has a result."""
    from web.async_db import async_execute_returning
    placeholders = ", ".join(f"${i}" for i in range(2, len(_COLUMNS) + 2))
    return await async_execute_returning(
        conn,
        f"""
        INSERT INTO competition_results (athlete_id, {', '.join(_COLUMNS)})
        VALUES ($1, {placeholders})
        ON CONFLICT (athlete_id, meet_date) DO NOTHING
        RETURNING id
        """,
        athlete_id, *(data[c] for c in _COLUMNS),
    )


async def list_results(conn, athlete_id: int) -> list[dict]:
    """The athlete's meets, newest first."""
    from web.async_db import async_fetch_all
    return await async_fetch_all(
        conn,
        f"""
        SELECT id, {', '.join(_COLUMNS)}, best_snatch_kg, best_cj_kg, total_kg
        FROM competition_results
        WHERE athlete_id = $1
        ORDER BY meet_date DESC
        """,
        athlete_id,
    )


async def delete_result(conn, athlete_id: int, result_id: int) -> bool:
    """Remove a result and the history points it added. The current maxes stay:
    what a max was before the meet isn't ours to guess."""
    from web.async_db import async_execute, async_fetch_one
    row = await async_fetch_one(
        conn, "DELETE FROM competition_results WHERE id = $1 AND athlete_id = $2 RETURNING meet_date",
        result_id, athlete_id)
    if row is None:
        return False
    await async_execute(
        conn, "DELETE FROM athlete_max_history WHERE athlete_id = $1 AND source = 'meet' AND set_on = $2",
        athlete_id, row["meet_date"])
    return True


async def apply_to_maxes(conn, athlete_id: int, data: dict) -> list[dict]:
    """What the best made lifts did to the maxes: {"lift", "kg", "prev_kg", "outcome"} each.

    `pr` / `first`: the current max is now the meet's. A meet never lowers a max
    (every load comes from it), so an equal or lighter lift is `kept`. A heavier
    one from before the current max was set is `older`: history only. More than
    MAX_PROMOTION_RATIO over the current max is `implausible`, as on the log page
    (BUG-49), and changes nothing. A lift with no made attempt isn't listed."""
    from web.async_db import async_fetch_one
    from web.queries.log_session import MAX_PROMOTION_RATIO
    from web.queries.max_history import record_max_history
    from web.queries.program import upsert_athlete_max

    out = []
    for lift, name in LIFT_NAMES.items():
        kg = best_made(data, lift)
        if kg is None:
            continue
        current = await async_fetch_one(
            conn,
            """
            SELECT am.exercise_id, am.weight_kg, am.date_achieved,
                   (SELECT MAX(h.weight_kg) FROM athlete_max_history h
                     WHERE h.athlete_id = am.athlete_id AND h.exercise_id = am.exercise_id
                       AND h.set_on <= $3 AND h.source <> 'estimated') AS best_by_then
            FROM athlete_maxes am
            JOIN exercises e ON e.id = am.exercise_id
            WHERE am.athlete_id = $1 AND e.name = $2 AND am.max_type = 'current'
            """,
            athlete_id, name, data["meet_date"],
        )
        prev = float(current["weight_kg"]) if current else None
        if prev is not None and kg > prev * MAX_PROMOTION_RATIO:
            outcome = "implausible"
        elif current and prev is not None and data["meet_date"] < current["date_achieved"]:
            outcome = "older" if kg > prev else "kept"
            if current["best_by_then"] is None or kg > float(current["best_by_then"]):
                await record_max_history(conn, athlete_id, current["exercise_id"], kg, data["meet_date"], "meet")
        elif prev is not None and kg <= prev:
            outcome = "kept"
        else:
            await upsert_athlete_max(conn, athlete_id, name, kg, data["meet_date"], source="meet")
            outcome = "first" if prev is None else "pr"
        out.append({"lift": name, "kg": kg, "prev_kg": prev, "outcome": outcome})
    return out
