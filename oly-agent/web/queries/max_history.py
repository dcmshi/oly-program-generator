# web/queries/max_history.py
"""Max history: the PR timeline, its projection and the dashboard sparklines (FEAT-13).

`record_max_history` is called by `queries.program._write_athlete_max`, the one
writer of `athlete_maxes`, so every route that changes a max feeds the history.
Everything below the loaders is pure.
"""

from __future__ import annotations

import math
from datetime import date

from shared.constants import (
    MAX_PR_LIST_ROWS,
    PROJECTION_MAX_AGE_DAYS,
    PROJECTION_MAX_DAYS,
    PROJECTION_MIN_POINTS,
    PROJECTION_MIN_SE_KG,
    PROJECTION_MIN_SPAN_DAYS,
)

COMPETITION_LIFTS = ("Snatch", "Clean & Jerk")
SPARKLINE_LIFTS = (*COMPETITION_LIFTS, "Back Squat", "Front Squat")
SPARK_WIDTH, SPARK_HEIGHT = 96, 24
_EPOCH = date(1970, 1, 1).toordinal()

# One-sided 90 % t quantiles by degrees of freedom (an 80 % two-sided band); more → 1.31
_T90 = {1: 3.078, 2: 1.886, 3: 1.638, 4: 1.533, 5: 1.476, 6: 1.440, 7: 1.415, 8: 1.397, 9: 1.383, 10: 1.372}


# ── Queries ──────────────────────────────────────────────────────────────────

async def record_max_history(conn, athlete_id: int, exercise_id: int, weight_kg: float, set_on: date, source: str):
    """Append one value. A second one from the same source on the same day
    replaces the first (a corrected typo is not a PR), and a value the lift
    already has that day adds nothing. The caller owns the transaction."""
    from web.async_db import async_execute
    await async_execute(
        conn,
        """
        DELETE FROM athlete_max_history
        WHERE athlete_id = $1 AND exercise_id = $2 AND set_on = $3 AND source = $4
          AND weight_kg <> $5::numeric(6,1)
        """,
        athlete_id, exercise_id, set_on, source, weight_kg,
    )
    await async_execute(
        conn,
        """
        INSERT INTO athlete_max_history (athlete_id, exercise_id, set_on, source, weight_kg)
        SELECT $1::int, $2::int, $3::date, $4::text, $5::numeric(6,1)
        WHERE NOT EXISTS (SELECT 1 FROM athlete_max_history
                          WHERE athlete_id = $1 AND exercise_id = $2 AND set_on = $3
                            AND weight_kg = $5::numeric(6,1))
        ON CONFLICT DO NOTHING
        """,
        athlete_id, exercise_id, set_on, source, weight_kg,
    )


async def get_max_history(conn, athlete_id: int, lifts: list[str] | None = None) -> list[dict]:
    """Every recorded value, oldest first; `lifts` limits it to those exercises."""
    from web.async_db import async_fetch_all
    return await async_fetch_all(
        conn,
        """
        SELECT e.name AS exercise_name, h.weight_kg, h.set_on, h.source
        FROM athlete_max_history h
        JOIN exercises e ON e.id = h.exercise_id
        WHERE h.athlete_id = $1 AND ($2::text[] IS NULL OR e.name = ANY($2::text[]))
        ORDER BY h.set_on, h.id
        """,
        athlete_id, lifts,
    )


async def load_timeline(conn, athlete_id: int) -> dict:
    """What `partials/max_timeline.html` draws."""
    from web.queries.competition import list_results
    from web.queries.dashboard import get_athlete_timezone
    from web.queries.profile import get_active_goal

    from shared.timeutil import today_in_tz
    return build_timeline(await get_max_history(conn, athlete_id), await list_results(conn, athlete_id),
                          await get_active_goal(conn, athlete_id),
                          today_in_tz(await get_athlete_timezone(conn, athlete_id)))


async def load_sparklines(conn, athlete_id: int) -> list[dict]:
    return build_sparklines(await get_max_history(conn, athlete_id, list(SPARKLINE_LIFTS)))


# ── Timeline ─────────────────────────────────────────────────────────────────

def _day(d: date) -> int:
    """Days since 1970-01-01, the charts' x axis (Chart.js' time axis needs an adapter we don't vendor)."""
    return d.toordinal() - _EPOCH


def _tested(rows: list[dict]) -> list[dict]:
    return [r for r in rows if r["source"] != "estimated"]


def personal_records(rows: list[dict]) -> list[dict]:
    """The values that beat everything before them, newest first. A lift's first
    value is where it starts, not a record; estimates never count."""
    best: dict[str, float] = {}
    out = []
    for r in _tested(rows):
        name, kg = r["exercise_name"], float(r["weight_kg"])
        if name in best and kg > best[name]:
            out.append({"date": r["set_on"], "lift": name, "kg": kg, "delta": round(kg - best[name], 1),
                        "meet": r["source"] == "meet"})
        best[name] = max(kg, best.get(name, 0.0))
    return out[::-1]


def total_points(rows: list[dict]) -> list[tuple[date, float]]:
    """(date, snatch + clean & jerk) on every day either tested max was set, once both are known."""
    latest: dict[str, float] = {}
    totals: dict[date, float] = {}
    for r in _tested(rows):
        if r["exercise_name"] in COMPETITION_LIFTS:
            latest[r["exercise_name"]] = float(r["weight_kg"])
            if len(latest) == len(COMPETITION_LIFTS):
                totals[r["set_on"]] = round(sum(latest.values()), 1)
    return sorted(totals.items())


