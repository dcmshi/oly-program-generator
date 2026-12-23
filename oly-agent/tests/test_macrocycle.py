# tests/test_macrocycle.py
"""
No-DB tests for macrocycles (PLAN-3e): the backward block layout, the re-flow
after a block completes, the display rows, plan()'s block override, the
orchestrator's block pick, and the web plumbing (form → job, completion →
next block, the timeline).
"""

import asyncio
import sys
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from macrocycle import (
    block_rows,
    block_weeks,
    macrocycle_weeks,
    plan_blocks,
    reflow,
    reflow_after_completion,
)

from shared.constants import (
    BLOCK_WEEKS_MAX_BY_LEVEL,
    BLOCK_WEEKS_MIN,
    MACROCYCLE_GENERAL_PREP_MIN_WEEKS,
    MACROCYCLE_WEEKS_DEFAULT,
    MACROCYCLE_WEEKS_MAX,
    MACROCYCLE_WEEKS_MIN,
)

_ORDER = ["general_prep", "accumulation", "intensification", "realization"]


# ── plan_blocks ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("level", ["beginner", "intermediate", "advanced", "elite"])
@pytest.mark.parametrize("weeks", [6, 7, 8, 9, 12, 13, 16, 20, 24, 52])
def test_layout_is_well_formed(level, weeks):
    blocks = plan_blocks(level, weeks, competition=True)
    assert sum(b["weeks"] for b in blocks) == weeks
    assert blocks[-1]["phase"] == "realization"
    assert all(BLOCK_WEEKS_MIN <= b["weeks"] <= BLOCK_WEEKS_MAX_BY_LEVEL[level] for b in blocks), blocks
    # phases never go backwards through the macrocycle
    idx = [_ORDER.index(b["phase"]) for b in blocks]
    assert idx == sorted(idx), blocks
    assert ("general_prep" == blocks[0]["phase"]) == (weeks >= MACROCYCLE_GENERAL_PREP_MIN_WEEKS)


def test_twelve_weeks_intermediate():
    assert [(b["phase"], b["weeks"]) for b in plan_blocks("intermediate", 12, competition=True)] == [
        ("accumulation", 5), ("intensification", 4), ("realization", 3)]


def test_final_block_note_depends_on_competition():
    assert plan_blocks("intermediate", 12, competition=True)[-1]["note"] == "peak for the meet"
    assert plan_blocks("intermediate", 12, competition=False)[-1]["note"] == "max-test block"


def test_short_plans_have_no_prep_block():
    assert [b["phase"] for b in plan_blocks("intermediate", 7, competition=True)] == ["intensification", "realization"]
    assert [b["phase"] for b in plan_blocks("intermediate", 4, competition=True)] == ["realization"]


def test_macrocycle_weeks():
    assert macrocycle_weeks(None, None) == MACROCYCLE_WEEKS_DEFAULT
    assert macrocycle_weeks(None, 2) == MACROCYCLE_WEEKS_MIN
    assert macrocycle_weeks(None, 99) == MACROCYCLE_WEEKS_MAX
    assert macrocycle_weeks(14, 30) == 14                  # the meet wins over the request
    assert macrocycle_weeks(80, None) == MACROCYCLE_WEEKS_MAX
    with pytest.raises(ValueError, match="too close"):
        macrocycle_weeks(MACROCYCLE_WEEKS_MIN - 1, None)


# ── reflow ───────────────────────────────────────────────────────────────────

_BLOCKS = [{"phase": "accumulation", "weeks": 5, "note": ""},
           {"phase": "intensification", "weeks": 4, "note": ""},
           {"phase": "realization", "weeks": 3, "note": "max-test block"}]
_ADVANCED = {"prev_phase": "accumulation", "next_phase": "intensification", "advanced": True, "reason": "ok"}
_HELD = {"prev_phase": "accumulation", "next_phase": "accumulation", "advanced": False,
         "reason": "Phase repeated — Adherence below threshold"}


def test_reflow_continues_when_advanced():
    blocks, msg = reflow(_BLOCKS, 0, _ADVANCED, "intermediate", None)
    assert blocks == _BLOCKS and msg == ""


def test_reflow_inserts_repeat_without_a_meet():
    blocks, msg = reflow(_BLOCKS, 0, _HELD, "intermediate", None)
    assert [b["phase"] for b in blocks] == ["accumulation", "accumulation", "intensification", "realization"]
    assert blocks[1]["weeks"] == 5 and blocks[1]["note"].startswith("repeat")
    assert "Accumulation repeated" in msg and "Adherence" in msg


def test_reflow_never_repeats_realization():
    verdict = {"prev_phase": "realization", "next_phase": "realization", "advanced": False}
    blocks, msg = reflow(_BLOCKS, 2, verdict, "intermediate", None)
    assert blocks == _BLOCKS and msg == ""


