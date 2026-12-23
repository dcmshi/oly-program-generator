# web/queries/dashboard.py
"""DB queries for the dashboard."""

from datetime import date, timedelta


def _f(v):
    return float(v) if v is not None else None


async def get_athlete_timezone(conn, athlete_id: int) -> str:
    """The athlete's IANA timezone (defaults to 'UTC')."""
    from web.async_db import async_fetch_one
    row = await async_fetch_one(
        conn, "SELECT timezone FROM athletes WHERE id = $1", athlete_id
    )
    return (row["timezone"] if row else None) or "UTC"


async def get_training_weekdays(conn, athlete_id: int) -> list[int]:
    """The weekdays the athlete trains on (UX-25; Monday = 0), [] when none are chosen."""
    from web.async_db import async_fetch_one
    from web.training_days import training_weekdays
    row = await async_fetch_one(
        conn, "SELECT exercise_preferences -> 'prefs' -> 'training_weekdays' AS days FROM athletes WHERE id = $1",
        athlete_id)
    return training_weekdays(row["days"] if row else None)


async def get_active_program(conn, athlete_id: int) -> dict | None:
    from web.async_db import async_fetch_one
    return await async_fetch_one(
        conn,
        """
        SELECT id, name, phase, status, start_date, duration_weeks, sessions_per_week,
               rationale, generation_params
        FROM generated_programs
        WHERE athlete_id = $1 AND status IN ('active', 'draft')
        ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END,
                 -- model-eval drafts (eval/model_baseline names them "[baseline: …]")
                 -- never stand in for the athlete's program (QA-1)
                 (name LIKE '%[baseline:%'),
                 created_at DESC
        LIMIT 1
        """,
        athlete_id,
    )


async def get_program_to_replace(conn, athlete_id: int, program_id: int) -> dict | None:
    """{"name", "unlogged"} of the active program that activating `program_id`
    would supersede, for the confirm (UX-29); None when there is none."""
    from web.async_db import async_fetch_one
    return await async_fetch_one(
        conn,
        """
        SELECT gp.name,
               (SELECT COUNT(*) FROM program_sessions ps
                 WHERE ps.program_id = gp.id
                   AND NOT EXISTS (SELECT 1 FROM training_logs tl WHERE tl.session_id = ps.id)) AS unlogged
        FROM generated_programs gp
        WHERE gp.athlete_id = $1 AND gp.status = 'active' AND gp.id <> $2
        ORDER BY gp.created_at DESC
        LIMIT 1
        """,
        athlete_id, program_id,
    )


async def get_unlogged_sessions(conn, program_id: int) -> list[dict]:
    """The program's sessions with no training log, in program order (UX-18)."""
    from web.async_db import async_fetch_all
    return await async_fetch_all(
        conn,
        """
        SELECT ps.id, ps.week_number, ps.day_number
        FROM program_sessions ps
        WHERE ps.program_id = $1
          AND NOT EXISTS (SELECT 1 FROM training_logs tl WHERE tl.session_id = ps.id)
        ORDER BY ps.week_number, ps.day_number
        """,
        program_id,
    )


async def get_saved_session_count(conn, program_id: int) -> int:
    """Sessions stored with at least one exercise — a draft's progress (UX-15)."""
    from web.async_db import async_fetch_one
    row = await async_fetch_one(
        conn,
        """
        SELECT COUNT(DISTINCT ps.id) AS n FROM program_sessions ps
        JOIN session_exercises se ON se.session_id = ps.id
        WHERE ps.program_id = $1
        """,
        program_id,
    )
    return int(row["n"]) if row else 0


async def get_current_week_sessions(conn, program_id: int, week_number: int) -> list[dict]:
    from web.async_db import async_fetch_all
    return await async_fetch_all(
        conn,
        """
        SELECT ps.id, ps.day_number, ps.session_label, ps.estimated_duration_minutes,
               ps.focus_area, tl.id AS log_id, tl.overall_rpe
        FROM program_sessions ps
        LEFT JOIN training_logs tl ON tl.session_id = ps.id
        WHERE ps.program_id = $1 AND ps.week_number = $2
        ORDER BY ps.day_number
        """,
        program_id, week_number,
    )


