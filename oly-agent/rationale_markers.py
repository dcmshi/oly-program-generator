# oly-agent/rationale_markers.py
"""
The headings a program's rationale starts with when the program isn't finished
(REFAC-33). The orchestrator and EXPLAIN write them; the web app reads them back
to offer "Resume generation", to continue a timed-out run (GEN-4) and to warn
before a draft is activated. Stored rationales carry these texts, so changing one
strands the drafts written under the old wording.

No imports from the pipeline or `web/`: both sides import this module.
"""

from typing import Literal

GENERATION_ABORTED = "# Generation Aborted"
GENERATION_ABORTED_TIME_LIMIT = f"{GENERATION_ABORTED} — Time Limit"
GENERATION_ABORTED_COST_LIMIT = f"{GENERATION_ABORTED} — Cost Limit"
RATIONALE_SKIPPED = "# Rationale Skipped"
RATIONALE_SKIPPED_TIME_LIMIT = f"{RATIONALE_SKIPPED} — Time Limit"
RATIONALE_SKIPPED_COST_LIMIT = f"{RATIONALE_SKIPPED} — Cost Limit"
GENERATION_WARNING = "# Generation Warning"             # sessions stored empty
# EXPLAIN's failure note. It can sit below a banner, so it is looked for anywhere.
RATIONALE_FAILED = "[Rationale generation failed"
PARTIAL_PROGRAM = "# Partial Program"                   # a session-cap (model baseline) run
REVIEW_BEFORE_ACTIVATING = "# Review Before Activating"  # sessions saved with validation errors

_STOPPED = (GENERATION_ABORTED, RATIONALE_SKIPPED, GENERATION_WARNING)
_TIME_LIMITED = (GENERATION_ABORTED_TIME_LIMIT, RATIONALE_SKIPPED_TIME_LIMIT)


def is_stopped(rationale: str | None) -> bool:
    """The rationale says the run stopped early, left sessions empty or never
    got its explanation. An empty rationale is not judged here."""
    text = (rationale or "").lstrip()
    return text.startswith(_STOPPED) or RATIONALE_FAILED in text


def is_time_limited(rationale: str | None) -> bool:
    """Stopped by the job's time limit: the only stop worth continuing
    automatically (a cost-limit stop would hit the same limit again)."""
    return (rationale or "").startswith(_TIME_LIMITED)


def draft_notice(rationale: str | None) -> Literal["stopped", "partial", "review"] | None:
    """What to warn about before a draft is activated, worst first."""
    text = rationale or ""
    if is_stopped(text):
        return "stopped"
    if PARTIAL_PROGRAM in text:
        return "partial"
    return "review" if REVIEW_BEFORE_ACTIVATING in text else None