def test_reflow_with_meet_replans_the_tail_from_the_date():
    long_plan = plan_blocks("intermediate", 20, competition=True)
    blocks, msg = reflow(long_plan, 0, _ADVANCED, "intermediate", 11)   # finished a week late
    assert blocks[0] == long_plan[0]
    assert sum(b["weeks"] for b in blocks[1:]) == 11 and blocks[-1]["phase"] == "realization"
    assert msg == ""


def test_reflow_with_meet_hold_replaces_the_next_prep_block():
    long_plan = plan_blocks("intermediate", 20, competition=True)     # gp5 acc4 acc4 int4 real3
    held = {**_HELD, "prev_phase": "general_prep", "next_phase": "general_prep"}
    blocks, msg = reflow(long_plan, 0, held, "intermediate", 15)
    assert blocks[1]["phase"] == "general_prep" and blocks[1]["note"].startswith("repeat")
    assert blocks[-2:] == [b for b in blocks if b["phase"] in ("intensification", "realization")]
    assert "repeated" in msg


def test_reflow_with_meet_keeps_the_peak_over_a_hold():
    held = {**_HELD, "prev_phase": "accumulation", "next_phase": "accumulation"}
    blocks, msg = reflow(_BLOCKS, 0, held, "intermediate", 7)          # only int + real fit
    assert [b["phase"] for b in blocks[1:]] == ["intensification", "realization"]
    assert "keeps its peak" in msg


def test_reflow_with_meet_ends_after_the_peak_even_if_early():
    blocks, msg = reflow(_BLOCKS, 2, {"next_phase": "accumulation"}, "intermediate", 3)
    assert blocks == _BLOCKS and msg == ""


def _shape(blocks):
    return [(b["phase"], b["weeks"]) for b in blocks]


def test_reflow_with_meet_never_replans_a_general_prep_opener():
    """BUG-25: 30 weeks to a meet is [GP4, Acc4 x4, Acc3, Int4, Real3]; the tail
    re-planned from 26 weeks opened with a second general prep, and after an
    accumulation block the phase went back to general prep."""
    plan = plan_blocks("intermediate", 30, competition=True)
    assert plan[0]["phase"] == "general_prep"
    blocks, msg = reflow(plan, 0, _ADVANCED, "intermediate", 26)
    assert [b["phase"] for b in blocks].count("general_prep") == 1 and blocks[1]["phase"] == "accumulation"
    assert sum(b["weeks"] for b in blocks[1:]) == 26 and msg == ""
    blocks, _ = reflow(plan, 2, _ADVANCED, "intermediate", 18)
    assert "general_prep" not in [b["phase"] for b in blocks[3:]], _shape(blocks)
    # a held accumulation doesn't bring it back either
    blocks, msg = reflow(plan, 2, _HELD, "intermediate", 18)
    assert blocks[3]["phase"] == "accumulation" and blocks[3]["note"].startswith("repeat")
    assert "general_prep" not in [b["phase"] for b in blocks[3:]] and "repeated" in msg


@pytest.mark.parametrize("weeks_left, realization_weeks", [
    (-1, 1), (0, 1), (1, 1),      # 8-13 days out is 1 whole week: the tail was empty, so no peak
    (2, 2), (3, 3),
    (4, 4),                       # a spare week is under a minimum block: the peak absorbs it
])
def test_reflow_with_meet_after_intensification_is_the_peak_alone(weeks_left, realization_weeks):
    """BUG-26: with no more left than a normal peak (and a spare week)."""
    blocks, msg = reflow(_BLOCKS, 1, _ADVANCED, "intermediate", weeks_left)
    assert blocks[:2] == _BLOCKS[:2] and msg == ""
    assert _shape(blocks[2:]) == [("realization", realization_weeks)]
    assert blocks[-1]["note"] == "peak for the meet"


_A, _I, _R = "accumulation", "intensification", "realization"


