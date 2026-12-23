# oly-agent/audit_repair.py
"""Which sessions an audit-driven repair regenerates, and when to keep one (GEN-2).

The first slice of AGENT-2: only the two `error` classes the audit finds
reliably — an empty / missing slot (`slots`) and a week whose competition-lift
volume is far off the plan (`weekly_volume`). Citation and drift findings wait
for coach labels (AGENT-0c). Pure functions; the orchestrator runs the round
(`orchestrator._repair_from_audit`, through `week_scheduler.regenerate_slots`).
"""

from __future__ import annotations

from program_audit import comp_reps

from shared.constants import AUDIT_REPAIR_MAX_SESSIONS

REPAIRABLE_CHECKS = ("slots", "weekly_volume")


def _error_key(f: dict) -> tuple:
    return (f.get("check"), f.get("week"), f.get("day"), f.get("exercise"))


def error_keys(report: dict | None) -> set[tuple]:
    return {_error_key(f) for f in (report or {}).get("findings") or [] if f.get("severity") == "error"}


def repair_targets(report: dict | None, sessions: list[dict], plans: list,
                   max_sessions: int = AUDIT_REPAIR_MAX_SESSIONS) -> list[tuple[int, int, str]]:
    """[(week, day, note)] to regenerate, slots first, at most ``max_sessions``.

    A volume error names a week; the session regenerated is the one in that
    week furthest (relatively) from its own rep target, and the note says
    which way to move."""
    findings = [f for f in (report or {}).get("findings") or []
                if f.get("severity") == "error" and f.get("check") in REPAIRABLE_CHECKS]
    by_slot = {(s.get("week"), s.get("day")): s for s in sessions}
    targets: list[tuple[int, int, str]] = []
    seen: set[tuple[int, int]] = set()

    def add(week: int, day: int, note: str) -> None:
        if (week, day) not in seen and len(targets) < max_sessions:
            seen.add((week, day))
            targets.append((week, day, note))

    for f in findings:
        if f["check"] == "slots" and f.get("week") is not None and f.get("day") is not None:
            add(f["week"], f["day"], "This session was stored empty: the earlier attempt failed. Generate it in full.")
    for f in findings:
        if f["check"] != "weekly_volume" or f.get("week") is None:
            continue
        worst, worst_off = None, 0.0
        for p in plans:
            if p.week != f["week"] or not p.rep_target:
                continue
            reps = comp_reps((by_slot.get((p.week, p.day)) or {}).get("exercises") or [])
            off = (reps - p.rep_target) / p.rep_target
            if worst is None or abs(off) > abs(worst_off):
                worst, worst_off = p, off
        if worst is not None:
            direction = "fewer" if worst_off > 0 else "more"
            add(worst.week, worst.day,
                f"The program audit found week {f['week']}'s competition-lift volume off the plan "
                f"({f.get('message')}). This session is the furthest from its own target of "
                f"{worst.rep_target} competition-lift reps; prescribe {direction} competition-lift reps, "
                f"close to that target.")
    return targets


def accept(before: dict | None, after: dict | None) -> bool:
    """Keep a repair only when it removed an error and added none (AGENT-2)."""
    if after is None:
        return False
    b, a = error_keys(before), error_keys(after)
    return len(a) < len(b) and a <= b
