# web/roster.py
"""The coach page's roster rows (FEAT-18): what `queries.coach.get_roster_data`
read, turned into one row per athlete. No DB.

The numbers mean what they mean elsewhere: the current week and "sessions
behind" as on the dashboard, a session's planned day as on the program page
(`training_days`), make rate, RPE deviation and their trends as in the block
outcome (`feedback`), over the active program so far.
"""

from collections import defaultdict
from datetime import date, timedelta

from feedback import _compute_trend
from web.queries.program import is_resumable, stopped_reason
from web.routers.dashboard import _as_date, _current_week
from web.training_days import session_calendar, training_weekdays

from shared.constants import MAKE_RATE_TREND_THRESHOLD, RPE_TREND_THRESHOLD, TREND_MIN_VALUES, TREND_WINDOW
from shared.exercise_mapping import COMP_LIFT_REFS
from shared.timeutil import today_in_tz

ADHERENCE_DAYS = 14


def _plural(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


def recent_adherence(program: dict, sessions: list[dict], weekdays: list[int], today: date) -> dict | None:
    """{"prescribed", "logged", "pct"} of the sessions that fell due in the last
    `ADHERENCE_DAYS` days, today's not counted yet; None when none did.

    A session is due on its planned day when the athlete chose training
    weekdays, else at the end of its program week."""
    planned = session_calendar(program, weekdays)
    start = _as_date(program["start_date"])
    since = today - timedelta(days=ADHERENCE_DAYS)
    due = [s for s in sessions
           if since <= (planned(s["week_number"], s["day_number"])
                        or start + timedelta(days=7 * s["week_number"] - 1)) < today]
    if not due:
        return None
    logged = sum(1 for s in due if s["logged"])
    return {"prescribed": len(due), "logged": logged, "pct": round(logged / len(due) * 100)}


def _metric(values: list[float], threshold: float) -> dict | None:
    """{"avg", "trend"}; None when nothing was logged, trend None while there is
    too little to read one from (`_compute_trend` calls that "stable")."""
    if not values:
        return None
    trend = _compute_trend(values[-TREND_WINDOW:], threshold=threshold) if len(values) >= TREND_MIN_VALUES else None
    return {"avg": sum(values) / len(values), "trend": trend}


def _draft_flag(draft: dict) -> str:
    if not is_resumable(draft):
        return "Draft waiting to be activated"
    if not (draft.get("rationale") or "").strip():
        # no rationale yet: a run that raised and one still going look the same
        return "Draft unfinished: still generating, or stopped"
    return f"Draft stopped: {stopped_reason(draft)}"


def _row(athlete: dict, person: dict, active: dict | None, draft: dict | None, sessions: dict[int, list[dict]],
         entries: list[dict], flagged: set[tuple[int, int, int]], today: date) -> dict:
    flags: list[str] = []
    row = {**athlete, "program": active, "draft": draft, "week": None, "adherence": None,
           "make_rate": None, "rpe": None, "last_log": person.get("last_log"), "meet": None, "flags": flags}

    if active:
        own = sessions[active["id"]]
        week = _current_week(active["start_date"], active["duration_weeks"], today)
        unlogged = [s for s in own if not s["logged"]]
        behind = sum(1 for s in unlogged if s["week_number"] < week)
        row["week"] = week
        row["adherence"] = recent_adherence(active, own, training_weekdays(person.get("training_weekdays")), today)
        row["make_rate"] = _metric([float(e["make_rate"]) for e in entries if e["make_rate"] is not None
                                    and e["intensity_reference"] in COMP_LIFT_REFS], MAKE_RATE_TREND_THRESHOLD)
        row["rpe"] = _metric([float(e["rpe"]) - float(e["rpe_target"]) for e in entries
                              if e["rpe"] is not None and e["rpe_target"] is not None], RPE_TREND_THRESHOLD)
        if own and not unlogged:
            flags.append("Block finished: complete it")
        elif unlogged and today >= _as_date(active["start_date"]) + timedelta(weeks=active["duration_weeks"]):
            flags.append(f"Block over with {_plural(len(unlogged), 'session')} unlogged")
        elif behind:
            flags.append(f"{_plural(behind, 'session')} behind")

    for program in filter(None, (active, draft)):
        # a flagged session already trained has nothing left to review
        n = sum(1 for s in sessions[program["id"]]
                if not s["logged"] and (program["id"], s["week_number"], s["day_number"]) in flagged)
        if n:
            flags.append(f"{_plural(n, 'session')} to review" + (" in the draft" if program is draft else ""))
    if draft:
        flags.append(_draft_flag(draft))
    elif not active:
        flags.append("No active program")

    meet = person.get("competition_date")
    if meet and meet >= today:
        days = (meet - today).days
        row["meet"] = {"date": meet, "name": person.get("competition_name"), "days": days, "weeks": days // 7}
    return row


def build_roster(athletes: list[dict], data: dict) -> list[dict]:
    """One row per linked athlete, most flags first, then by name."""
    people = {p["id"]: p for p in data["people"]}
    programs = {(p["athlete_id"], p["status"]): p for p in data["programs"]}
    sessions: dict[int, list[dict]] = defaultdict(list)
    for s in data["sessions"]:
        sessions[s["program_id"]].append(s)
    entries: dict[int, list[dict]] = defaultdict(list)
    for e in data["entries"]:
        entries[e["program_id"]].append(e)
    flagged = {(f["program_id"], f["week_number"], f["day_number"]) for f in data["flagged"]}

    rows = []
    for a in athletes:
        person = people.get(a["id"], {})
        active, draft = programs.get((a["id"], "active")), programs.get((a["id"], "draft"))
        if active and draft and draft["id"] < active["id"]:
            draft = None           # left behind by the program that came after it
        rows.append(_row(a, person, active, draft, sessions, entries[active["id"]] if active else [], flagged,
                         today_in_tz(person.get("timezone"))))
    return sorted(rows, key=lambda r: (-len(r["flags"]), r["name"].lower(), r["id"]))
