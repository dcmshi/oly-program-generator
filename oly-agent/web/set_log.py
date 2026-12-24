# web/set_log.py
"""Per-set logging (FEAT-9) and the video link (FEAT-16): what the log form's
set rows mean, and what the exercise row derives from them. No database here.

A set is kg × reps attempted, plus how many reps were made. Marking is optional:
an unmarked set stores no makes. Once any set of the exercise is marked, the
unmarked ones count as made, because an athlete between sets marks the misses.

The exercise row (`training_log_exercises`) is derived on every save:
- `sets_completed` / `reps_per_set`: the sets done and the reps attempted in each;
- `make_rate`: reps made ÷ reps attempted, NULL when no set was marked;
- `weight_kg`: the top made set, i.e. the heaviest with at least one rep not
  missed. With every set missed it is the heaviest tried, and the make rate of 0
  keeps it from being promoted to a max.
"""

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from web.formparse import MAX_REASONABLE_FLOAT, parse_float, parse_int
from web.units import entered_kg, shown_weight

from shared.exercise_mapping import NON_COMP_LIFT_NAME_RE

MAX_SET_ROWS = 30              # set rows one exercise can carry; a longer entry is logged as a whole
MAX_ATTEMPT_ROWS = 6           # blank rows a max attempt opens with
VIDEO_URL_MAX_CHARS = 500      # training_log_exercises.video_url

MISS_TYPE_LABELS: dict[str, str] = {
    "pressed_out":   "Pressed out",
    "forward":       "Lost forward",
    "behind":        "Lost behind",
    "no_pull_under": "Didn't get under",
    "not_recovered": "Caught, not stood up",
    "missed_clean":  "Missed the clean",
    "missed_jerk":   "Clean good, missed the jerk",
}
# The types that can happen to each lift. The clean & jerk offers no forward /
# behind: nothing would say which half was lost.
MISS_TYPES_BY_LIFT: dict[str, tuple[str, ...]] = {
    "snatch": ("forward", "behind", "pressed_out", "no_pull_under", "not_recovered"),
    "clean": ("forward", "no_pull_under", "not_recovered"),
    "jerk": ("forward", "behind", "pressed_out"),
    "clean_and_jerk": ("missed_clean", "missed_jerk", "no_pull_under", "not_recovered", "pressed_out"),
}


class LogEntryError(ValueError):
    """An entry that can't be stored as typed; the message is for the athlete."""


@dataclass(frozen=True)
class LoggedSet:
    weight_kg: float
    reps: int                      # attempted
    makes: int | None = None       # None: not marked
    miss_type: str | None = None


def miss_lift(exercise_name: str | None) -> str | None:
    """The MISS_TYPES_BY_LIFT key for an exercise, or None for one whose misses
    have no kind worth recording (squats, pulls, presses, accessories). A complex
    goes by its lifts: "Snatch Pull + Snatch" is a snatch."""
    lifts = [part.lower() for part in (exercise_name or "").split("+") if not NON_COMP_LIFT_NAME_RE.search(part)]
    has = {word for word in ("snatch", "clean", "jerk") if any(word in part for part in lifts)}
    if "snatch" in has:
        return "snatch"
    if {"clean", "jerk"} <= has:
        return "clean_and_jerk"
    return next(iter(has), None)


def miss_options(exercise_name: str | None) -> list[tuple[str, str]]:
    return [(t, MISS_TYPE_LABELS[t]) for t in MISS_TYPES_BY_LIFT.get(miss_lift(exercise_name) or "", ())]


# ── Reading the form ──────────────────────────────────────────────────────────

def entered_sets(form: dict, exercise_name: str | None, *shown_kg) -> list[LoggedSet] | None:
    """The sets a form states, or None when it logs the exercise as a whole (no
    `by_set`: every form from before FEAT-9, and "✓ As prescribed").

    Rows are `set_<n>_weight` / `_reps` / `_result` (made, missed, skipped or
    blank) and, for a miss, `_made` (reps still made; blank means all but one,
    the usual way a double or triple ends) and `_miss`. A row with neither a
    weight nor reps, or marked skipped, is no set. `shown_kg` are the loads the
    form displayed, for `entered_kg`. Raises `LogEntryError`."""
    if not form.get("by_set"):
        return None
    numbers = sorted({int(m.group(1)) for key in form if (m := re.fullmatch(r"set_(\d{1,3})_reps", key))})
    allowed = {value for value, _ in miss_options(exercise_name)}
    sets: list[LoggedSet] = []
    for n in numbers:
        raw = {k: (form.get(f"set_{n}_{k}") or "").strip() for k in ("weight", "reps", "result", "made", "miss")}
        no_load = not raw["weight"]
        if raw["result"] == "skipped" or (no_load and (not raw["reps"] or form.get("needs_load"))):
            continue
        weight = entered_kg(parse_float(raw["weight"]), form.get("unit"), *shown_kg) if raw["weight"] else 0.0
        if weight is None or not 0 <= weight < MAX_REASONABLE_FLOAT:
            raise LogEntryError(f"Set {n}: that weight isn't a number the log can store")
        reps = parse_int(raw["reps"], lo=1, hi=999)
        if reps is None:
            raise LogEntryError(f"Set {n}: enter its reps, or mark it not done")
        makes, miss = None, None
        if raw["result"] == "made":
            makes = reps
        elif raw["result"] == "missed":
            makes = parse_int(raw["made"], lo=0, hi=reps - 1) if raw["made"] else reps - 1
            if makes is None:
                raise LogEntryError(f"Set {n}: a missed set has fewer reps made than its {reps}")
            miss = raw["miss"] if raw["miss"] in allowed else None
        sets.append(LoggedSet(weight, reps, makes, miss))
    if not sets:
        raise LogEntryError("Enter at least one set, or untick “Log set by set”")
    if len(sets) > MAX_SET_ROWS:
        raise LogEntryError(f"An exercise can be logged in at most {MAX_SET_ROWS} sets")
    return sets