async def get_adherence(conn, program_id: int, week_number: int) -> dict:
    from web.async_db import async_fetch_one
    # a session has at most one log (migration 0007), so the join doesn't multiply rows
    row = await async_fetch_one(
        conn,
        """
        SELECT COUNT(*) AS prescribed, COUNT(tl.id) AS logged
        FROM program_sessions ps
        LEFT JOIN training_logs tl ON tl.session_id = ps.id
        WHERE ps.program_id = $1 AND ps.week_number <= $2
        """,
        program_id, week_number,
    ) or {}
    p = row.get("prescribed", 0)
    n_logged = row.get("logged", 0)
    # Clamped like the goal-progress and lift-ratio gauges: logging more sessions
    # than prescribed otherwise rendered a bar wider than its own track.
    pct = min(100, round(n_logged / p * 100)) if p else 0
    return {"prescribed": p, "logged": n_logged, "pct": pct}


def _recorded(maxes: list[dict]) -> dict[str, float]:
    """{exercise: kg} of the recorded rows of `queries.program.get_athlete_maxes`;
    its estimates never count as a max here."""
    return {m["exercise_name"]: float(m["weight_kg"]) for m in maxes if not m.get("is_estimated")}


async def get_lift_ratios(conn, athlete_id: int, maxes: list[dict] | None = None) -> list[dict]:
    """Compute key lift ratios vs. expected ranges. Returns [] if insufficient maxes.
    `maxes`: `get_athlete_maxes`' rows when the caller has them (PERF-13)."""
    from web.async_db import async_fetch_one

    if maxes is not None:
        kg = _recorded(maxes)
        row = {"snatch": kg.get("Snatch"), "cj": kg.get("Clean & Jerk"), "back_squat": kg.get("Back Squat"),
               "front_squat": kg.get("Front Squat"), "clean": kg.get("Clean")}
    else:
        row = await async_fetch_one(
            conn,
            """
            SELECT
                MAX(CASE WHEN e.name = 'Snatch'       THEN am.weight_kg END) AS snatch,
                MAX(CASE WHEN e.name = 'Clean & Jerk' THEN am.weight_kg END) AS cj,
                MAX(CASE WHEN e.name = 'Back Squat'   THEN am.weight_kg END) AS back_squat,
                MAX(CASE WHEN e.name = 'Front Squat'  THEN am.weight_kg END) AS front_squat,
                MAX(CASE WHEN e.name = 'Clean'        THEN am.weight_kg END) AS clean
            FROM athlete_maxes am
            JOIN exercises e ON e.id = am.exercise_id
            WHERE am.athlete_id = $1 AND am.max_type = 'current'
              AND e.name IN ('Snatch', 'Clean & Jerk', 'Back Squat', 'Front Squat', 'Clean')
            """,
            athlete_id,
        )
    if not row:
        return []

    snatch      = _f(row["snatch"])
    cj          = _f(row["cj"])
    back_squat  = _f(row["back_squat"])
    front_squat = _f(row["front_squat"])
    clean       = _f(row["clean"]) or cj  # fall back to C&J if clean not recorded separately

    from shared.constants import LIFT_RATIO_NEAR_TOLERANCE

    # bar_min/max define the visual scale; target_low/high are the expected range
    _CHECKS = [
        ("Snatch / C&J",        snatch,      cj,         0.80, 0.83, 0.60, 1.00,
         "Snatch is lagging — technique or snatch-specific strength may be limiting",
         "C&J may be holding back total — check jerk technique or clean strength"),
        ("Back Squat / Snatch", back_squat,  snatch,     1.35, 1.55, 1.00, 2.50,
         "Squat strength may be limiting the snatch",
         "Strength is not converting to the snatch — technique is likely the limiter"),
        ("Front Squat / Clean", front_squat, clean,      1.10, 1.20, 0.80, 1.60,
         "Front squat strength may be limiting the clean",
         "Clean is technique-limited relative to front squat strength"),
        ("Back Squat / C&J",   back_squat,  cj,         1.20, 1.30, 0.90, 1.80,
         "Squat strength may be limiting the clean & jerk",
         "Strength is not converting to the C&J — check jerk or clean technique"),
    ]

    def _pct(v, lo, hi):
        return max(0, min(100, round((v - lo) / (hi - lo) * 100)))

    results = []
    for label, num, den, t_lo, t_hi, b_lo, b_hi, low_msg, high_msg in _CHECKS:
        if num is None or den is None or den == 0:
            continue
        value = round(num / den, 2)
        if value < t_lo * (1 - LIFT_RATIO_NEAR_TOLERANCE):
            status, message = "low", low_msg
        elif value < t_lo:
            status, message = "near_low", "Just below the expected range"
        elif value > t_hi * (1 + LIFT_RATIO_NEAR_TOLERANCE):
            status, message = "high", high_msg
        elif value > t_hi:
            status, message = "near_high", "Just above the expected range"
        else:
            status, message = "ok", "Within the expected range"
        results.append({
            "label":            label,
            "value":            value,
            "target_low":       t_lo,
            "target_high":      t_hi,
            "status":           status,
            "message":          message,
            "numerator_kg":     num,
            "denominator_kg":   den,
            "value_pct":        _pct(value, b_lo, b_hi),
            "target_low_pct":   _pct(t_lo,  b_lo, b_hi),
            "target_width_pct": _pct(t_hi,  b_lo, b_hi) - _pct(t_lo, b_lo, b_hi),
        })
    return results


