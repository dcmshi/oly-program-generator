# oly-agent/redose.py
"""Re-dose the unlogged sessions of a running program, in code (FEAT-4, GEN-3).

Two triggers, one shape of change (``RowChange``: a session_exercises row's
new intensity %, sets and kg):

- ``redose_for_maxes`` (FEAT-4): a max changed mid-block. Every row with an
  intensity % and a reference whose max is known gets its kg recomputed from
  the current maxes, the way ``weight_resolver.resolve_weights`` set it at
  generation. Idempotent: with unchanged maxes it returns nothing.
- ``adaptation_from_logs`` + ``apply_adaptation`` (GEN-3): the block's logs
  so far run above the RPE target or below the make-rate threshold. The cut
  comes from ``phase_progression.compute_load_deltas``, the rule that sizes
  the next block's nudges, applied to the rest of this block: the intensity
  delta (points) to the working competition-lift sets, the volume delta to
  their sets. Only cuts are applied mid-block; a boost waits for the next block.

No model call, no DB access: callers load the rows (sessions with no training
log) and write the changes. Warm-up ramp sets keep their % (FEAT-4 still
re-resolves their kg). Callers in ``web/`` own persistence; this module must
not import from ``web/``.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from complexes import counts_as_competition_lift
from exercise_rows import kg_for
from phase_progression import compute_load_deltas

from shared.constants import (
    ADVANCE_MIN_ADHERENCE_PCT,
    MIDBLOCK_ADAPT_MIN_INTENSITY_PCT,
    MIDBLOCK_ADAPT_MIN_LOGGED_SESSIONS,
)
from shared.exercise_mapping import is_warmup_set
from shared.formulas import round_kg


@dataclass
class RowChange:
    """One session_exercises row's re-dose."""
    id: int
    week_number: int
    day_number: int
    exercise_name: str
    old_pct: float | None
    new_pct: float | None
    old_sets: int
    new_sets: int
    old_kg: float | None
    new_kg: float | None

    def as_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class Adaptation:
    """A mid-block cut implied by the logs since the last one (GEN-3)."""
    intensity_delta: float               # points of % of max, ≤ 0
    volume_delta: float                  # fraction of sets, ≤ 0
    labels: list[str] = field(default_factory=list)
    logged_sessions: int = 0
    avg_rpe_deviation: float | None = None    # None: no RPE logged
    avg_make_rate: float | None = None        # None: no make rate logged


def _f(v) -> float | None:
    return float(v) if v is not None else None


def _changed(a: float | None, b: float | None) -> bool:
    if a is None or b is None:
        return False
    return abs(a - b) >= 0.01


def redose_for_maxes(rows: list[dict], maxes: dict[str, float]) -> list[RowChange]:
    """kg recomputed from ``maxes`` for every row whose kg would move (FEAT-4).

    A row whose reference has no max, or that has no %, is left alone — never
    blanked: an imported coach load with no % keeps its kg.
    """
    out = []
    for r in rows:
        pct = _f(r.get("intensity_pct"))
        old_kg = _f(r.get("absolute_weight_kg"))
        new_kg = kg_for(maxes, r.get("intensity_reference"), pct)
        if new_kg is None or not (old_kg is None or _changed(old_kg, new_kg)):
            continue
        out.append(RowChange(
            id=r["id"], week_number=r["week_number"], day_number=r["day_number"],
            exercise_name=r["exercise_name"], old_pct=pct, new_pct=pct,
            old_sets=r["sets"], new_sets=r["sets"], old_kg=old_kg, new_kg=new_kg,
        ))
    return out


