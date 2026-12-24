# web/queries/log_session.py
"""DB queries for session logging, and the log page's view of them."""

from dataclasses import dataclass
from datetime import date, timedelta

from competition_day import warmup_plan
from web.formparse import MAX_REASONABLE_FLOAT, parse_text
from web.formparse import parse_float as _float  # noqa: F401 (WEB-L4)
from web.formparse import parse_int as _int
from web.options import FIELD_BOUNDS, LOG_MAKE_RATE_PCT_RANGE, LOG_RPE_RANGE, MAX_KG, MAX_LOG_SETS
from web.set_log import (
    MAX_ATTEMPT_ROWS,
    MAX_SET_ROWS,
    LoggedSet,
    blank_rows,
    entered_sets,
    entered_video_url,
    made_of,
    make_rate,
    miss_options,
    set_rows,
    stored_sets,
    top_weight,
    whole_entry_sets,
)
from web.units import entered_kg, shown_weight

from shared.constants import EXERCISE_NAME_MAX_CHARS, LB_PER_KG, MAX_LOG_BACKFILL_DAYS
from shared.exercise_mapping import is_competition_lift, is_warmup_set, lift_family

# BUG-49: a logged max attempt this many times the current max (or, with none
# recorded, the prescribed attempt) is a typo or the wrong unit — pounds typed
# as kilos is 2.2× — so it is logged but not promoted. The maxes form still
# takes it from an athlete who means it.
MAX_PROMOTION_RATIO = 1.25

# An entry's per-set rows (FEAT-9) as a `sets` column: a JSON list in set order,
# NULL when it was logged as a whole. For any query whose training_log_exercises
# is aliased `tle`; `web.set_log.stored_sets` reads it.
SETS_COLUMN = """(
            SELECT json_agg(json_build_object('weight_kg', s.weight_kg, 'reps', s.reps, 'makes', s.makes,
                                              'miss_type', s.miss_type) ORDER BY s.set_number)
            FROM training_log_sets s WHERE s.log_exercise_id = tle.id
        ) AS sets"""


def _bounded(v, bounds) -> float | None:
    """`parse_float`, then None outside the form's [lo, hi] (BUG-22): the log
    form's min/max are client-side only, and a crafted rpe of 100 or make rate
    of 1000 % overflowed its NUMERIC column into a 500."""
    f = _float(v)
    lo, hi = bounds
    return f if f is not None and lo <= f <= hi else None


def _rpe(v) -> float | None:
    return _bounded(v, LOG_RPE_RANGE)


def _make_rate(v) -> float | None:
    """The form's 0–100 % as the 0–1 fraction the column stores."""
    pct = _bounded(v, LOG_MAKE_RATE_PCT_RANGE)
    return pct / 100.0 if pct is not None else None


def shown_makes(make_rate, reps) -> tuple[int, int] | None:
    """A stored make rate as (made, attempted) over the logged reps — out of
    100 when no reps were stored; None when no make rate was logged."""
    if make_rate is None:
        return None
    total = sum(reps or []) or 100
    return round(float(make_rate) * total), total


def _entered_make_rate(form: dict, reps: list[int], stored: dict | None = None) -> float | None:
    """The 0–1 make rate a form states (UX-43).

    The page asks "made __ of __"; `makes` blank means not logged (NULL, never
    100 %), `attempts` blank means the reps entered. More makes than attempts is
    dropped like any out-of-range value. Resubmitting the pair the page showed
    for `stored` keeps its rate exactly. A form without `makes` is an older one
    and sends `make_rate` in per cent."""
    if "makes" not in form:
        return _make_rate(form.get("make_rate"))
    makes = _int(form.get("makes"), lo=0)
    attempts = _int(form.get("attempts"), lo=1) or sum(reps)
    if makes is None or makes > attempts:
        return None
    if stored and (makes, attempts) == shown_makes(stored.get("make_rate"), stored.get("reps_per_set")):
        return float(stored["make_rate"])
    return makes / attempts if attempts else None


def _entered_weight(form: dict, *shown_kg) -> float | None:
    """The form's load in kg: `weight_kg` is in the form's `unit` (UX-28)."""
    return _weight(entered_kg(_weight(form.get("weight_kg")), form.get("unit"), *shown_kg))