@pytest.mark.parametrize("level, weeks_left, tail", [
    ("beginner", 5, [(_I, 2), (_R, 3)]),
    ("beginner", 9, [(_A, 3), (_I, 3), (_R, 3)]),
    ("beginner", 12, [(_A, 3), (_A, 3), (_I, 3), (_R, 3)]),                      # two blocks would pass 4 weeks
    ("beginner", 16, [(_A, 4), (_A, 3), (_A, 3), (_I, 3), (_R, 3)]),
    ("beginner", 20, [(_A, 4), (_A, 4), (_A, 3), (_A, 3), (_I, 3), (_R, 3)]),
    ("intermediate", 5, [(_I, 2), (_R, 3)]),
    ("intermediate", 9, [(_A, 3), (_I, 3), (_R, 3)]),
    ("intermediate", 12, [(_A, 5), (_I, 4), (_R, 3)]),
    ("intermediate", 16, [(_A, 5), (_A, 4), (_I, 4), (_R, 3)]),
    ("intermediate", 20, [(_A, 6), (_A, 6), (_I, 5), (_R, 3)]),
    *[(level, weeks, tail) for level in ("advanced", "elite") for weeks, tail in (
        (5, [(_I, 2), (_R, 3)]),
        (9, [(_A, 3), (_I, 3), (_R, 3)]),
        (12, [(_A, 5), (_I, 4), (_R, 3)]),
        (16, [(_A, 7), (_I, 6), (_R, 3)]),
        (20, [(_A, 6), (_A, 6), (_I, 5), (_R, 3)]))],
])
def test_reflow_with_meet_after_intensification_trains_the_gap_before_the_peak(level, weeks_left, tail):
    """The peak keeps its normal length and ends on the meet week. One
    maximum-length realization used to end the plan before the meet."""
    blocks, msg = reflow(_BLOCKS, 1, _ADVANCED, level, weeks_left)
    assert _shape(blocks[2:]) == tail and msg == ""
    assert sum(b["weeks"] for b in blocks[2:]) == weeks_left
    assert blocks[-1]["phase"] == "realization" and [b["phase"] for b in blocks[2:]].count("realization") == 1
    assert all(BLOCK_WEEKS_MIN <= b["weeks"] <= BLOCK_WEEKS_MAX_BY_LEVEL[level] for b in blocks[2:])


def test_reflow_with_meet_held_intensification_repeats_only_with_room_for_it():
    held = {"prev_phase": "intensification", "next_phase": "intensification", "advanced": False, "reason": "r"}
    for weeks_left in (1, 4):
        blocks, msg = reflow(_BLOCKS, 1, held, "intermediate", weeks_left)
        assert _shape(blocks[2:]) == [("realization", weeks_left)] and "keeps its peak" in msg
    blocks, msg = reflow(_BLOCKS, 1, held, "intermediate", 5)
    assert _shape(blocks[2:]) == [(_I, 2), (_R, 3)]
    assert blocks[2]["note"].startswith("repeat") and "Intensification repeated" in msg
    blocks, _ = reflow(_BLOCKS, 1, held, "intermediate", 16)           # the repeat replaces the next prep block
    assert _shape(blocks[2:]) == [(_I, 5), (_A, 4), (_I, 4), (_R, 3)]


def test_reflow_with_meet_too_close_for_a_block_still_peaks():
    """The BUG-26 (a) path one block earlier: accumulation done a week before the meet."""
    blocks, _ = reflow(_BLOCKS, 0, _ADVANCED, "intermediate", 1)
    assert _shape(blocks[1:]) == [("realization", 1)]


_LEVELS = ["beginner", "intermediate", "advanced", "elite"]


def _check_meet_reflow(blocks, i, verdict, level, weeks_left):
    """Reflow block `i` against a meet `weeks_left` away and assert the tail's invariants."""
    phase = blocks[i]["phase"]
    hold = verdict["next_phase"] == phase and not verdict["advanced"]
    out, msg = reflow(blocks, i, verdict, level, weeks_left)
    ctx = f"{level} i={i} left={weeks_left} hold={hold}: {_shape(blocks)} -> {_shape(out)}"
    top = BLOCK_WEEKS_MAX_BY_LEVEL[level]
    tail = out[i + 1:]

    assert out[:i + 1] == blocks[:i + 1], ctx                       # what is done is never rewritten
    # exactly one peak, and it is last
    assert [b["phase"] for b in out].count("realization") == 1 and out[-1]["phase"] == "realization", ctx
    # phases never go back: not within the tail, not behind the block just
    # completed. The one exception: a completed intensification with room for a
    # full wave (≥ two minimum blocks before a normal peak) starts a new one.
    walk = [_ORDER.index(b["phase"]) for b in blocks[i:i + 1] + tail]
    drops = [(_ORDER[a], _ORDER[b]) for a, b in zip(walk, walk[1:], strict=False) if b < a]
    gap = weeks_left - block_weeks(level, "realization")
    if phase == "intensification" and gap >= 2 * BLOCK_WEEKS_MIN:
        assert drops in ([], [("intensification", "accumulation")]) and (drops or hold), ctx
    else:
        assert drops == [], ctx
    # general prep comes back only as the repeat of a held general prep
    gp = [k for k, b in enumerate(tail) if b["phase"] == "general_prep"]
    assert gp == ([0] if hold and phase == "general_prep" and tail[0]["note"].startswith("repeat") else []), ctx
    # the weeks add up to the date
    assert sum(b["weeks"] for b in tail) == max(1, weeks_left), ctx
    assert all(b["weeks"] <= top for b in tail), ctx
    assert len(tail) == 1 or all(b["weeks"] >= BLOCK_WEEKS_MIN for b in tail), ctx
    if phase == "intensification" and gap >= BLOCK_WEEKS_MIN:
        assert tail[-1]["weeks"] == block_weeks(level, "realization") and tail[-2]["phase"] == "intensification", ctx
    assert bool(msg) == hold, ctx
    # the same completion re-flowed again changes nothing
    assert reflow(out, i, verdict, level, weeks_left) == (out, msg), ctx
    return out


