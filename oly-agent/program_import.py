# oly-agent/program_import.py
"""Import a coach's program file from text (FEAT-5) — the web's entry to the
CSV and Markdown importers (`import_program_csv`, `import_program_md`).

Same parsers, the same `write_program`, the same "previous import of this
file" rule as the CLIs; only the input is text instead of a path. Two modes:

- ``train``: a draft to train (CSV or Markdown) — activate it from its page.
- ``history``: CSV only — a completed program with a training log per
  session and its outcome computed, dated so its last week ended a week ago
  (the CLI's ``--log-as-completed``), so it feeds Previous Program, Recent
  Training and the phase decision.

psycopg2 throughout; the web calls it in a thread on a dedicated connection.
"""

from __future__ import annotations

import csv
import io
import re
from datetime import date, timedelta
from pathlib import PurePath

import import_program_csv as csvi
import import_program_md as mdi
import program_store

from shared.constants import EXERCISE_NAME_MAX_CHARS, STORABLE_INTENSITY_PCT_MAX, STORABLE_PROGRAM_WEEKS_MAX
from shared.db import fetch_all

KINDS = ("csv", "md")
MODES = ("train", "history")
IMPORT_MAX_BYTES = 512 * 1024
_SOURCE = {"csv": "csv_import", "md": mdi.SOURCE}
SESSION_LABEL_MAX_CHARS = 200     # program_sessions.session_label VARCHAR(200)
MAX_COUNT = 10_000                # sets, reps, day numbers: far past any program, far inside INT


class ImportRefused(ValueError):
    """The file can't be imported as asked (bad format, mode, or a previous import)."""


def detect_kind(filename: str) -> str | None:
    suffix = PurePath(filename or "").suffix.lower()
    if suffix == ".csv":
        return "csv"
    if suffix in (".md", ".markdown", ".txt"):
        return "md"
    return None


def parse(kind: str, text: str):
    """The parsed program; ImportRefused with the parser's reason on a bad
    file, or with what the database would reject (BUG-43)."""
    if kind not in KINDS:
        raise ImportRefused(f"Unknown file kind {kind!r}")
    _refuse_nul("The file", text)
    try:
        program = (csvi.parse_program_csv(list(csv.reader(io.StringIO(text)))) if kind == "csv"
                   else mdi.parse_program_md(text))
    except (ValueError, csv.Error) as e:
        raise ImportRefused(f"Couldn't read the file: {e}") from e
    check_storable(kind, program)
    return program


def exit_unless_storable(kind: str, program) -> None:
    """The CLIs' check, before they touch the database: the reason and exit
    code 1 instead of a constraint error's traceback (BUG-43)."""
    try:
        check_storable(kind, program)
    except ImportRefused as e:
        raise SystemExit(str(e)) from e


def _refuse_nul(what: str, value: str) -> None:
    if chr(0) in value:           # Postgres text can't hold one; psycopg2 raises a bare ValueError
        raise ImportRefused(f"{what} contains a NUL character — export it again as plain text.")


def check_storable(kind: str, program) -> None:
    """Refuse what a DB constraint would reject at the INSERT, so a clean
    preview means the import works: a 17-week sheet used to preview fine and
    then fail with a 500 (BUG-43)."""
    label_fn = csvi.session_label if kind == "csv" else mdi.md_session_label
    weeks = len(program.weeks)
    if weeks > STORABLE_PROGRAM_WEEKS_MAX:
        raise ImportRefused(f"The file has {weeks} weeks; a program holds at most {STORABLE_PROGRAM_WEEKS_MAX}. "
                            "Split it into two files.")
    if not program.sessions:
        raise ImportRefused("The file has no training days (“Day 1”, “Day 2”, …).")
    seen: set[tuple[int, int]] = set()
    for week, day in program.sessions:
        where = f"Week {week.number}, day {day.number}"
        if day.number > MAX_COUNT:
            raise ImportRefused(f"{where}: the day number is out of range.")
        if (week.number, day.number) in seen:
            raise ImportRefused(f"{where} appears twice — number each day of a week once.")
        seen.add((week.number, day.number))
        if len(label_fn(week, day)) > SESSION_LABEL_MAX_CHARS:
            raise ImportRefused(f"{where}: the week or day heading is over {SESSION_LABEL_MAX_CHARS} characters.")
        for ex in day.exercises:
            name = ex.exercise_name
            if len(name) > EXERCISE_NAME_MAX_CHARS:
                raise ImportRefused(f"{where}: an exercise name is over {EXERCISE_NAME_MAX_CHARS} characters "
                                    f"(“{name[:40]}…”).")
            # NaN fails the comparison too
            if ex.intensity_pct is not None and not 0 < ex.intensity_pct <= STORABLE_INTENSITY_PCT_MAX:
                raise ImportRefused(f"{where}, {name}: {ex.intensity_pct:g}% isn't a usable intensity.")
            if not (1 <= ex.sets <= MAX_COUNT and 1 <= ex.reps <= MAX_COUNT):
                raise ImportRefused(f"{where}, {name}: {ex.sets} sets of {ex.reps} is out of range.")