def _entered_numbers(form: dict, sets: list[LoggedSet] | None, *shown_kg, stored: dict | None = None) -> tuple:
    """(sets_completed, reps_per_set, weight_kg, make_rate) for the exercise row:
    derived from its sets when it was logged set by set, else as typed.

    sets_completed and weight_kg are NOT NULL — a blank Sets or Weight field
    (bodyweight accessory) must default, not 500 on the constraint (WEB-M5).
    Weight 0 = unloaded; sets default to the number of rep entries."""
    if sets:
        return len(sets), [s.reps for s in sets], top_weight(sets), make_rate(sets)
    reps = _parse_reps(form.get("reps_per_set"))
    return (_sets(form.get("sets_completed")) or len(reps) or 1, reps or None,
            _entered_weight(form, *shown_kg) or 0.0, _entered_make_rate(form, reps, stored))


def _weight(v) -> float | None:
    """A load in kg: None when blank, unparseable or negative (BUG-50). No
    MAX_KG here — a leg press can pass it, and `maybe_promote_max` holds a
    promoted max to it."""
    return _bounded(v, (0.0, MAX_REASONABLE_FLOAT))


def _sets(v) -> int | None:
    return _int(v, lo=1, hi=MAX_LOG_SETS)


def _bodyweight(form: dict) -> float | None:
    """The form's bodyweight, typed in its `unit`, as kg."""
    b = FIELD_BOUNDS["bodyweight_kg"]
    return _bounded(entered_kg(_float(form.get("bodyweight")), form.get("unit")), (b["min"], b["max"]))


def _parse_reps(raw) -> list[int]:
    """Parse the comma-separated reps field into a bounded int list.

    Entries outside 1..999 invalidate the whole list — a huge Python int parses
    fine but overflows the INT[] column into a 500 (audit3-L2).
    """
    try:
        reps = [int(r.strip()) for r in (raw or "").strip().split(",") if r.strip()]
    except (ValueError, AttributeError):
        return []
    if any(r < 1 or r > 999 for r in reps):
        return []
    return reps


def _parse_log_date(form: dict, today: date | None = None) -> date:
    """Parse the submitted log date, clamping out-of-range values to today.

    A training log can't be in the future and shouldn't be absurdly far in the
    past — an unparseable or out-of-window date (e.g. a typo'd '3000-01-01')
    falls back to today rather than being stored as-is (W-L7).

    `today` is the ATHLETE's local today (W-L5): clamping against the server's
    calendar re-dated a valid athlete-local date to yesterday for anyone east
    of the server (WEB-M2).
    """
    today = today or date.today()
    log_date_str = form.get("log_date") or str(today)
    try:
        parsed = date.fromisoformat(log_date_str)
    except ValueError:
        return today
    earliest = today - timedelta(days=MAX_LOG_BACKFILL_DAYS)
    if parsed > today or parsed < earliest:
        return today
    return parsed


async def get_session_with_exercises(conn, session_id: int) -> dict | None:
    from web.async_db import async_fetch_all, async_fetch_one
    session = await async_fetch_one(
        conn,
        """
        SELECT ps.id, ps.week_number, ps.day_number, ps.session_label,
               ps.estimated_duration_minutes, ps.focus_area, ps.program_id,
               gp.name AS program_name, gp.athlete_id,
               a.exercise_preferences -> 'prefs' ->> 'warmups' AS warmups
        FROM program_sessions ps
        JOIN generated_programs gp ON gp.id = ps.program_id
        JOIN athletes a ON a.id = gp.athlete_id
        WHERE ps.id = $1
        """,
        session_id,
    )
    if not session:
        return None

    exercises = await async_fetch_all(
        conn,
        """
        SELECT id, exercise_order, exercise_name, sets, reps,
               intensity_pct, intensity_reference, absolute_weight_kg, rest_seconds, rpe_target,
               is_max_attempt, selection_rationale, complex_id, notes
        FROM session_exercises
        WHERE session_id = $1
        ORDER BY exercise_order
        """,
        session_id,
    )
    session = dict(session)
    session["exercises"] = exercises
    return session