@pytest.mark.parametrize("level", _LEVELS)
def test_meet_reflow_properties_at_every_completion_point(level):
    """TEST-8 slice (BUG-25 / BUG-26): every block of every plan of 6-52 weeks,
    completed on time, early and late, advanced and held."""
    for total in range(MACROCYCLE_WEEKS_MIN, MACROCYCLE_WEEKS_MAX + 1):
        plan = plan_blocks(level, total, competition=True)
        assert sum(b["weeks"] for b in plan) == total
        left = total
        for i, block in enumerate(plan[:-1]):
            left -= block["weeks"]
            for drift in (-3, -1, 0, 1, 3):
                for advanced in (True, False):
                    verdict = {"next_phase": block["phase"] if not advanced else "x", "advanced": advanced,
                               "reason": "r"}
                    _check_meet_reflow(plan, i, verdict, level, left + drift)
        # the peak itself: nothing follows, whatever the date says
        assert reflow(plan, len(plan) - 1, {"next_phase": "accumulation", "advanced": True}, level, 4) == (plan, "")


@pytest.mark.parametrize("level", _LEVELS)
def test_meet_reflow_properties_through_a_whole_macrocycle(level):
    """The same invariants with each reflow feeding the next: blocks finish up
    to two weeks early or late and are sometimes held (seeded)."""
    import random
    rng = random.Random(26)
    for total in range(MACROCYCLE_WEEKS_MIN, MACROCYCLE_WEEKS_MAX + 1):
        for _ in range(4):
            blocks, left, i = plan_blocks(level, total, competition=True), total, 0
            while blocks[i]["phase"] != "realization":
                assert i < 4 * MACROCYCLE_WEEKS_MAX, _shape(blocks)
                left -= blocks[i]["weeks"] + rng.randint(-2, 2)
                advanced = rng.random() >= 0.3
                verdict = {"next_phase": "x" if advanced else blocks[i]["phase"], "advanced": advanced, "reason": "r"}
                blocks = _check_meet_reflow(blocks, i, verdict, level, left)
                i += 1
            assert i == len(blocks) - 1
            assert reflow(blocks, i, {"next_phase": "realization", "advanced": False}, level, left) == (blocks, "")


def test_block_rows_derive_status_from_programs():
    rows = block_rows(_BLOCKS, [{"id": 11, "status": "completed", "macrocycle_block_index": 0},
                                {"id": 12, "status": "draft", "macrocycle_block_index": 1}])
    assert [(r["status"], r["program_id"], r["start_week"]) for r in rows] == [
        ("completed", 11, 1), ("draft", 12, 6), ("planned", None, 10)]


# ── reflow_after_completion (DB mocked) ──────────────────────────────────────

def _outcome(verdict):
    o = MagicMock()
    o.phase_verdict = verdict
    return o


def test_reflow_after_completion_updates_blocks_and_status():
    prog = {"athlete_id": 1, "macrocycle_id": 5, "macrocycle_block_index": 0, "level": "intermediate",
            "status": "completed"}
    mc = {"id": 5, "status": "active", "competition_date": None, "blocks": _BLOCKS}
    with patch("macrocycle.fetch_one", side_effect=[prog, mc]), patch("macrocycle.execute") as ex:
        info = reflow_after_completion(MagicMock(), 99, _outcome(_HELD))
    assert info == {"macrocycle_id": 5, "next_index": 1, "message": info["message"], "finished": False}
    assert "repeated" in info["message"]
    params = ex.call_args[0][2]
    assert '"accumulation"' in params[0] and params[1] == "active"


def test_reflow_after_completion_finishes_on_the_last_block():
    prog = {"athlete_id": 1, "macrocycle_id": 5, "macrocycle_block_index": 2, "level": "intermediate",
            "status": "completed"}
    mc = {"id": 5, "status": "active", "competition_date": date(2026, 9, 25), "blocks": _BLOCKS}
    with patch("macrocycle.fetch_one", side_effect=[prog, mc]), patch("macrocycle.execute") as ex:
        info = reflow_after_completion(MagicMock(), 99, _outcome({}), today=date(2026, 9, 22))
    assert info["finished"] and ex.call_args[0][2][1] == "completed"