async def _athlete_today(conn, athlete_id: int, today: date | None) -> date:
    """`today` if the caller has it, else the athlete's local today — never
    the server's calendar, which is a day off for anyone across midnight (BUG-22)."""
    if today is not None:
        return today
    from shared.timeutil import today_in_tz
    return today_in_tz(await get_athlete_timezone(conn, athlete_id))


async def get_goal_progress(conn, athlete_id: int, today: date | None = None,
                            maxes: list[dict] | None = None) -> dict | None:
    """Return goal + current maxes merged into a single progress dict, or None.
    `days_to_comp` counts from the athlete's local `today`; `maxes` as in
    `get_lift_ratios`."""
    from web.async_db import async_fetch_one

    goal = await async_fetch_one(
        conn,
        """
        SELECT goal, competition_date, competition_name,
               target_snatch_kg, target_cj_kg
        FROM athlete_goals
        WHERE athlete_id = $1 AND is_active = TRUE
        ORDER BY priority DESC, id DESC
        LIMIT 1
        """,
        athlete_id,
    )
    if not goal:
        return None

    if maxes is not None:
        kg = _recorded(maxes)
        row = {"snatch": kg.get("Snatch"), "cj": kg.get("Clean & Jerk")}
    else:
        row = await async_fetch_one(
            conn,
            """
            SELECT
                MAX(CASE WHEN e.name = 'Snatch'       THEN am.weight_kg END) AS snatch,
                MAX(CASE WHEN e.name = 'Clean & Jerk' THEN am.weight_kg END) AS cj
            FROM athlete_maxes am
            JOIN exercises e ON e.id = am.exercise_id
            WHERE am.athlete_id = $1 AND am.max_type = 'current'
              AND e.name IN ('Snatch', 'Clean & Jerk')
            """,
            athlete_id,
        )

    snatch_cur = _f(row["snatch"]) if row else None
    cj_cur     = _f(row["cj"])     if row else None
    snatch_tgt = _f(goal["target_snatch_kg"])
    cj_tgt     = _f(goal["target_cj_kg"])

    def _bar(cur, tgt):
        if cur is None or tgt is None or tgt == 0:
            return None
        return {"current": cur, "target": tgt,
                "gap": round(tgt - cur, 1),
                "pct": min(100, round(cur / tgt * 100))}

    days_to_comp = None
    if goal["competition_date"]:
        today = await _athlete_today(conn, athlete_id, today)
        days_to_comp = (goal["competition_date"] - today).days

    goal_labels = {
        "general_strength": "General Strength",
        "competition_prep": "Competition Prep",
        "technique_focus":  "Technique Focus",
    }

    return {
        "goal":             goal["goal"],
        "goal_label":       goal_labels.get(goal["goal"], goal["goal"].replace("_", " ").title()),
        "competition_date": goal["competition_date"],
        "competition_name": goal["competition_name"],
        "days_to_comp":     days_to_comp,
        "snatch":           _bar(snatch_cur, snatch_tgt),
        "cj":               _bar(cj_cur, cj_tgt),
        "has_targets":      snatch_tgt is not None or cj_tgt is not None,
    }