async def get_existing_log(conn, session_id: int) -> dict | None:
    from web.async_db import async_fetch_one
    # ORDER BY id: deterministic if legacy duplicate rows exist (WEB-L3)
    return await async_fetch_one(
        conn,
        "SELECT * FROM training_logs WHERE session_id = $1 ORDER BY id LIMIT 1",
        session_id,
    )


async def get_exercise_log_entry(conn, tle_id: int, log_id: int) -> dict | None:
    """Scoped by log_id — the caller has ownership-checked the log, so a
    sequential tle_id belonging to another athlete must not be returned (WEB-H1)."""
    from web.async_db import async_fetch_one
    return await async_fetch_one(
        conn,
        f"""
        SELECT id, session_exercise_id, exercise_name, sets_completed,
               reps_per_set, weight_kg, rpe, make_rate, technical_notes,
               prescribed_weight_kg, weight_deviation_kg, rpe_deviation, video_url,
               {SETS_COLUMN}
        FROM training_log_exercises tle
        WHERE id = $1 AND log_id = $2
        """,
        tle_id, log_id,
    )


async def update_exercise_log(conn, tle_id: int, form: dict, log_id: int):
    """Update a training_log_exercises row from form values, recomputing deviations.

    Scoped by log_id so a tle_id belonging to another athlete's log cannot be modified.
    The per-set rows are replaced with the form's: an entry saved as a whole has
    none. A form without the video field (an older tab) leaves the link alone.
    """
    from web.async_db import async_execute, async_fetch_one

    rpe = _rpe(form.get("rpe"))

    # Fetch stored prescribed values to recompute deviations
    existing = await async_fetch_one(
        conn,
        f"""
        SELECT exercise_name, prescribed_weight_kg, session_exercise_id, weight_kg, make_rate, reps_per_set, video_url,
               {SETS_COLUMN}
        FROM training_log_exercises tle WHERE id = $1 AND log_id = $2
        """,
        tle_id, log_id,
    )
    if not existing:
        return              # removed, or another log's: its sets must not be touched either
    prescribed_weight = float(existing["prescribed_weight_kg"]) if existing["prescribed_weight_kg"] else None
    shown_kg = (*(s.weight_kg for s in stored_sets(existing)), existing["weight_kg"], prescribed_weight)
    sets = entered_sets(form, existing["exercise_name"], *shown_kg)
    video_url = entered_video_url(form) if "video_url" in form else existing["video_url"]
    sets_completed, reps_per_set, weight_kg, rate = _entered_numbers(
        form, sets, existing["weight_kg"], prescribed_weight, stored=existing)
    prescribed_rpe = None
    if existing["session_exercise_id"]:
        se = await async_fetch_one(
            conn,
            "SELECT rpe_target FROM session_exercises WHERE id = $1",
            existing["session_exercise_id"],
        )
        if se and se["rpe_target"] is not None:
            prescribed_rpe = float(se["rpe_target"])

    weight_deviation = round(weight_kg - prescribed_weight, 2) if (weight_kg and prescribed_weight) else None
    rpe_deviation = round(rpe - prescribed_rpe, 1) if (rpe and prescribed_rpe) else None

    await async_execute(
        conn,
        """
        UPDATE training_log_exercises
        SET sets_completed = $1, reps_per_set = $2, weight_kg = $3, rpe = $4,
            make_rate = $5, technical_notes = $6,
            weight_deviation_kg = $7, rpe_deviation = $8, video_url = $9
        WHERE id = $10 AND log_id = $11
        """,
        sets_completed,
        reps_per_set,
        weight_kg, rpe, rate,
        form.get("technical_notes") or None,
        weight_deviation, rpe_deviation, video_url,
        tle_id, log_id,
    )
    # after the UPDATE, whose row lock makes a double submit wait its turn
    await async_execute(conn, "DELETE FROM training_log_sets WHERE log_exercise_id = $1", tle_id)
    if sets:
        await insert_sets(conn, tle_id, sets)


async def insert_sets(conn, tle_id: int, sets: list[LoggedSet]):
    """Store an entry's sets, numbered in order. The caller owns the entry."""
    from web.async_db import async_execute
    await async_execute(
        conn,
        """
        INSERT INTO training_log_sets (log_exercise_id, set_number, weight_kg, reps, makes, miss_type)
        SELECT $1, n, weight_kg, reps, makes, miss::miss_type
        FROM unnest($2::int[], $3::numeric[], $4::int[], $5::int[], $6::text[]) AS t(n, weight_kg, reps, makes, miss)
        """,
        tle_id, list(range(1, len(sets) + 1)), [s.weight_kg for s in sets], [s.reps for s in sets],
        [s.makes for s in sets], [s.miss_type for s in sets],
    )