def test_reflow_after_completion_ignores_programs_outside_a_macrocycle():
    with patch("macrocycle.fetch_one", return_value={"athlete_id": 1, "macrocycle_id": None,
                                                     "macrocycle_block_index": None, "level": None}):
        assert reflow_after_completion(MagicMock(), 99, _outcome({})) is None
    prog = {"athlete_id": 1, "macrocycle_id": 5, "macrocycle_block_index": 0, "level": "intermediate",
            "status": "completed"}
    with patch("macrocycle.fetch_one", side_effect=[prog, {"id": 5, "status": "abandoned"}]):
        assert reflow_after_completion(MagicMock(), 99, _outcome({})) is None


def test_reflow_after_completion_runs_once_per_block():
    """BUG-9: without a meet a hold inserts a repeat block, so a second call (two
    concurrent completes) inserted a second one. The completed block is marked
    `reflowed` under a row lock; the second call changes nothing."""
    prog = {"athlete_id": 1, "macrocycle_id": 5, "macrocycle_block_index": 0, "level": "intermediate",
            "status": "completed"}
    mc = {"id": 5, "status": "active", "competition_date": None, "blocks": _BLOCKS}
    with patch("macrocycle.fetch_one", side_effect=[prog, mc]) as fo, patch("macrocycle.execute") as ex:
        reflow_after_completion(MagicMock(), 99, _outcome(_HELD))
    assert "FOR UPDATE" in fo.call_args_list[1].args[1]
    import json as _json
    stored = _json.loads(ex.call_args[0][2][0])
    assert stored[0]["reflowed"] is True and len(stored) == 4
    again = {**mc, "blocks": stored}
    with patch("macrocycle.fetch_one", side_effect=[prog, again]), patch("macrocycle.execute") as ex:
        assert reflow_after_completion(MagicMock(), 99, _outcome(_HELD)) is None
    ex.assert_not_called()


def test_reflow_after_completion_keeps_the_peak_days_before_the_meet():
    """BUG-26 (a): 8-13 days to the meet is one whole week — under BLOCK_WEEKS_MIN,
    so the tail was empty and the macrocycle was marked completed with no
    realization block. And the second call for the same block is still a no-op."""
    import json as _json
    prog = {"athlete_id": 1, "macrocycle_id": 5, "macrocycle_block_index": 1, "level": "intermediate",
            "status": "completed"}
    for days in (8, 13):
        mc = {"id": 5, "status": "active", "competition_date": date(2026, 9, 1 + days), "blocks": _BLOCKS}
        with patch("macrocycle.fetch_one", side_effect=[prog, mc]), patch("macrocycle.execute") as ex:
            info = reflow_after_completion(MagicMock(), 99, _outcome(_ADVANCED), today=date(2026, 9, 1))
        stored = _json.loads(ex.call_args[0][2][0])
        assert [(b["phase"], b["weeks"]) for b in stored[2:]] == [("realization", 1)]
        assert info["finished"] is False and info["next_index"] == 2 and ex.call_args[0][2][1] == "active"
        with patch("macrocycle.fetch_one", side_effect=[prog, {**mc, "blocks": stored}]), \
                patch("macrocycle.execute") as ex:
            assert reflow_after_completion(MagicMock(), 99, _outcome(_ADVANCED), today=date(2026, 9, 1)) is None
        ex.assert_not_called()


def test_reflow_after_completion_needs_a_completed_program():
    prog = {"athlete_id": 1, "macrocycle_id": 5, "macrocycle_block_index": 0, "level": "intermediate",
            "status": "active"}
    with patch("macrocycle.fetch_one", side_effect=[prog]), patch("macrocycle.execute") as ex:
        assert reflow_after_completion(MagicMock(), 99, _outcome(_HELD)) is None
    ex.assert_not_called()


def test_next_block_is_the_first_index_without_a_program_and_earlier_drafts_block_it():
    """BUG-9: MAX(index) + 1 skipped a block whose draft was deleted; and a
    block whose program is still a draft / active holds the next one back."""
    from macrocycle import next_block_index, unfinished_blocks_before
    rows = [{"idx": 0, "status": "completed"}, {"idx": 2, "status": "draft"}]
    with patch("macrocycle.fetch_all", return_value=rows):
        assert next_block_index(MagicMock(), 5) == 1
    rows = [{"idx": 0, "status": "completed"}, {"idx": 1, "status": "draft"}, {"idx": 2, "status": "abandoned"}]
    with patch("macrocycle.fetch_all", return_value=rows):
        assert next_block_index(MagicMock(), 5) == 3
        assert unfinished_blocks_before(MagicMock(), 5, 3) == [1]
        assert unfinished_blocks_before(MagicMock(), 5, 1) == []