def adaptation_from_logs(rpe_deviations: list[float], make_rates: list[float],
                         logged_sessions: int) -> Adaptation | None:
    """The cut the logs call for, or None (too few sessions, or nothing to cut).

    ``rpe_deviations`` are logged RPE − target per exercise; ``make_rates`` the
    competition-lift make rates (0–1) — both only from logs after the last
    adaptation. Either can be empty: that signal is then unknown (None), not
    "on target", and the other alone decides. Adherence is not judged mid-block
    (it is the next block's business), so it is passed as met.
    """
    if logged_sessions < MIDBLOCK_ADAPT_MIN_LOGGED_SESSIONS:
        return None
    avg_rpe = sum(rpe_deviations) / len(rpe_deviations) if rpe_deviations else None
    avg_make = sum(make_rates) / len(make_rates) if make_rates else None
    vol, intensity, labels = compute_load_deltas(ADVANCE_MIN_ADHERENCE_PCT, avg_make, avg_rpe)
    vol, intensity = min(vol, 0.0), min(intensity, 0.0)
    labels = [lb for lb in labels if "excellent" not in lb]
    if vol == 0.0 and intensity == 0.0:
        return None
    return Adaptation(intensity_delta=intensity, volume_delta=vol, labels=labels,
                      logged_sessions=logged_sessions,
                      avg_rpe_deviation=round(avg_rpe, 2) if avg_rpe is not None else None,
                      avg_make_rate=round(avg_make, 2) if avg_make is not None else None)


def apply_adaptation(rows: list[dict], maxes: dict[str, float],
                     adaptation: Adaptation) -> list[RowChange]:
    """The adaptation applied to the working competition-lift sets of ``rows``.

    Intensity: % + delta, never below ``MIDBLOCK_ADAPT_MIN_INTENSITY_PCT`` (and
    never raised). Volume: sets × (1 + delta), rounded, at least 1. kg is
    re-resolved from ``maxes``; with no max for the reference the old kg is
    scaled by the same ratio as the %.
    """
    out = []
    for r in rows:
        ref = r.get("intensity_reference")
        pct = _f(r.get("intensity_pct"))
        # A complex is judged by its components (`complex` attached by the
        # caller), never by its name — "Snatch + Overhead Squat" (BUG-27).
        if not counts_as_competition_lift(r) or pct is None:
            continue
        if is_warmup_set(ref, pct):
            continue
        new_pct = pct
        if adaptation.intensity_delta < 0:
            new_pct = round(max(min(pct, MIDBLOCK_ADAPT_MIN_INTENSITY_PCT), pct + adaptation.intensity_delta), 1)
        sets = int(r["sets"])
        new_sets = max(1, round(sets * (1 + adaptation.volume_delta))) if adaptation.volume_delta < 0 else sets
        old_kg = _f(r.get("absolute_weight_kg"))
        new_kg = kg_for(maxes, ref, new_pct)
        if new_kg is None and old_kg is not None and pct:
            new_kg = round_kg(old_kg * new_pct / pct)
        if new_pct == pct and new_sets == sets and not _changed(old_kg, new_kg):
            continue
        out.append(RowChange(
            id=r["id"], week_number=r["week_number"], day_number=r["day_number"],
            exercise_name=r["exercise_name"], old_pct=pct, new_pct=new_pct,
            old_sets=sets, new_sets=new_sets, old_kg=old_kg, new_kg=new_kg,
        ))
    return out


def summarize(changes: list[RowChange], limit: int = 6) -> list[str]:
    """Short lines for the preview: one per exercise, first change shown."""
    seen: dict[str, RowChange] = {}
    counts: dict[str, int] = {}
    for c in changes:
        seen.setdefault(c.exercise_name, c)
        counts[c.exercise_name] = counts.get(c.exercise_name, 0) + 1
    lines = []
    for name, c in list(seen.items())[:limit]:
        parts = []
        if c.old_pct != c.new_pct:
            parts.append(f"{c.old_pct:g}% → {c.new_pct:g}%")
        if c.old_sets != c.new_sets:
            parts.append(f"{c.old_sets} → {c.new_sets} sets")
        if _changed(c.old_kg, c.new_kg) or (c.old_kg is None and c.new_kg is not None):
            old = f"{c.old_kg:g}" if c.old_kg is not None else "—"
            parts.append(f"{old} → {c.new_kg:g} kg")
        more = f" (+{counts[name] - 1} more)" if counts[name] > 1 else ""
        lines.append(f"{name}: {', '.join(parts)}{more}")
    if len(seen) > limit:
        lines.append(f"…and {len(seen) - limit} more exercises")
    return lines
