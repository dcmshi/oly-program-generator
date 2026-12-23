# oly-agent/prefs.py
"""
The athlete's training preferences (PLAN-2), read from
`athletes.exercise_preferences["prefs"]`.

Its own module (REFAC-41) so plan, the session prompt and the orchestrator
import it at the top instead of lazily through `plan`. Pure: no DB, no web.
"""

import json

from shared.constants import (
    DELOAD_EVERY_WEEKS_OPTIONS,
    TRAINING_PREFERENCE_DEFAULTS,
    TRAINING_PREFERENCE_OPTIONS,
)


def training_preferences(athlete: dict) -> dict:
    """The athlete's training preferences with defaults filled in (PLAN-2):
    `warmups`, `deload_style`, `max_test`, `volume_table`, `deload_every_weeks`
    (int | None). Unknown values fall back to the default so a hand-edited row
    can't break planning."""
    raw = ((athlete or {}).get("exercise_preferences") or {}).get("prefs") or {}
    if isinstance(raw, str):
        # rows saved before the double-encoding fix hold the prefs as a JSON string
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = {}
    if not isinstance(raw, dict):
        raw = {}
    prefs = {}
    for key, options in TRAINING_PREFERENCE_OPTIONS.items():
        prefs[key] = raw.get(key) if raw.get(key) in options else TRAINING_PREFERENCE_DEFAULTS[key]
    every = raw.get("deload_every_weeks")
    prefs["deload_every_weeks"] = int(every) if isinstance(every, (int, float)) and int(every) in DELOAD_EVERY_WEEKS_OPTIONS else None
    return prefs