def test_set_block_weeks_records_the_real_length():
    from macrocycle import set_block_weeks
    out = set_block_weeks(_BLOCKS, 0, 4, "first program, capped")
    assert out[0]["weeks"] == 4 and out[0]["note"] == "first program, capped: 5 → 4 weeks"
    assert _BLOCKS[0]["weeks"] == 5 and out[1:] == _BLOCKS[1:]           # the input is untouched


# ── plan(block=…) ────────────────────────────────────────────────────────────

def test_plan_block_override_skips_the_decision_tree():
    from plan import plan
    from tests.test_plan import _ctx
    ctx = _ctx(previous_program={"id": 1, "phase": "accumulation", "outcome_summary": {}}, weeks_to_competition=20)
    with patch("plan.fetch_all", return_value=[]):
        p = plan(ctx, None, duration_weeks=3, block={"phase": "general_prep", "weeks": 5})
    assert p.phase == "general_prep" and p.duration_weeks == 5 and len(p.weekly_targets) == 5


# ── orchestrator._macrocycle_block ───────────────────────────────────────────

def _octx(weeks_to_competition=None):
    from tests.test_plan import _ctx
    return _ctx(weeks_to_competition=weeks_to_competition,
                active_goal={"goal": "competition_prep", "competition_date": date(2026, 12, 1)})


def test_new_macrocycle_is_stored_and_block_one_returned():
    import orchestrator
    conn = MagicMock()
    with patch("orchestrator.create_macrocycle", return_value=8) as create:
        mc_id, idx, block = orchestrator._macrocycle_block(conn, 1, _octx(10), None, 30, dry_run=False)
    assert (mc_id, idx) == (8, 0) and block["phase"] == "accumulation"
    blocks, comp_date = create.call_args[0][2], create.call_args[0][3]
    assert sum(b["weeks"] for b in blocks) == 10 and comp_date == date(2026, 12, 1)
    # BUG-9: committed with the program record, so a PLAN failure rolls it back
    conn.commit.assert_not_called()


def test_new_macrocycle_dry_run_stores_nothing(capsys):
    import orchestrator
    with patch("orchestrator.create_macrocycle") as create:
        mc_id, _, block = orchestrator._macrocycle_block(MagicMock(), 1, _octx(), None, 12, dry_run=True)
    assert mc_id is None and block["phase"] == "accumulation" and not create.called
    assert "MACROCYCLE: 12 weeks" in capsys.readouterr().out


def test_existing_macrocycle_returns_the_next_block():
    import orchestrator
    mc = {"id": 5, "status": "active", "blocks": _BLOCKS}
    with patch("orchestrator.load_macrocycle", return_value=mc), \
         patch("orchestrator.next_block_index", return_value=1), \
         patch("orchestrator.unfinished_blocks_before", return_value=[]):
        assert orchestrator._macrocycle_block(MagicMock(), 1, _octx(), 5, None, False) == (5, 1, _BLOCKS[1])


def test_exhausted_macrocycle_is_marked_completed():
    import orchestrator
    mc = {"id": 5, "status": "active", "blocks": _BLOCKS}
    with patch("orchestrator.load_macrocycle", return_value=mc), \
         patch("orchestrator.next_block_index", return_value=3), \
         patch("orchestrator.unfinished_blocks_before", return_value=[]), \
         patch("orchestrator.execute") as ex:
        assert orchestrator._macrocycle_block(MagicMock(), 1, _octx(), 5, None, False) == (5, 3, None)
    assert "completed" in ex.call_args[0][1]


def test_a_block_is_not_generated_while_an_earlier_one_is_unfinished():
    import orchestrator
    mc = {"id": 5, "status": "active", "blocks": _BLOCKS}
    with patch("orchestrator.load_macrocycle", return_value=mc), \
         patch("orchestrator.next_block_index", return_value=2), \
         patch("orchestrator.unfinished_blocks_before", return_value=[1]), \
         pytest.raises(ValueError, match="block 2 is not completed"):
        orchestrator._macrocycle_block(MagicMock(), 1, _octx(), 5, None, False)


