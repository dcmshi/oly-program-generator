# web/training_days.py
"""The athlete's training weekdays (UX-25), `exercise_preferences.prefs.training_weekdays`,
and the calendar day each session of a running program falls on.

Display only: the planner never reads them. Weekdays are Python's, Monday = 0.
"""

from collections.abc import Callable, Iterable
from datetime import date, timedelta

WEEKDAYS = [("Mon", 0), ("Tue", 1), ("Wed", 2), ("Thu", 3), ("Fri", 4), ("Sat", 5), ("Sun", 6)]


def training_weekdays(values: object) -> list[int]:
    """The valid weekdays among stored or submitted values, sorted, each once."""
    if not isinstance(values, Iterable) or isinstance(values, (str, bytes, dict)):
        return []
    known = {str(n): n for _, n in WEEKDAYS}
    return sorted({known[str(v)] for v in values if str(v) in known})


def too_few_weekdays(program: dict, weekdays: list[int]) -> bool:
    """Weekdays are chosen, but the program trains more often than that: no dates."""
    return 0 < len(weekdays) < program["sessions_per_week"]


def session_calendar(program: dict, weekdays: list[int]) -> Callable[[int, int], date | None]:
    """`(week, day)` → the session's date, or None.

    A program week is the seven days from `start_date` + 7 × (week − 1), as the
    dashboard counts them, so day N is the N-th chosen weekday from there on: a
    Mon / Wed / Fri athlete who activates on a Wednesday trains day 1 that day
    and day 3 on the Monday after. Only an active program has dates: a draft's
    start moves to the day it is activated."""
    start = program.get("start_date")
    if program.get("status") != "active" or not start or not weekdays or too_few_weekdays(program, weekdays):
        return lambda week, day: None
    first = date.fromisoformat(start) if isinstance(start, str) else start
    offsets = sorted((weekday - first.weekday()) % 7 for weekday in weekdays)

    def session_day(week: int, day: int) -> date | None:
        if not 1 <= day <= len(offsets):          # e.g. a max test added after the week's sessions
            return None
        return first + timedelta(days=7 * (week - 1) + offsets[day - 1])
    return session_day