def goal_total(goal: dict | None) -> float | None:
    """The goal's total: its own field, else the two target lifts added up."""
    goal = goal or {}
    if goal.get("target_total_kg"):
        return float(goal["target_total_kg"])
    if goal.get("target_snatch_kg") and goal.get("target_cj_kg"):
        return float(goal["target_snatch_kg"]) + float(goal["target_cj_kg"])
    return None


def project_total(points: list[tuple[date, float]], target: float | None, today: date) -> dict | None:
    """When a straight line through the tested totals reaches `target`, with an
    80 % prediction band — or None whenever that would mislead: too few points,
    too short or too old a record, a total that isn't climbing, or a range whose
    late end is more than PROJECTION_MAX_DAYS away."""
    if not target or len(points) < PROJECTION_MIN_POINTS or points[-1][1] >= target:
        return None
    if (points[-1][0] - points[0][0]).days < PROJECTION_MIN_SPAN_DAYS \
            or (today - points[-1][0]).days > PROJECTION_MAX_AGE_DAYS:
        return None
    xs, ys = [_day(d) for d, _ in points], [kg for _, kg in points]
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / sxx
    if slope <= 0:
        return None

    def fit(x: float) -> float:
        return my + slope * (x - mx)
    error = math.sqrt(sum((y - fit(x)) ** 2 for x, y in zip(xs, ys, strict=True)) / (n - 2))
    spread = _T90.get(n - 2, 1.31) * max(error, PROJECTION_MIN_SE_KG)

    def band(x: float) -> float:
        return spread * math.sqrt(1 + 1 / n + (x - mx) ** 2 / sxx)
    now = _day(today)

    def reaches(line) -> int | None:
        return next((x for x in range(now, now + PROJECTION_MAX_DAYS + 1) if line(x) >= target), None)
    expected, late = reaches(fit), reaches(lambda x: fit(x) - band(x))
    early = reaches(lambda x: fit(x) + band(x))
    # expected today = the line is already past a total not lifted yet
    if expected is None or late is None or early is None or expected == now:
        return None

    line = sorted({*range(xs[0], late, 14), late})
    return {"target": target, "date": date.fromordinal(expected + _EPOCH),
            "early": date.fromordinal(early + _EPOCH), "late": date.fromordinal(late + _EPOCH),
            "points": n, "first": points[0][0], "per_month": round(slope * 30.4, 1),
            "line": [{"x": x, "y": round(fit(x), 1), "low": round(fit(x) - band(x), 1),
                      "high": round(fit(x) + band(x), 1)} for x in line]}


def build_timeline(rows: list[dict], results: list[dict], goal: dict | None, today: date) -> dict:
    """`lifts` and `meets` are the chart (JSON-ready), `drawn` whether there is a
    line to draw, then the PR list and the projection."""
    lifts = [{"name": name, "points": [
        {"x": _day(r["set_on"]), "y": float(r["weight_kg"]), "estimated": r["source"] == "estimated"}
        for r in rows if r["exercise_name"] == name]} for name in COMPETITION_LIFTS]
    meets = [{"x": _day(r["meet_date"]), "y": float(r[column]), "lift": name, "meet": r["name"]}
             for r in reversed(results)
             for name, column in zip(COMPETITION_LIFTS, ("best_snatch_kg", "best_cj_kg"), strict=True)
             if r[column] is not None]
    totals = total_points(rows)
    records = personal_records(rows)
    return {"lifts": lifts, "meets": meets, "any": bool(rows),
            "drawn": any(len({r["set_on"] for r in rows if r["exercise_name"] == name}) > 1 for name in COMPETITION_LIFTS),
            "totals": [{"x": _day(d), "y": kg} for d, kg in totals],
            "records": records[:MAX_PR_LIST_ROWS], "more_records": max(0, len(records) - MAX_PR_LIST_ROWS),
            "projection": project_total(totals, goal_total(goal), today)}


# ── Sparklines ───────────────────────────────────────────────────────────────

def build_sparklines(rows: list[dict]) -> list[dict]:
    """One small line per main lift with at least two tested days: the SVG
    polyline's points, and the first and latest values for its text."""
    out = []
    for name in SPARKLINE_LIFTS:
        by_day = {_day(r["set_on"]): r for r in _tested(rows) if r["exercise_name"] == name}
        if len(by_day) < 2:
            continue
        days = sorted(by_day)
        kgs = [float(by_day[d]["weight_kg"]) for d in days]
        low, span = min(kgs), max(kgs) - min(kgs)
        width, height = SPARK_WIDTH - 4, SPARK_HEIGHT - 4           # 2 px of air for the stroke and the end dot
        xy = [(2 + width * (d - days[0]) / (days[-1] - days[0]),
               2 + height * (1 - (kg - low) / span if span else 0.5)) for d, kg in zip(days, kgs, strict=True)]
        out.append({"name": name, "points": " ".join(f"{x:.1f},{y:.1f}" for x, y in xy),
                    "end_x": round(xy[-1][0], 1), "end_y": round(xy[-1][1], 1),
                    "first_kg": kgs[0], "last_kg": kgs[-1], "delta": round(kgs[-1] - kgs[0], 1),
                    "since": by_day[days[0]]["set_on"], "width": SPARK_WIDTH, "height": SPARK_HEIGHT})
    return out