async def get_log_by_id(conn, log_id: int) -> dict | None:
    from web.async_db import async_fetch_one
    return await async_fetch_one(conn, "SELECT * FROM training_logs WHERE id = $1", log_id)


async def delete_exercise_log(conn, tle_id: int, log_id: int) -> bool:
    """Remove an entry. When that leaves the session's log with nothing in it,
    the log goes too (True): the first save created it (UX-17), so undoing a
    mistaken tap must not leave the session counted as trained, or closed to a
    swap, a regenerate and a re-dose."""
    from web.async_db import async_execute, async_fetch_one
    await async_execute(
        conn,
        "DELETE FROM training_log_exercises WHERE id = $1 AND log_id = $2",
        tle_id, log_id,
    )
    emptied = await async_fetch_one(
        conn,
        """
        DELETE FROM training_logs tl
        WHERE tl.id = $1 AND tl.session_id IS NOT NULL
          AND num_nonnulls(tl.overall_rpe, tl.session_duration_minutes, tl.bodyweight_kg,
                           tl.sleep_quality, tl.stress_level, tl.athlete_notes) = 0
          AND NOT EXISTS (SELECT 1 FROM training_log_exercises WHERE log_id = tl.id)
        RETURNING tl.id
        """,
        log_id,
    )
    return emptied is not None


async def get_logged_exercises(conn, log_id: int) -> list[dict]:
    from web.async_db import async_fetch_all
    return await async_fetch_all(
        conn,
        f"""
        SELECT id, session_exercise_id, exercise_name, sets_completed,
               reps_per_set, weight_kg, rpe, make_rate, technical_notes,
               prescribed_weight_kg, weight_deviation_kg, rpe_deviation, video_url,
               {SETS_COLUMN}
        FROM training_log_exercises tle
        WHERE log_id = $1
        ORDER BY id
        """,
        log_id,
    )


async def create_session_log(conn, athlete_id: int, session_id: int, form: dict, today: date | None = None) -> int:
    from web.async_db import async_execute_returning

    log_date = _parse_log_date(form, today)

    # ON CONFLICT: a double-submit race (two INSERTs past the existence check)
    # updates the row instead of raising on the partial unique index (WEB-L3).
    return await async_execute_returning(
        conn,
        """
        INSERT INTO training_logs
            (athlete_id, session_id, log_date, overall_rpe,
             session_duration_minutes, bodyweight_kg, sleep_quality,
             stress_level, athlete_notes)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
        ON CONFLICT (session_id) WHERE session_id IS NOT NULL DO UPDATE
            SET log_date = EXCLUDED.log_date,
                overall_rpe = EXCLUDED.overall_rpe,
                session_duration_minutes = EXCLUDED.session_duration_minutes,
                bodyweight_kg = EXCLUDED.bodyweight_kg,
                sleep_quality = EXCLUDED.sleep_quality,
                stress_level = EXCLUDED.stress_level,
                athlete_notes = EXCLUDED.athlete_notes
        RETURNING id
        """,
        athlete_id,
        session_id,
        log_date,
        _rpe(form.get("overall_rpe")),
        _int(form.get("duration"), lo=1),
        _bodyweight(form),
        # CHECK (BETWEEN 1 AND 5) — out-of-range stores NULL, not a 500 (audit2-L3)
        _int(form.get("sleep_quality"), lo=1, hi=5),
        _int(form.get("stress_level"), lo=1, hi=5),
        form.get("notes") or None,
    )


@dataclass(frozen=True)
class MaxAttempt:
    """What a logged max attempt did to the athlete's max: `promoted`, or a lift
    too far above `reference_kg` to believe (BUG-49), which the page asks the
    athlete to confirm."""
    exercise_name: str
    weight_kg: float
    reference_kg: float | None      # the previous max, or the prescribed attempt when none was recorded
    promoted: bool
    first: bool = False             # no max was recorded for the lift before


