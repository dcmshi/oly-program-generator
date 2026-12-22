# tests/test_concurrency.py
"""TEST-17: the three objects worker threads share — the orchestrator's spend
guard, the context diversity state and the spend ledger."""

import random
import sys
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import pytest
from orchestrator import _SpendGuard
from retrieve import ContextDiversityState, compose_session_context, context_state_for

from shared import spend


@pytest.fixture(autouse=True)
def _switch_threads_often():
    """Make a missing lock show up: hand the interpreter over constantly."""
    old = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    yield
    sys.setswitchinterval(old)


def _run_threads(n: int, fn) -> list:
    barrier = threading.Barrier(n)

    def go(i):
        barrier.wait(timeout=10)
        return fn(i)

    with ThreadPoolExecutor(n) as pool:
        return list(pool.map(go, range(n)))


# ── _SpendGuard ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("workers", [1, 2, 8])
def test_guard_admits_the_same_sessions_at_any_concurrency(workers):
    """With equal session costs, spent + in_flight × avg doesn't depend on the
    interleaving, so N workers get exactly the sequential number of sessions:
    the overshoot is one session, never one per worker."""
    cost, limit = 0.25, 10.0                        # exact in binary: no rounding at the limit
    guard = _SpendGuard(limit)
    assert guard.try_start()                        # the first session runs alone, as week 1 does
    guard.finish(cost)

    def worker(_):
        done = 0
        while guard.try_start():
            done += 1
            guard.finish(cost)
        return done

    assert 1 + sum(_run_threads(workers, worker)) == limit / cost + 1
    assert guard.spent == limit + cost


def test_guard_counts_sessions_in_flight():
    guard = _SpendGuard(1.0)
    assert guard.try_start()
    guard.finish(0.4)
    assert guard.try_start() and guard.try_start()   # 0.4, then 0.4 + 0.4
    assert not guard.try_start()                     # 0.4 + 2 × 0.4 > 1
    guard.abandon()                                  # a session that never ran frees its place, at no cost
    assert guard.spent == 0.4 and guard.try_start()


def test_guard_alone_is_the_sequential_rule():
    rng = random.Random(17)
    for _ in range(200):
        limit, guard, spent = rng.uniform(0, 5), None, 0.0
        guard = _SpendGuard(limit)
        if rng.random() < 0.5:                       # a resumed draft's earlier spend counts
            spent = rng.uniform(0, 3)
            guard.preload(spent, rng.randint(1, 8))
        for _ in range(40):
            admitted = guard.try_start()
            assert admitted == (spent <= limit)
            if not admitted:
                break
            cost = rng.uniform(0, 0.6)
            guard.finish(cost)
            spent += cost
            assert guard.spent == pytest.approx(spent)


def test_guard_stop_latches_for_every_thread():
    guard = _SpendGuard(100.0)
    assert not guard.stopped()
    _run_threads(4, lambda i: guard.stop() if i == 0 else None)
    assert all(_run_threads(4, lambda _: guard.stopped()))
    guard.finish(0.1) if guard.try_start() else None
    assert guard.stopped()


# ── ContextDiversityState ────────────────────────────────────────────────────

def _chunks(prefix: int, n: int, **extra) -> list[dict]:
    return [{"id": prefix + i, "source_id": i % 5, "similarity": 0.9 - i / 100, "score": 0.9 - i / 100, **extra}
            for i in range(n)]


def test_state_totals_match_what_the_sessions_were_shown():
    state = ContextDiversityState()
    faults = _chunks(100, 8, fault="early_arm_bend") + _chunks(200, 8, fault="hips_rise_first")

    def worker(i):
        return [compose_session_context(_chunks(1000, 12), faults, True, state=state) for _ in range(25)]

    shown = [ctx for batch in _run_threads(8, worker) for ctx in batch]
    assert state.sessions == len(shown) == 200
    assert state.slots == sum(len(c) for c in shown)
    assert state.chunk_uses == Counter(c["id"] for ctx in shown for c in ctx)
    assert state.source_slots == Counter(c["source_id"] for ctx in shown for c in ctx)


def test_compose_holds_the_lock_for_the_whole_session():
    state, done = ContextDiversityState(), threading.Event()

    def compose():
        compose_session_context(_chunks(0, 6), [], False, state=state)
        done.set()

    with state.lock:
        t = threading.Thread(target=compose)
        t.start()
        assert not done.wait(0.1), "compose read the state without its lock"
        assert state.sessions == 0
    t.join(timeout=10)
    assert done.is_set() and state.sessions == 1


def test_one_state_per_program_cache():
    cache: dict = {}
    states = _run_threads(8, lambda _: context_state_for(cache))
    assert len({id(s) for s in states}) == 1
    assert context_state_for({}) is not states[0] and context_state_for(None) is None


# ── shared/spend ─────────────────────────────────────────────────────────────

@pytest.fixture
def no_open_ledgers(monkeypatch):
    """Other suites call CLI mains, whose track_cli() ledgers stay open and
    print at exit; keep this file's made-up spend out of them."""
    monkeypatch.setattr(spend, "_active", [])


def test_ledger_totals_are_exact_under_threads(no_open_ledgers):
    threads, calls = 8, 200

    def worker(i):
        for _ in range(calls):
            spend.add(kind="llm", role=f"role{i % 2}", model="m", usd=0.25, input_tokens=3, output_tokens=2,
                      estimated=i % 2 == 0)

    with spend.track() as outer:
        with spend.track() as inner:                  # ledgers nest: a call lands in every open one
            _run_threads(threads, worker)
        spend.add(kind="llm", role="role0", model="m", usd=1.0)
    n = threads * calls
    got = inner.totals()
    assert (got["calls"], got["usd"], got["estimated_calls"]) == (n, n * 0.25, n // 2)
    assert {r: g["calls"] for r, g in got["by_role"].items()} == {"role0": n // 2, "role1": n // 2}
    assert got["by_model"]["m"]["input_tokens"] == 3 * n and got["by_model"]["m"]["output_tokens"] == 2 * n
    assert outer.totals()["calls"] == n + 1 and outer.totals()["usd"] == n * 0.25 + 1.0


def test_opening_and_closing_ledgers_concurrently_leaves_none_open(no_open_ledgers):
    def worker(i):
        for _ in range(100):
            with spend.track() as mine:
                spend.add(kind="llm", role=f"r{i}", model="m", usd=0.0)
            assert mine.totals()["by_role"][f"r{i}"]["calls"] == 1

    _run_threads(6, worker)
    assert not spend.recording()