def test_a_cold_start_cap_is_written_back_to_the_block():
    """BUG-9: plan caps a first program at COLD_START_MAX_WEEKS even under a
    block; the stored block now says the length the program has."""
    import orchestrator

    from shared.constants import COLD_START_MAX_WEEKS
    block = {"phase": "accumulation", "weeks": COLD_START_MAX_WEEKS + 2, "note": ""}
    capped = MagicMock(duration_weeks=COLD_START_MAX_WEEKS)
    with patch("orchestrator._macrocycle_block", return_value=(8, 0, block)), \
         patch("orchestrator.plan", return_value=capped), \
         patch("orchestrator.store_block_weeks") as store:
        orchestrator.plan_or_resume(MagicMock(), 1, _octx(), None, None, new_macrocycle=True,
                                     macrocycle_id=None, macrocycle_weeks=None, duration_weeks=None, dry_run=False)
    assert store.call_args.args[1:4] == (8, 0, COLD_START_MAX_WEEKS)
    with patch("orchestrator._macrocycle_block", return_value=(8, 0, {**block, "weeks": COLD_START_MAX_WEEKS})), \
         patch("orchestrator.plan", return_value=capped), \
         patch("orchestrator.store_block_weeks") as store:
        orchestrator.plan_or_resume(MagicMock(), 1, _octx(), None, None, new_macrocycle=True,
                                     macrocycle_id=None, macrocycle_weeks=None, duration_weeks=None, dry_run=False)
    store.assert_not_called()


def test_foreign_or_inactive_macrocycle_raises():
    import orchestrator
    with patch("orchestrator.load_macrocycle", return_value=None), pytest.raises(ValueError):
        orchestrator._macrocycle_block(MagicMock(), 1, _octx(), 5, None, False)


# ── web ──────────────────────────────────────────────────────────────────────

def _client():
    from tests.test_web_routers import _client as client
    return client


def test_generate_run_passes_a_new_macrocycle():
    with patch("web.jobs.submit_generation", return_value="job1") as sub:
        r = _client().post("/generate/run", data={"macrocycle": "on", "macrocycle_weeks": "16"})
    assert r.status_code == 200
    assert sub.call_args.kwargs["macrocycle"] == {"new": True, "weeks": 16}


def test_generate_run_passes_the_next_block():
    with patch("web.jobs.submit_generation", return_value="job1") as sub, \
         patch("web.queries.program.get_macrocycle_view", return_value=_view()):
        _client().post("/generate/run", data={"macrocycle_id": "5"})
    assert sub.call_args.kwargs["macrocycle"] == {"id": 5}


def test_generate_run_refuses_a_block_the_page_would_not_offer():
    """BUG-9: the page hides the button until the current block is completed,
    but the route queued a direct POST, skipping the block whose draft failed."""
    with patch("web.jobs.submit_generation") as sub, \
         patch("web.queries.program.get_macrocycle_view", return_value=_view(can_generate=False)):
        r = _client().post("/generate/run", data={"macrocycle_id": "5"})
    assert r.status_code == 409 and not sub.called
    with patch("web.jobs.submit_generation") as sub, \
         patch("web.queries.program.get_macrocycle_view", return_value=None):
        r = _client().post("/generate/run", data={"macrocycle_id": "6"})
    assert r.status_code == 422 and not sub.called


@pytest.mark.parametrize("data", [{"macrocycle": "on", "macrocycle_weeks": "3"},
                                  {"macrocycle": "on", "macrocycle_weeks": "x"},
                                  {"macrocycle_id": "abc"}])
def test_generate_run_rejects_bad_macrocycle_input(data):
    with patch("web.jobs.submit_generation") as sub:
        r = _client().post("/generate/run", data=data)
    assert r.status_code == 422 and not sub.called


def _view(can_generate=True):
    rows = block_rows(_BLOCKS, [{"id": 11, "status": "completed", "macrocycle_block_index": 0}])
    return {"id": 5, "status": "active", "competition_date": None, "total_weeks": 12, "rows": rows,
            "next": rows[1], "can_generate": can_generate}


def test_generate_page_shows_the_timeline_and_next_block():
    from contextlib import ExitStack

    from tests.test_web_routers import _generate_page_patches
    with ExitStack() as stack, \
         patch("web.queries.program.get_all_programs", return_value=[]), \
         patch("web.queries.program.get_macrocycle_view", return_value=_view()), \
         patch("web.queries.program.generation_stats", return_value=None), \
         patch("web.jobs.get_inflight_job_id", return_value=None):
        _generate_page_patches(stack)
        r = _client().get("/generate")
    assert r.status_code == 200
    assert "Macrocycle · 12 weeks" in r.text and 'name="macrocycle_id" value="5"' in r.text
    assert "Generate block 2" in r.text and 'href="/program/11"' in r.text