def entered_video_url(form: dict) -> str | None:
    """The form's video link: http(s) with a host, or None when blank. It is
    only ever shown as a link, never fetched or embedded. A user name in it is
    refused ("https://youtube.com@elsewhere" reads as another site)."""
    url = (form.get("video_url") or "").strip()
    if not url:
        return None
    if len(url) > VIDEO_URL_MAX_CHARS:
        raise LogEntryError(f"The video link is too long (at most {VIDEO_URL_MAX_CHARS} characters)")
    try:
        parts = urlsplit(url)
        ok = parts.scheme in ("http", "https") and bool(parts.hostname) and "@" not in parts.netloc
    except ValueError:
        ok = False
    if not ok or "\\" in url or any(c.isspace() or not c.isprintable() for c in url):
        raise LogEntryError("The video link must be a web address starting with https:// or http://")
    return url


# ── What the exercise row derives ─────────────────────────────────────────────

def made_of(sets: list[LoggedSet]) -> tuple[int, int] | None:
    """(reps made, reps attempted), or None when no set was marked."""
    if all(s.makes is None for s in sets):
        return None
    return sum(s.reps if s.makes is None else s.makes for s in sets), sum(s.reps for s in sets)


def make_rate(sets: list[LoggedSet]) -> float | None:
    made = made_of(sets)
    return made[0] / made[1] if made else None


def top_weight(sets: list[LoggedSet]) -> float:
    """The heaviest set with a rep made (an unmarked set counts), else the heaviest tried."""
    return max((s.weight_kg for s in sets if s.makes != 0), default=max(s.weight_kg for s in sets))


# ── Showing them ──────────────────────────────────────────────────────────────

def stored_sets(entry: dict | None) -> list[LoggedSet]:
    """The entry's sets, in order, from the `sets` JSON the queries select."""
    return [LoggedSet(float(s["weight_kg"]), s["reps"], s["makes"], s["miss_type"])
            for s in (entry or {}).get("sets") or []]


def _result(s: LoggedSet) -> str:
    if s.makes is None:
        return ""
    return "made" if s.makes == s.reps else "missed"


def set_rows(sets: list[LoggedSet], unit: str) -> list[dict[str, str]]:
    """The form rows for logged sets."""
    return [{"weight": f"{shown_weight(s.weight_kg, unit):g}" if s.weight_kg else "", "reps": str(s.reps),
             "result": _result(s), "made": str(s.makes) if _result(s) == "missed" else "",
             "miss": s.miss_type or ""} for s in sets]


def blank_rows(n: int) -> list[dict[str, str]]:
    """A max attempt's rows: singles still to load."""
    return [{"weight": "", "reps": "1", "result": "", "made": "", "miss": ""} for _ in range(n)]


def whole_entry_sets(sets_completed, reps_per_set, weight_kg, rate=None) -> list[LoggedSet]:
    """An entry logged as a whole (or a prescription), as the sets it stands
    for; none when it has no reps or too many sets. A rate of all or nothing
    says which sets were made, one in between doesn't."""
    reps = list(reps_per_set or [])
    if len(reps) == 1:
        reps *= int(sets_completed or 1)
    if len(reps) > MAX_SET_ROWS:
        return []
    known = float(rate) if rate is not None and float(rate) in (0.0, 1.0) else None
    return [LoggedSet(float(weight_kg or 0), r, None if known is None else round(known * r)) for r in reps]


def sets_csv(entry: dict) -> str:
    """The CSV cell, in kg: "100x2 made; 105x2 1/2 made (Lost forward); 110x1 missed"."""
    out = []
    for s in stored_sets(entry):
        text = f"{s.weight_kg:g}x{s.reps}"
        if s.makes is not None:
            text += " made" if s.makes == s.reps else f" {s.makes}/{s.reps} made" if s.makes else " missed"
        out.append(text + (f" ({MISS_TYPE_LABELS.get(s.miss_type, s.miss_type)})" if s.miss_type else ""))
    return "; ".join(out)