async def get_warnings(conn, athlete_id: int, today: date | None = None) -> list[str]:
    """Recent-load warnings over the last 14 days of the athlete's calendar."""
    from web.async_db import async_fetch_all
    warnings = []
    cutoff = await _athlete_today(conn, athlete_id, today) - timedelta(days=14)

    recent_logs = await async_fetch_all(
        conn,
        """
        SELECT log_date, overall_rpe, sleep_quality, stress_level
        FROM training_logs
        WHERE athlete_id = $1 AND log_date >= $2
        ORDER BY log_date DESC
        """,
        athlete_id, cutoff,
    )
    for log in recent_logs:
        d = log["log_date"].strftime("%b %d") if hasattr(log["log_date"], "strftime") else str(log["log_date"])
        if log["overall_rpe"] and float(log["overall_rpe"]) >= 9.0:
            warnings.append(f"High session RPE ({log['overall_rpe']}) on {d}")
        if log["sleep_quality"] and int(log["sleep_quality"]) <= 2:
            warnings.append(f"Poor sleep (quality {log['sleep_quality']}/5) on {d}")
        if log["stress_level"] and int(log["stress_level"]) >= 4:
            warnings.append(f"High stress (level {log['stress_level']}/5) on {d}")

    # Either metric qualifies a row and each warning is gated on its OWN
    # sample count — gating on rpe alone hid make-rate-only warnings, and the
    # worst-case 0% make rate slipped the falsy check (audit5 web-M1, mirrors
    # the log.py AGT-L5/audit3-L1 fix)
    ex_stats = await async_fetch_all(
        conn,
        """
        SELECT tle.exercise_name,
               AVG(tle.rpe_deviation) AS avg_rpe_dev,
               AVG(tle.make_rate) AS avg_make_rate,
               COUNT(tle.rpe_deviation) AS rpe_samples,
               COUNT(tle.make_rate) AS make_rate_samples
        FROM training_log_exercises tle
        JOIN training_logs tl ON tl.id = tle.log_id
        WHERE tl.athlete_id = $1 AND tl.log_date >= $2
          AND (tle.rpe IS NOT NULL OR tle.make_rate IS NOT NULL)
        GROUP BY tle.exercise_name
        HAVING COUNT(tle.rpe_deviation) >= 2 OR COUNT(tle.make_rate) >= 2
        """,
        athlete_id, cutoff,
    )
    for ex in ex_stats:
        if ex["rpe_samples"] >= 2 and ex["avg_rpe_dev"] is not None and float(ex["avg_rpe_dev"]) > 1.5:
            warnings.append(f"{ex['exercise_name']}: avg RPE +{float(ex['avg_rpe_dev']):.1f} above target")
        if ex["make_rate_samples"] >= 2 and ex["avg_make_rate"] is not None and float(ex["avg_make_rate"]) < 0.70:
            warnings.append(f"{ex['exercise_name']}: make rate {float(ex['avg_make_rate'])*100:.0f}% — consider reducing intensity")

    return warnings