def test_generate_page_waits_for_the_current_block():
    from contextlib import ExitStack

    from tests.test_web_routers import _generate_page_patches
    with ExitStack() as stack, \
         patch("web.queries.program.get_all_programs", return_value=[]), \
         patch("web.queries.program.get_macrocycle_view", return_value=_view(can_generate=False)), \
         patch("web.queries.program.generation_stats", return_value=None), \
         patch("web.jobs.get_inflight_job_id", return_value=None):
        _generate_page_patches(stack)
        r = _client().get("/generate")
    assert "Generate block 2" not in r.text and "when the current block is completed" in r.text


def test_program_page_shows_the_timeline_for_a_block():
    from tests.test_web_routers import _program
    with patch("web.queries.program.get_program", return_value=_program(macrocycle_id=5, id=11)), \
         patch("web.queries.program.get_program_weeks", return_value=[]), \
         patch("web.queries.program.get_program_volume_by_week", return_value=[]), \
         patch("web.queries.program.get_macrocycle_view", return_value=_view()) as view, \
         patch("web.queries.dashboard.get_athlete_timezone", return_value="UTC"), \
         patch("web.queries.dashboard.get_training_weekdays", return_value=[]), \
         patch("web.queries.share.sources_by_session", return_value={}), \
         patch("web.queries.program.generation_stats", return_value=None), \
         patch("web.queries.adapt.preview", return_value={"maxes": None, "adapt": None}):
        r = _client().get("/program/11")
    assert r.status_code == 200 and "Macrocycle · 12 weeks" in r.text and "border-2 border-navy" in r.text
    assert view.call_args[0][1:] == (1, 5)


def test_completing_a_block_reflows_and_queues_the_next():
    from tests.test_web_routers import _outcome, _program
    info = {"macrocycle_id": 5, "next_index": 1, "message": "Accumulation repeated: x.", "finished": False}
    with patch("web.queries.program.get_program", return_value=_program(status="active", macrocycle_id=5)), \
         patch("web.queries.program.complete_program", return_value=_outcome()), \
         patch("web.queries.program.advance_macrocycle", return_value=info), \
         patch("web.jobs.submit_generation", return_value="job2") as sub:
        r = _client().post("/program/1/complete")
    assert r.status_code == 200
    assert sub.call_args.kwargs["macrocycle"] == {"id": 5}
    assert "Accumulation repeated" in r.text and "next macrocycle block is being generated" in r.text


def test_completing_the_last_block_queues_nothing():
    from tests.test_web_routers import _outcome, _program
    info = {"macrocycle_id": 5, "next_index": 3, "message": "", "finished": True}
    with patch("web.queries.program.get_program", return_value=_program(status="active", macrocycle_id=5)), \
         patch("web.queries.program.complete_program", return_value=_outcome()), \
         patch("web.queries.program.advance_macrocycle", return_value=info), \
         patch("web.jobs.submit_generation") as sub:
        r = _client().post("/program/1/complete")
    assert not sub.called and "Macrocycle complete" in r.text


def test_completion_survives_a_reflow_or_queue_failure():
    from tests.test_web_routers import _outcome, _program
    from web import jobs
    with patch("web.queries.program.get_program", return_value=_program(status="active", macrocycle_id=5)), \
         patch("web.queries.program.complete_program", return_value=_outcome()), \
         patch("web.queries.program.advance_macrocycle", side_effect=RuntimeError("db down")):
        r = _client().post("/program/1/complete")
    assert r.status_code == 200 and "could not be updated" in r.text
    info = {"macrocycle_id": 5, "next_index": 1, "message": "", "finished": False}
    with patch("web.queries.program.get_program", return_value=_program(status="active", macrocycle_id=5)), \
         patch("web.queries.program.complete_program", return_value=_outcome()), \
         patch("web.queries.program.advance_macrocycle", return_value=info), \
         patch("web.jobs.submit_generation", side_effect=jobs.GenerationInFlightError("busy")):
        r = _client().post("/program/1/complete")
    assert r.status_code == 200 and "Another generation is running" in r.text


def test_get_macrocycle_view_gates_the_next_block():
    from web.queries import program as qp
    mc = {"id": 5, "status": "active", "competition_date": None, "start_date": date(2026, 9, 1), "blocks": _BLOCKS}

    def run(programs):
        with patch("web.async_db.async_fetch_one", return_value=mc), \
             patch("web.async_db.async_fetch_all", return_value=programs):
            return asyncio.run(qp.get_macrocycle_view(MagicMock(), 1))

    v = run([{"id": 11, "status": "active", "macrocycle_block_index": 0}])
    assert v["next"]["index"] == 1 and not v["can_generate"] and v["total_weeks"] == 12
    v = run([{"id": 11, "status": "completed", "macrocycle_block_index": 0}])
    assert v["can_generate"]
    with patch("web.async_db.async_fetch_one", return_value=None):
        assert asyncio.run(qp.get_macrocycle_view(MagicMock(), 1)) is None