async def maybe_promote_max(
    conn, athlete_id: int, session_exercise_id: int, weight_kg: float, log_date: date,
    make_rate: float | None = None,
) -> MaxAttempt | None:
    """If this session exercise is a max attempt, upsert athlete_maxes when weight is a new PR.

    Every later program's kg loads come from that row, so a weight is promoted
    only when it was plausibly lifted (BUG-12): not when the logged make rate is
    0 (a miss — None means "not logged" and still promotes), not above `MAX_KG`
    (the bound the maxes form applies; the log form has none, so 1050 typed for
    105.0 went in), and not above `MAX_PROMOTION_RATIO` × the current max
    (BUG-49). `log_date` is the training log's date, not the server's today.
    None when there is nothing to tell: no max attempt, a miss, or no PR.
    """
    from web.async_db import async_fetch_one
    from web.queries.program import _write_athlete_max

    if not weight_kg or weight_kg <= 0:
        return None
    if make_rate is not None and make_rate <= 0:
        return None

    se = await async_fetch_one(
        conn,
        "SELECT exercise_id, is_max_attempt, exercise_name, absolute_weight_kg FROM session_exercises WHERE id = $1",
        session_exercise_id,
    )
    if not se or not se["is_max_attempt"] or not se["exercise_id"]:
        return None

    exercise_id = se["exercise_id"]

    current = await async_fetch_one(
        conn,
        "SELECT weight_kg FROM athlete_maxes WHERE athlete_id = $1 AND exercise_id = $2 AND max_type = 'current'",
        athlete_id, exercise_id,
    )
    if current and float(current["weight_kg"]) >= weight_kg:
        return None

    raw_reference = current["weight_kg"] if current else se.get("absolute_weight_kg")
    reference = float(raw_reference) if raw_reference else None
    plausible = weight_kg <= MAX_KG and (reference is None or weight_kg <= reference * MAX_PROMOTION_RATIO)
    if plausible:
        await _write_athlete_max(
            conn, athlete_id, exercise_id, weight_kg, log_date,
            notes="Auto-promoted from max testing session", source="max_test",
        )
    return MaxAttempt(se.get("exercise_name") or "this lift", weight_kg, reference, plausible, first=not current)


async def ensure_session_log(conn, athlete_id: int, session_id: int, log_date: date) -> dict:
    """The session's training log, created on the first exercise save (UX-17).

    An existing log comes back unchanged — `create_session_log` would blank its
    RPE and wellness. The no-op update locks the row until the request commits,
    so a double-tapped "As prescribed" waits here and then sees the first tap's
    entry instead of adding a second."""
    from web.async_db import async_fetch_one
    row = await async_fetch_one(
        conn,
        """
        INSERT INTO training_logs (athlete_id, session_id, log_date)
        VALUES ($1, $2, $3)
        ON CONFLICT (session_id) WHERE session_id IS NOT NULL DO UPDATE
            SET log_date = training_logs.log_date
        RETURNING *
        """,
        athlete_id, session_id, log_date,
    )
    if row is None:
        raise RuntimeError(f"no training log came back for session {session_id}")
    return row


# ── The log page's view ───────────────────────────────────────────────────────

def _number(v) -> str:
    """A form value: "" for none / 0, no trailing ".0"."""
    return f"{float(v):g}" if v else ""


def prescribed_form(ex: dict) -> dict[str, str]:
    """The form "✓ As prescribed" stands for: the row's own sets, reps and load,
    in kg. No RPE and no make rate — the tap measures neither, and the target
    stored as the actual RPE would read as a deviation of 0 (NULL is skipped)."""
    return {
        "sets_completed": str(ex["sets"]),
        "reps_per_set": ",".join([str(ex["reps"])] * int(ex["sets"])),
        "weight_kg": _number(ex.get("absolute_weight_kg")),
    }


def blank_fields(unit: str) -> dict:
    """The extra-exercise form's values, and the keys every other form has. It has
    no `sets`, so it asks for no set by set: log the extra, then edit it."""
    return {"unit": unit, **dict.fromkeys(
        ("sets_completed", "reps_per_set", "weight_kg", "rpe", "makes", "attempts", "notes", "video_url"), ""),
        "by_set": False, "needs_load": False, "sets": [], "miss_options": []}