def _title_weeks(filename: str) -> int | None:
    m = re.match(r"^(\d+)-Week", PurePath(filename).stem, re.I)
    return int(m.group(1)) if m else None


def preview(conn, athlete_id: int, kind: str, text: str, filename: str) -> dict:
    """What an import would write — no writes."""
    _refuse_nul("The file name", filename)
    program = parse(kind, text)
    lookup = program_store.exercise_lookup(conn)
    unmapped = (csvi.resolve_catalogue_ids if kind == "csv" else mdi.resolve_ids)(program, lookup)
    return {
        "kind": kind, "weeks": len(program.weeks), "sessions": len(program.sessions),
        "sessions_per_week": program.sessions_per_week,
        "rows": sum(len(d.exercises) for _w, d in program.sessions),
        "unmapped": sorted(set(unmapped)),
        "previous": csvi.find_previous_import(conn, athlete_id, PurePath(filename).name, source=_SOURCE[kind]),
        "default_name": (csvi.DEFAULT_NAME if kind == "csv" and filename.lower().startswith("general strength")
                         # cut to fit the confirm form's 200-character name
                         else f"{PurePath(filename).stem[:180]} (imported)"),
    }


def _refuse_if_logged_by_hand(conn, program_ids: list[int]) -> None:
    """`delete_import` removes the training logs too — right for a history
    import (it wrote them), wrong for a program the athlete has been logging."""
    rows = fetch_all(conn, """
        SELECT gp.id FROM generated_programs gp
        WHERE gp.id = ANY(%s)
          AND NOT (gp.status = 'completed' AND gp.generation_params->>'source' = 'csv_import')
          AND EXISTS (SELECT 1 FROM program_sessions ps JOIN training_logs tl ON tl.session_id = ps.id
                      WHERE ps.program_id = gp.id)""", (program_ids,))
    if rows:
        raise ImportRefused(f"Program {rows[0]['id']} from this file has training logs; replacing it would "
                            "delete them. Delete it from the program list instead (that keeps the logs), "
                            "then import again.")


def import_program(conn, athlete_id: int, kind: str, text: str, filename: str, *, name: str, phase: str,
                   mode: str = "train", replace: bool = False, today: date | None = None) -> int:
    """Write the program; returns its id. A previous import of the same file is
    refused unless ``replace`` (which deletes it, logs detached — like the CLI)."""
    if mode not in MODES:
        raise ImportRefused(f"Unknown mode {mode!r}")
    if mode == "history" and kind != "csv":
        raise ImportRefused("Only a CSV sheet can be imported as completed history")
    _refuse_nul("The file name", filename)
    _refuse_nul("The program name", name)
    program = parse(kind, text)
    source_name = PurePath(filename).name
    previous = csvi.find_previous_import(conn, athlete_id, source_name, source=_SOURCE[kind])
    if previous and not replace:
        raise ImportRefused(f"This file was already imported (program {', '.join(map(str, previous))}). "
                            "Tick “replace” to import it again.")
    if previous:
        _refuse_if_logged_by_hand(conn, previous)
        csvi.delete_import(conn, previous)
    today = today or date.today()
    if mode == "history":
        return csvi.write_program(
            conn, athlete_id, program, name=name, phase=phase,
            start_date=today - timedelta(days=7 * len(program.weeks)), source_name=source_name,
            log_as_completed=True, make_rate=1.0)
    if kind == "csv":
        return csvi.write_program(
            conn, athlete_id, program, name=name, phase=phase, start_date=today, source_name=source_name,
            log_as_completed=False, make_rate=1.0, status="draft")
    return csvi.write_program(
        conn, athlete_id, program, name=name, phase=phase, start_date=today, source_name=source_name,
        log_as_completed=False, make_rate=1.0, status="draft", source=mdi.SOURCE,
        label_fn=mdi.md_session_label, rationale=mdi.md_rationale(program, source_name, _title_weeks(filename)),
        resolve_fn=mdi.resolve_ids)
