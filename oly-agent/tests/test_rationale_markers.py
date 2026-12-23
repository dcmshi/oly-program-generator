"""REFAC-33: the rationale headings the pipeline writes are the ones the web app reads."""

import pytest
import rationale_markers as rm


@pytest.mark.parametrize("text, stopped, time_limited, notice", [
    ("# Generation Aborted — Time Limit\nStopped before W2D1", True, True, "stopped"),
    ("# Generation Aborted — Cost Limit\nStopped before W2D1", True, False, "stopped"),
    ("# Rationale Skipped — Time Limit\nThe sessions", True, True, "stopped"),
    ("# Rationale Skipped — Cost Limit\nThe program", True, False, "stopped"),
    ("# Generation Warning\n1 session(s)", True, False, "stopped"),
    ("[Rationale generation failed: flex]", True, False, "stopped"),
    # the failure note can sit below a banner; a stopped heading can't
    ("# Partial Program — Session Cap\nCapped.\n\n[Rationale generation failed: x]", True, False, "stopped"),
    ("# Partial Program — Session Cap\nCapped.\n\n# Overview", False, False, "partial"),
    ("# Review Before Activating\n1 session(s)\n\n# Overview", False, False, "review"),
    ("# Overview\nIt mentions # Generation Aborted in passing.", False, False, None),
    ("", False, False, None),
    (None, False, False, None),
])
def test_what_a_rationale_says(text, stopped, time_limited, notice):
    """The literal texts: drafts already stored carry them, so the wording can't move."""
    assert rm.is_stopped(text) is stopped
    assert rm.is_time_limited(text) is time_limited
    assert rm.draft_notice(text) == notice


def test_the_pipeline_writes_markers_the_reader_knows():
    from unittest.mock import MagicMock

    from orchestrator import _abort_reason, _explain_program, _prefix_rationale_warnings
    from week_scheduler import WeekOutcome

    for kind, continued in (("deadline", True), ("cost", False)):
        reason = _abort_reason([WeekOutcome(2, abort=(kind, 2, 1))], 4, 8, 1.0, 1.1)
        assert reason and rm.is_stopped(reason) and rm.is_time_limited(reason) is continued
    over_cost, _ = _explain_program(MagicMock(cost_limit=1.0), [], 2.0)
    past_deadline, _ = _explain_program(MagicMock(cost_limit=1.0, deadline=0.0), [], 0.0)
    assert rm.is_stopped(over_cost) and not rm.is_time_limited(over_cost)
    assert rm.is_time_limited(past_deadline)
    assert rm.draft_notice(_prefix_rationale_warnings("x", None, 8, 8, ["W1D1"], ["W2D1"])) == "stopped"
    assert rm.draft_notice(_prefix_rationale_warnings("x", 3, 3, 8, [])) == "partial"
    assert rm.draft_notice(_prefix_rationale_warnings("x", None, 8, 8, [], ["W2D1"])) == "review"
