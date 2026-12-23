# web/program_calendar.py
"""The active program on a calendar (FEAT-15): the month grid and the .ics file.

Pure: the dates come from `web.training_days.session_calendar`, the sessions
from `queries.program.get_program_weeks`. The .ics is written by hand to
RFC 5545 and is only ever downloaded: a feed to subscribe to would need a URL
that works without a login.
"""

import calendar
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta

from complexes import prescription_label
from web.training_days import session_calendar, too_few_weekdays
from web.units import fmt_weight


def why_no_dates(program: dict, weekdays: list[int]) -> str:
    """Why the program has no calendar, or "" when it has one."""
    if program["status"] == "draft":
        return "This program is a draft. It gets its dates when you activate it, because week 1 starts that day."
    if program["status"] != "active":
        return "Only the program you are training now has a calendar, and this one is no longer active."
    if not program.get("start_date"):
        return "This program has no start date."
    if not weekdays:
        return "Your profile names no training days, so the sessions have no dates."
    if too_few_weekdays(program, weekdays):
        return (f"This program trains {program['sessions_per_week']} days a week and your profile names only "
                f"{len(weekdays)} training day{'s' if len(weekdays) != 1 else ''}.")
    return ""


def dated_sessions(program: dict, weeks: list[dict], weekdays: list[int]) -> tuple[list[tuple[date, dict]], list[dict]]:
    """([(date, session)] in date order, the sessions without a date — a max
    test beyond the week's training days)."""
    day_of: Callable[[int, int], date | None] = session_calendar(program, weekdays)
    dated, undated = [], []
    for session in (s for w in weeks for s in w["sessions"]):
        day = day_of(session["week_number"], session["day_number"])
        if day is None:
            undated.append(session)
        else:
            dated.append((day, session))
    return sorted(dated, key=lambda d: (d[0], d[1]["day_number"])), undated


def month_grids(dated: list[tuple[date, dict]], today: date) -> list[dict]:
    """One grid per month from the first session to the last: {"title", "weeks":
    [[{"date", "today", "sessions"} or None for a day of another month] × 7]}."""
    if not dated:
        return []
    by_day: dict[date, list[dict]] = {}
    for day, session in dated:
        by_day.setdefault(day, []).append(session)
    first, last = dated[0][0], dated[-1][0]
    months = []
    year, month = first.year, first.month
    while (year, month) <= (last.year, last.month):
        weeks = [[{"date": d, "today": d == today, "sessions": by_day.get(d, [])} if d.month == month else None
                  for d in week] for week in calendar.Calendar().monthdatescalendar(year, month)]
        months.append({"title": f"{date(year, month, 1):%B %Y}", "weeks": weeks})
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return months


def _text(value: object) -> str:
    """An RFC 5545 TEXT value (3.3.11)."""
    out = str(value).replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
    return out.replace("\r\n", "\\n").replace("\n", "\\n").replace("\r", "\\n")


def _fold(line: str) -> str:
    """Lines are at most 75 octets; a longer one continues after CRLF + space
    (3.1). Never inside a multi-byte character."""
    pieces, piece, size = [], "", 0
    for char in line:
        width = len(char.encode())
        if size + width > 75:
            pieces.append(piece)
            piece, size = " ", 1
        piece, size = piece + char, size + width
    return "\r\n".join([*pieces, piece])


def exercise_line(exercise: dict) -> str:
    """"Snatch 5×2 @ 80 kg (78%)", in the viewer's unit; the RPE with no load."""
    line = f"{exercise['exercise_name']} {prescription_label(exercise)}"
    kg, pct, rpe = (exercise.get(k) for k in ("absolute_weight_kg", "intensity_pct", "rpe_target"))
    if kg:
        line += f" @ {fmt_weight(kg)}"
    if pct:
        line += f" ({float(pct):g}%)"
    if not kg and rpe:
        line += f" @ RPE {float(rpe):g}"
    return line + (", warm-up" if exercise.get("is_warmup") else "")


def build_ics(program: dict, dated: list[tuple[date, dict]], now: datetime) -> str:
    """One all-day event per session. The UID names (program, week, day), so
    importing the file again updates the events instead of doubling them."""
    stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Oly Agent//Training calendar//EN", "CALSCALE:GREGORIAN",
             "METHOD:PUBLISH", f"X-WR-CALNAME:{_text(program['name'])}"]
    for day, s in dated:
        week, number = s["week_number"], s["day_number"]
        lines += [
            "BEGIN:VEVENT",
            f"UID:program-{program['id']}-w{week}-d{number}@oly-agent",
            f"DTSTAMP:{stamp}",
            f"DTSTART;VALUE=DATE:{day:%Y%m%d}",
            f"DTEND;VALUE=DATE:{day + timedelta(days=1):%Y%m%d}",
            f"SUMMARY:{_text(s.get('session_label') or f'Week {week}, day {number}')}",
            "DESCRIPTION:" + _text("\n".join([f"Week {week}, day {number}", *map(exercise_line, s["exercises"])])),
            "TRANSP:TRANSPARENT",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return "".join(_fold(line) + "\r\n" for line in lines)