def prescription_fields(ex: dict, unit: str) -> dict:
    """The Edit form's starting values for an exercise not logged yet. RPE starts
    blank, or saving a changed weight would store the target as the athlete's. A
    max attempt's set rows start without a load: only the attempts taken count."""
    weight = ex.get("absolute_weight_kg")
    whole = prescribed_form(ex)
    attempts = bool(ex.get("is_max_attempt"))
    rows = (blank_rows(max(MAX_ATTEMPT_ROWS, min(int(ex["sets"]), MAX_SET_ROWS))) if attempts else
            set_rows(whole_entry_sets(ex["sets"], _parse_reps(whole["reps_per_set"]), weight), unit))
    return {**blank_fields(unit), **whole,
            "weight_kg": _number(shown_weight(weight, unit)) if weight else "",
            "needs_load": attempts, "sets": rows, "miss_options": miss_options(ex["exercise_name"])}


def entry_fields(tle: dict, unit: str) -> dict:
    """The Edit form's starting values for a logged entry."""
    logged = stored_sets(tle)
    makes = made_of(logged) if logged else shown_makes(tle.get("make_rate"), tle.get("reps_per_set"))
    weight = tle.get("weight_kg")
    sets = logged or whole_entry_sets(tle.get("sets_completed"), tle.get("reps_per_set"), weight, tle.get("make_rate"))
    return {
        "unit": unit,
        "sets_completed": str(tle.get("sets_completed") or ""),
        "reps_per_set": ",".join(str(r) for r in tle.get("reps_per_set") or []),
        "weight_kg": _number(shown_weight(weight, unit)) if weight else "",
        "rpe": _number(tle.get("rpe")),
        "makes": str(makes[0]) if makes else "",
        "attempts": str(makes[1]) if makes else "",
        "notes": tle.get("technical_notes") or "",
        "video_url": tle.get("video_url") or "",
        "by_set": bool(logged),
        "needs_load": False,
        "sets": set_rows(sets, unit),
        "miss_options": miss_options(tle.get("exercise_name")),
    }


def warmup_ramps(session: dict) -> dict[int, list[dict]]:
    """FEAT-14: session exercise id → warm-up sets up to that row's load, for
    the first working row of each competition-lift family.

    Only for an athlete who warms up on their own (`prefs.warmups` = own): the
    other programs write the warm-ups as rows. `competition_day`'s ladder runs
    from 50 % of the max to just under the working load. A family with a
    written warm-up row, and a max-test session, already have theirs."""
    exercises = session.get("exercises") or []
    if session.get("warmups") != "own" or any(ex.get("is_max_attempt") for ex in exercises):
        return {}
    ramps: dict[int, list[dict]] = {}
    seen: set[str] = set()
    for ex in exercises:
        ref, pct, kg = ex.get("intensity_reference"), ex.get("intensity_pct"), ex.get("absolute_weight_kg")
        family = lift_family(ref)
        if family is None or family in seen or ex.get("complex_id") or not is_competition_lift(ex["exercise_name"], ref):
            continue
        if not pct or not kg:
            continue
        seen.add(family)
        if is_warmup_set(ref, pct):
            continue
        lift = "snatch" if family == "snatch" else "clean_and_jerk"
        best = float(kg) / (float(pct) / 100)
        ramps[ex["id"]] = [w for w in warmup_plan(lift, best, float(kg)) if w["kg"] < float(kg)]
    return ramps


def shown_bodyweight(log: dict | None, unit: str) -> str:
    """The logged bodyweight for the form, to 0.1 in either unit."""
    kg = (log or {}).get("bodyweight_kg")
    if not kg:
        return ""
    return _number(round(float(kg) * LB_PER_KG, 1) if unit == "lb" else kg)


def entry_view(tle: dict, unit: str) -> dict:
    return {**tle, "sets": stored_sets(tle), "video_url": tle.get("video_url"), "fields": entry_fields(tle, unit)}


