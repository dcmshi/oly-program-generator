# tests/test_macrocycle_properties.py
"""
TEST-8, the part test_macrocycle.py's meet-reflow properties don't cover:
plan_blocks from 4 weeks up, reflow with no meet, and reflow_after_completion
driven through whole macrocycles against an in-memory row.
"""

import json
import random
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from macrocycle import plan_blocks, reflow, reflow_after_completion

from shared.constants import (
    BLOCK_WEEKS_MAX_BY_LEVEL,
    BLOCK_WEEKS_MIN,
    MACROCYCLE_GENERAL_PREP_MIN_WEEKS,
    MACROCYCLE_WEEKS_MAX,
)

_ORDER = ["general_prep", "accumulation", "intensification", "realization"]
_LEVELS = list(BLOCK_WEEKS_MAX_BY_LEVEL)


def _shape(blocks):
    return [(b["phase"], b["weeks"]) for b in blocks]


@pytest.mark.parametrize("competition", [True, False])
@pytest.mark.parametrize("level", [*_LEVELS, "not a level"])
def test_layout_properties_from_four_weeks(level, competition):
    top = BLOCK_WEEKS_MAX_BY_LEVEL.get(level, BLOCK_WEEKS_MAX_BY_LEVEL["intermediate"])
    for total in range(4, MACROCYCLE_WEEKS_MAX + 1):
        blocks = plan_blocks(level, total, competition=competition)
        ctx = f"{level} {total}: {_shape(blocks)}"
        assert sum(b["weeks"] for b in blocks) == total, ctx
        assert all(BLOCK_WEEKS_MIN <= b["weeks"] <= top for b in blocks), ctx
        phases = [b["phase"] for b in blocks]
        order = [_ORDER.index(p) for p in phases]
        assert order == sorted(order), ctx
        assert phases[-1] == "realization" and phases.count("realization") == 1, ctx
        assert phases.count("intensification") <= 1 and phases.count("general_prep") <= 1, ctx
        if "general_prep" in phases:
            assert total >= MACROCYCLE_GENERAL_PREP_MIN_WEEKS, ctx


@pytest.mark.parametrize("level", _LEVELS)
def test_reflow_without_a_meet_only_ever_inserts_the_repeat(level):
    for total in range(6, MACROCYCLE_WEEKS_MAX + 1):
        plan = plan_blocks(level, total, competition=False)
        for i, block in enumerate(plan):
            advanced = {"next_phase": "x", "advanced": True, "reason": "ok"}
            assert reflow(plan, i, advanced, level, None) == (plan, "")
            assert reflow(plan, i, None, level, None) == (plan, "")        # no verdict: carry on
            held = {"next_phase": block["phase"], "advanced": False, "reason": "why"}
            out, msg = reflow(plan, i, held, level, None)
            if block["phase"] == "realization":
                assert (out, msg) == (plan, "")
                continue
            assert out[:i + 1] + out[i + 2:] == plan, _shape(out)
            assert _shape([out[i + 1]]) == _shape([block]) and "why" in out[i + 1]["note"] and "why" in msg


class _Rows:
    """generated_programs + macrocycles for one athlete, as reflow_after_completion
    reads and writes them (JSON round-trip included)."""

    def __init__(self, blocks, level, competition_date):
        self.mc = {"id": 5, "athlete_id": 1, "status": "active", "competition_date": competition_date,
                   "blocks": json.loads(json.dumps(blocks))}
        self.level, self.index, self.program_status, self.writes = level, 0, "completed", 0

    def fetch_one(self, _conn, sql, _params):
        if "FROM generated_programs" in sql:
            return {"athlete_id": 1, "macrocycle_id": 5, "macrocycle_block_index": self.index,
                    "status": self.program_status, "level": self.level}
        assert "FOR UPDATE" in sql, "the macrocycle row must be locked (BUG-9)"
        return json.loads(json.dumps(self.mc, default=str)) | {"competition_date": self.mc["competition_date"]}

    def execute(self, _conn, _sql, params):
        self.mc["blocks"], self.mc["status"], self.writes = json.loads(params[0]), params[1], self.writes + 1

    def complete(self, verdict, today):
        with patch("macrocycle.fetch_one", self.fetch_one), patch("macrocycle.execute", self.execute):
            return reflow_after_completion(object(), 99, SimpleNamespace(phase_verdict=verdict), today=today)


@pytest.mark.parametrize("meet", [True, False])
@pytest.mark.parametrize("level", _LEVELS)
def test_a_whole_macrocycle_through_completion(level, meet):
    rng = random.Random(f"{level}{meet}")
    start = date(2027, 1, 4)
    for total in range(6, MACROCYCLE_WEEKS_MAX + 1):
        comp = start + timedelta(weeks=total, days=rng.randint(0, 6)) if meet else None
        rows = _Rows(plan_blocks(level, total, competition=meet), level, comp)
        today, held = start, 0
        while rows.mc["status"] == "active":
            i = rows.index
            assert i < 3 * MACROCYCLE_WEEKS_MAX, _shape(rows.mc["blocks"])
            before = json.loads(json.dumps(rows.mc["blocks"]))
            phase = before[i]["phase"]
            today += timedelta(weeks=before[i]["weeks"], days=rng.randint(-10, 10))
            advanced = held >= 3 or rng.random() >= 0.3
            held = 0 if advanced else held + 1
            verdict = {"next_phase": "x" if advanced else phase, "advanced": advanced, "reason": "r"}
            info = rows.complete(verdict, today)
            after = json.loads(json.dumps(rows.mc["blocks"]))
            ctx = f"{level} total={total} i={i} {today}→{comp} {verdict}: {_shape(before)} → {_shape(after)}"

            assert info["next_index"] == i + 1 and info["finished"] == (i + 1 >= len(after)), ctx
            assert info["finished"] == (phase == "realization"), ctx
            # finished blocks are history: only the mark is added to the completed one
            assert after[:i] == before[:i] and after[i] == {**before[i], "reflowed": True}, ctx
            phases = [b["phase"] for b in after]
            assert phases[-1] == "realization" and phases.count("realization") == 1, ctx
            # phases go back only to start a new wave after an intensification,
            # and only a meet-date reflow of a completed one plans that
            drops = [k for k, (a, b) in enumerate(zip(phases, phases[1:], strict=False))
                     if _ORDER.index(b) < _ORDER.index(a)]
            assert all((phases[k], phases[k + 1]) == ("intensification", "accumulation") for k in drops), ctx
            new = [k for k in drops if k >= i]
            assert not new or (meet and "intensification" in phases[:i + 1] and len(new) == 1), ctx
            if meet:
                left = max(1, (comp - today).days // 7)
                assert sum(b["weeks"] for b in after[i + 1:]) == (0 if phase == "realization" else left), ctx
            assert all(b["weeks"] >= 1 for b in after), ctx
            # the same completion again changes nothing (BUG-9)
            writes = rows.writes
            assert rows.complete(verdict, today) is None and rows.mc["blocks"] == after and rows.writes == writes, ctx
            rows.index += 1
        assert rows.mc["status"] == "completed"


def test_an_uncompleted_program_never_reflows():
    for status in ("draft", "active", "abandoned", "superseded"):
        rows = _Rows(plan_blocks("intermediate", 12, competition=False), "intermediate", None)
        rows.program_status = status
        assert rows.complete({"next_phase": "accumulation", "advanced": False}, date(2027, 1, 4)) is None
        assert rows.writes == 0