def log_view(session: dict | None, logged: list[dict], unit: str) -> dict:
    """What the log page shows: one row per prescribed exercise with its logged
    entries, then the entries that belong to no row (extras, or everything once
    the program is deleted)."""
    exercises = (session or {}).get("exercises") or []
    ramps = warmup_ramps(session) if session else {}
    entries = [entry_view(tle, unit) for tle in logged]
    rows = []
    for ex in exercises:
        ref = ex.get("intensity_reference")
        rows.append({
            **ex,
            "entries": [t for t in entries if t.get("session_exercise_id") == ex["id"]],
            "fields": prescription_fields(ex, unit),
            "ramp": ramps.get(ex["id"]),
            "is_warmup": is_competition_lift(ex["exercise_name"], ref) and is_warmup_set(ref, ex.get("intensity_pct")),
        })
    ids = {ex["id"] for ex in exercises}
    return {
        "rows": rows,
        "extras": [t for t in entries if t.get("session_exercise_id") not in ids],
        "done": sum(1 for r in rows if r["entries"]),
        "unit": unit,
        "blank": blank_fields(unit),
    }


async def update_session_log(conn, log_id: int, form: dict, today: date | None = None):
    """Update an existing training_log row with new form values."""
    from web.async_db import async_execute

    log_date = _parse_log_date(form, today)

    await async_execute(
        conn,
        """
        UPDATE training_logs
        SET log_date = $1, overall_rpe = $2, session_duration_minutes = $3,
            bodyweight_kg = $4, sleep_quality = $5, stress_level = $6,
            athlete_notes = $7
        WHERE id = $8
        """,
        log_date,
        _rpe(form.get("overall_rpe")),
        _int(form.get("duration"), lo=1),
        _bodyweight(form),
        _int(form.get("sleep_quality"), lo=1, hi=5),
        _int(form.get("stress_level"), lo=1, hi=5),
        form.get("notes") or None,
        log_id,
    )


async def create_exercise_log(conn, log_id: int, form: dict) -> int:
    """Insert a new training_log_exercises row, with its sets when the form logs
    them one by one. Returns the new row id."""
    from web.async_db import async_execute_returning, async_fetch_one

    se_id = _int(form.get("session_exercise_id"))
    if se_id is not None:
        # The id comes from the client — only link it when it actually belongs
        # to this log's session, else a fabricated/cross-tenant reference lands
        # in the FK and skews deviation/make-rate stats (WEB-L9).
        linked = await async_fetch_one(
            conn,
            """
            SELECT 1 FROM session_exercises se
            JOIN training_logs tl ON tl.session_id = se.session_id
            WHERE se.id = $1 AND tl.id = $2
            """,
            se_id, log_id,
        )
        if linked is None:
            se_id = None
    # VARCHAR(200) NOT NULL — the input is `required` client-side, so this is
    # the server-side mirror: truncate instead of an asyncpg 22001 → 500, and
    # name the row instead of storing a blank one (WEB-L12).
    exercise_name = parse_text(form.get("exercise_name"), EXERCISE_NAME_MAX_CHARS,
                               default="Unnamed exercise")
    rpe = _rpe(form.get("rpe"))
    prescribed_weight = _weight(form.get("prescribed_weight_kg"))    # always kg, whatever the form's unit
    sets = entered_sets(form, exercise_name, prescribed_weight)
    sets_completed, reps_per_set, weight_kg, rate = _entered_numbers(form, sets, prescribed_weight)
    # a hidden field the client fills — bounded like rpe, or the deviation
    # overflows rpe_deviation NUMERIC(3,1)
    prescribed_rpe = _rpe(form.get("prescribed_rpe"))

    weight_deviation = round(weight_kg - prescribed_weight, 2) if (weight_kg and prescribed_weight) else None
    rpe_deviation = round(rpe - prescribed_rpe, 1) if (rpe and prescribed_rpe) else None

    tle_id = await async_execute_returning(
        conn,
        """
        INSERT INTO training_log_exercises
            (log_id, session_exercise_id, exercise_name, sets_completed,
             reps_per_set, weight_kg, rpe, make_rate, technical_notes,
             prescribed_weight_kg, weight_deviation_kg, rpe_deviation, video_url)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
        RETURNING id
        """,
        log_id, se_id, exercise_name,
        sets_completed,
        reps_per_set,
        weight_kg, rpe, rate,
        form.get("technical_notes") or None,
        prescribed_weight, weight_deviation, rpe_deviation, entered_video_url(form),
    )
    if sets:
        await insert_sets(conn, tle_id, sets)
    return tle_id
