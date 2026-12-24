# oly-agent/week_scheduler.py
"""
Steps 4+5 (GENERATE + VALIDATE) over a whole program: which weeks run when, what
they share, and one session from prompt to saved row. Split out of orchestrator.py
(REFAC-30).

  schedule_weeks / split_waves   the (week, day limit) list, cut at mid-block deloads
  run_weeks                      the scheme: anchor weeks, then the rest concurrently
  generate_week                  one week's sessions, in day order
  regenerate_slots               replace stored sessions one at a time — the audit
                                 repair (GEN-2) and the single-session regenerate (FEAT-1)

The DB helpers (`execute`, `fetch_all`, `get_connection`) are this module's own
names: tests patch them here.
"""

import contextlib
import dataclasses
import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass, field
from typing import Any, Literal, NamedTuple, Protocol

import program_store
from generate import generate_session_with_retries
from models import AthleteContext, BlockAnchor, ProgramPlan, RetrievalContext, SessionTemplate, WeekTarget
from phase_profiles import wave_anchor_weeks
from principle_matcher import build_session_state, select_principles
from program_audit import supersede_attempts
from program_resume import ANCHOR_SCHEME_WAVES
from retrieve import build_session_query, prewarm_session_queries, retrieve_session_context
from run_trace import RunTrace
from session_prompt import build_session_prompt
from volume import session_comp_reps
from weight_resolver import attach_source_chunk_ids, resolve_exercise_ids, resolve_weights

from shared.config import Settings
from shared.constants import BLOCK_TEMPLATE_MAX_CHARS, MAX_CONTEXT_CHUNKS, MAX_PRINCIPLES_IN_PROMPT
from shared.db import execute, fetch_all, get_connection
from shared.volume_tables import session_rep_target

logger = logging.getLogger(__name__)


# ── Types ──────────────────────────────────────────────────────

class KnowledgeLoader(Protocol):
    """What generation needs of oly-ingestion's VectorLoader (imported at runtime)."""

    def similarity_search(self, *args: Any, **kwargs: Any) -> list[dict]: ...

    def warm_query_cache(self, texts: list[str]) -> int: ...

    def close(self) -> None: ...


class ScheduledWeek(NamedTuple):
    """A week to generate and how many of its days (a session cap can cut the last one)."""
    target: WeekTarget
    day_limit: int


class SlotRequest(NamedTuple):
    """One stored session to replace, and the text its prompt carries about why."""
    week: int
    day: int
    note: str


class SlotResult(NamedTuple):
    """What became of a SlotRequest. Every status but "kept" leaves the old session stored.

    kept         the new session is stored
    not_started  the deadline or cost guard stopped it before the first call
    empty        the generation failed
    logged       the athlete logged the old session while the new one was generated
    rejected     `on_swap` turned the new session down
    """
    week: int
    day: int
    status: Literal["kept", "not_started", "empty", "logged", "rejected"]
    session_id: int | None = None
    flagged: bool = False               # the new session has unresolved validation errors
    exercises: list[dict] | None = None     # the new session's rows, when one was generated


class SpendGuard:
    """Program-level LLM spend shared by the week workers, plus the stop flag.

    try_start() admits a session while ``spent + in_flight × avg`` stays within
    the limit, where avg is the mean cost of the sessions finished so far (week
    1 always finishes first, so it is known before any concurrency). With
    nothing in flight that is exactly the sequential rule — abort once spent >
    limit — so concurrency adds no overshoot beyond the one session the
    sequential guard already allows. A limit of 0 means no spend: nothing
    starts (BUG-33 — ``0 > 0`` let one paid session through).
    """

    def __init__(self, limit: float):
        self.limit = limit
        self.spent = 0.0
        self._completed = 0
        self._in_flight = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()

    def try_start(self) -> bool:
        with self._lock:
            avg = self.spent / self._completed if self._completed else 0.0
            if self.limit <= 0 or self.spent + self._in_flight * avg > self.limit:
                return False
            self._in_flight += 1
            return True

    def finish(self, cost: float) -> None:
        with self._lock:
            self._in_flight -= 1
            self._completed += 1
            self.spent += cost

    def abandon(self) -> None:
        with self._lock:
            self._in_flight -= 1

    def preload(self, spent: float, sessions: int) -> None:
        """A resumed draft's earlier spend counts against the limit (RESUME-1)."""
        with self._lock:
            self.spent += spent
            self._completed += sessions

    def stop(self) -> None:
        self._stop.set()

    def stopped(self) -> bool:
        return self._stop.is_set()


def resolve_cost_limit(athlete: dict, settings: Settings) -> float:
    """The athlete's own limit, else the global setting. `is None`, not `or`, so
    an explicit 0 ("no spend") is honored (A-L8)."""
    limit = athlete.get("cost_limit_usd")
    return settings.cost_limit_per_program if limit is None else limit


@dataclass
class WeekOutcome:
    week_number: int
    sessions: list[dict] = field(default_factory=list)   # all_sessions_data rows, day order
    templates: list[SessionTemplate] = field(default_factory=list)   # one per row (deferred save)
    failed: list[str] = field(default_factory=list)
    flagged: list[str] = field(default_factory=list)     # saved with unresolved validation errors
    # ("deadline" | "cost" | "stopped", week, day); stopped = another week raised the flag
    abort: tuple[str, int, int] | None = None


class WeekFailed(Exception):
    """A worker week raised. `partial` holds the sessions it did finish, which the
    main thread still saves so a resume doesn't pay for them again (RESUME-1);
    `error` is what it raised (an LLMRunStop is a BaseException)."""

    def __init__(self, partial: WeekOutcome, error: BaseException):
        super().__init__(f"week {partial.week_number} failed: {error}")
        self.partial = partial
        self.error = error


@dataclass
class GenerationRun:
    """Everything a session needs that is fixed for the whole program.

    Shared read-only by the week workers, except `spend` (locked) and the two
    retrieval caches, which only the main thread touches (retrieval never runs
    on a worker — AUD-4)."""
    settings: Settings
    program_id: int
    athlete_context: AthleteContext
    program_plan: ProgramPlan
    retrieval_context: RetrievalContext
    effective_maxes: dict[str, float]
    exercise_lookup: dict
    llm_client: Any                              # an Anthropic SDK client (shared.llm.create_llm_client)
    vector_loader: KnowledgeLoader | None
    deadline: float | None
    cost_limit: float
    spend: SpendGuard
    session_context_cache: dict[str, list[dict]] = field(default_factory=dict)  # query → chunks (RAG-H4)
    chunk_texts: dict[int, str] = field(default_factory=dict)   # chunk id → raw text shown; the audit reads it (PERF-8)
    # RESUME-1: {(week, day): {"session_id", "label", "exercises"}} already saved
    # in the draft being resumed — replayed, never regenerated
    saved_sessions: dict[tuple[int, int], dict] = field(default_factory=dict)
    anchor_scheme: str = ANCHOR_SCHEME_WAVES     # a resumed pre-DOG-2e draft: ANCHOR_SCHEME_FIRST_WEEK
    # FEAT-1: regenerate only these (week, day) slots — every other slot is
    # replayed when saved and skipped when not (None = generate every slot)
    generate_only: set[tuple[int, int]] | None = None
    stage: str = "generate"                      # generation_log.stage of this run's attempts (FEAT-36)
    trace: RunTrace = field(default_factory=RunTrace)   # step timings; main thread only
    # FEAT-1: per-slot request text for the prompt's dynamic tail
    session_notes: dict[tuple[int, int], str] = field(default_factory=dict)
    # FEAT-1: keep generated sessions in the outcome instead of inserting them;
    # the caller swaps the old row for the new one in one transaction
    defer_save: bool = False
    available_exercise_names: list[str] = field(init=False)
    fault_exercise_names: list[str] | None = field(init=False)

    def __post_init__(self):
        self.available_exercise_names = [e["name"] for e in self.retrieval_context.available_exercises]
        # Flat list of fault-correction exercise names for validate_session's fault-coverage check
        self.fault_exercise_names = (
            [ex["name"] for exs in self.retrieval_context.fault_exercises.values() for ex in exs]
            if self.retrieval_context.fault_exercises else None
        )


@dataclass
class _WeekState:
    """Within-week running state; reset every week, so weeks are independent."""
    cumulative_reps: dict[str, int] = field(default_factory=dict)   # Prilepin zone → comp-lift reps
    already_prescribed: list[dict] = field(default_factory=list)


# ── The week-1 / wave anchors ──────────────────────────────────

def summarize_block_template(exercises: list[dict], max_chars: int = BLOCK_TEMPLATE_MAX_CHARS) -> str | None:
    """Compact form of one session for later weeks' prompts (AUD-4):
    ``Snatch 2x3 @ 55%, 5x2 @ 75%; Back Squat 5x5 @ 72%``, consecutive rows
    of one exercise merged, cut at a whole exercise to ≤ max_chars. None for an
    empty (failed) session."""
    groups: list[tuple[str, list[str]]] = []
    for ex in sorted(exercises, key=lambda e: e.get("exercise_order") or 0):
        name = ex.get("exercise_name")
        if not name:
            continue
        dose = f"{ex.get('sets')}x{ex.get('reps')}"
        pct = ex.get("intensity_pct")
        if pct is not None:
            try:
                dose += f" @ {float(pct):g}%"
            except (TypeError, ValueError):
                pass
        if groups and groups[-1][0] == name:
            groups[-1][1].append(dose)
        else:
            groups.append((name, [dose]))
    if not groups:
        return None
    text = "; ".join(f"{name} {', '.join(doses)}" for name, doses in groups)
    if len(text) <= max_chars:
        return text
    cut = text[: max_chars - 2]
    if "; " in cut:
        cut = cut[: cut.rfind("; ")]
    return cut + " …"


def _anchor_on(week: WeekOutcome) -> BlockAnchor:
    """What the rest of a wave (and the next wave's first week) is anchored on:
    the generated or replayed anchor week's sessions, summarised per day."""
    templates = {}
    for s in week.sessions:
        summary = summarize_block_template(s["exercises"])
        if summary:
            templates[s["day"]] = summary
    return BlockAnchor(week.week_number, templates)


def schedule_weeks(program_plan: ProgramPlan, max_sessions: int | None) -> list[ScheduledWeek]:
    """Every week with at least one session to generate; max_sessions keeps the
    first N sessions in (week, day) order."""
    days_per_week = len(program_plan.session_templates)

    def _day_limit(week_index: int) -> int:
        if max_sessions is None:
            return days_per_week
        return max(0, min(days_per_week, max_sessions - week_index * days_per_week))

    return [ScheduledWeek(wt, _day_limit(i)) for i, wt in enumerate(program_plan.weekly_targets) if _day_limit(i) > 0]


def split_waves(scheduled: list[ScheduledWeek], anchors: dict[int, int]) -> list[list[ScheduledWeek]]:
    """`scheduled` split into consecutive waves; each wave's first entry is
    its anchor week (scheduled is a (week, day)-ordered prefix of the plan)."""
    waves: list[list[ScheduledWeek]] = []
    current = None
    for sw in scheduled:
        anchor = anchors.get(sw.target.week_number, current)
        if not waves or anchor != current:
            waves.append([])
            current = anchor
        waves[-1].append(sw)
    return waves


# ── Scheduling ─────────────────────────────────────────────────

def run_weeks(g: GenerationRun, conn, scheduled: list[ScheduledWeek], concurrency: int) -> list[WeekOutcome]:
    """Scheduling (AUD-4). Returns the weeks' outcomes in week order.

    Week 1 runs first, alone; weeks 2..N then run up to
    GENERATION_WEEK_CONCURRENCY at a time (days in order within a week).
    Trade-off: a week can't see the week before it, so continuity comes
    from week 1 instead — each later session's prompt carries week 1's
    same-day session as the block's template. Anchoring on week 1 (not
    N−1) is what lets weeks 2..N run in parallel; it also stops the
    week-to-week drift a chained N−1 anchor would allow (Jerk → Push
    Jerk → Jerk from Behind Neck, program 29). Week 1 going first also
    warms the prompt cache before the concurrent calls. The anchor is
    passed at every concurrency, so prompts (and the rows they produce)
    do not depend on the setting; 1 reproduces the sequential run.

    Waves (DOG-2e): a mid-block deload ends a wave, and the week after it
    is the next wave's anchor (`wave_anchor_weeks`) — shown the previous
    anchor's same-day session with a rotate-the-variants instruction; the
    rest of its wave is then anchored on it. An anchor week needs nothing
    but the previous anchor, so it runs beside the previous wave's remaining
    weeks (PERF-1). Without a mid-block deload there is one wave and this is
    exactly the week-1 scheme above. A resumed draft's saved anchor-week
    sessions are replayed into its outcome, so they anchor the wave with no
    LLM call (RESUME-1). A resumed draft made before DOG-2e
    (`g.anchor_scheme` first_week) stays one wave on its first week, so its
    remaining weeks match the ones already saved.

    The session queries of every slot to generate are embedded in one call
    first (PERF-4); a failure there only means each search embeds its own.
    """
    prewarm_session_queries(g.vector_loader, _queries_to_generate(g, scheduled))
    targets = g.program_plan.weekly_targets
    anchors = (wave_anchor_weeks(targets) if g.anchor_scheme == ANCHOR_SCHEME_WAVES
               else {wt.week_number: targets[0].week_number for wt in targets})
    waves = split_waves(scheduled, anchors)
    if concurrency > 1 and len(scheduled) > 2:      # two weeks: the second only waits for the first
        return _run_waves_concurrently(g, conn, waves, concurrency)

    outcomes: list[WeekOutcome] = []
    anchor = BlockAnchor()        # wave 1's first week has no template
    for i, wave in enumerate(waves):
        for j, (target, limit) in enumerate(wave):
            if outcomes and g.spend.stopped():
                return outcomes
            week_anchor = dataclasses.replace(anchor, new_wave=True) if i and j == 0 else anchor
            outcomes.append(generate_week(g, target, conn, limit, week_anchor))
            if j == 0:
                anchor = _anchor_on(outcomes[-1])
    return outcomes


def _queries_to_generate(g: GenerationRun, scheduled: list[ScheduledWeek]) -> Iterator[str]:
    """The retrieval query of every scheduled slot that `generate_week` will generate."""
    for sw in scheduled:
        for template in g.program_plan.session_templates[:sw.day_limit]:
            slot = (sw.target.week_number, template.day_number)
            if slot not in g.saved_sessions and (g.generate_only is None or slot in g.generate_only):
                yield build_session_query(g.athlete_context, g.program_plan, template, sw.target)


def _run_waves_concurrently(g: GenerationRun, conn, waves: list[list[ScheduledWeek]],
                            concurrency: int) -> list[WeekOutcome]:
    """Week 1 on this thread, the later weeks on a thread pool.

    Weeks are submitted in stages: a wave's remaining weeks together with the
    next wave's anchor week, as soon as the wave's own anchor is known (PERF-1).
    Everything shared stays on this thread, in (week, day) order: retrieval
    (each stage is prefetched whole before it is submitted, and stages follow
    each other in week order), and the session INSERTs on `conn` — a week that
    finishes early waits for the weeks before it. Re-raises the first worker
    error, in week order, after the pool has joined.
    """
    (head, head_limit), first_rest = waves[0][0], waves[0][1:]
    outcomes = [generate_week(g, head, conn, head_limit, BlockAnchor())]
    if g.spend.stopped():
        return outcomes
    error: BaseException | None = None
    n_weeks = sum(len(wave) for wave in waves) - 1

    with ThreadPoolExecutor(max_workers=min(concurrency, n_weeks), thread_name_prefix="gen-week") as pool:

        def submit_stage(k: int, rest: list[ScheduledWeek],
                         anchor: BlockAnchor) -> tuple[list[Future[WeekOutcome]], Future[WeekOutcome] | None]:
            """Wave k's `rest` and wave k+1's anchor week: (futures in week order, the anchor week's)."""
            stage = [(sw, anchor) for sw in rest]
            has_next = k + 1 < len(waves)
            if has_next:
                stage.append((waves[k + 1][0], dataclasses.replace(anchor, new_wave=True)))
            # Retrieval stays on this thread, in the sequential order, so the
            # query cache fills exactly as it would sequentially.
            prefetched = [_prefetch_chunks(g, sw) for sw, _ in stage]
            futures = [pool.submit(_week_worker, g, sw.target, sw.day_limit, week_anchor, chunks)
                       for (sw, week_anchor), chunks in zip(stage, prefetched, strict=True)]
            return futures, futures[-1] if has_next else None

        try:
            k = 0
            futures, next_head = submit_stage(k, first_rest, _anchor_on(outcomes[0]))
            unsaved = deque(futures)
            while unsaved:
                wait([unsaved[0], *([next_head] if next_head else [])], return_when=FIRST_COMPLETED)
                if next_head is not None and next_head.done():
                    k += 1
                    if next_head.exception() is not None or g.spend.stopped():
                        next_head = None        # no later wave starts
                    else:
                        futures, next_head = submit_stage(k, waves[k][1:], _anchor_on(next_head.result()))
                        unsaved.extend(futures)
                # an anchor week that finished after the check above keeps its place: its stage comes first
                while unsaved and unsaved[0].done() and unsaved[0] is not next_head:
                    try:
                        out = unsaved.popleft().result()
                        outcomes.append(out)
                    except WeekFailed as e:
                        error = error or e.error
                        out = e.partial
                    # completed weeks are saved even after another week failed (RESUME-1)
                    _save_week(g, conn, out)
        except BaseException:
            g.spend.stop()  # a failed save, or Ctrl-C: stop the workers before the pool joins them
            raise
    if error is not None:
        raise error
    return outcomes


def _prefetch_chunks(g: GenerationRun, scheduled: ScheduledWeek) -> dict[int, list[dict]]:
    """{day: chunks} for the week's sessions that will be generated."""
    week = scheduled.target.week_number
    return {
        t.day_number: _session_chunks(g, scheduled.target, t)
        for t in g.program_plan.session_templates[:scheduled.day_limit]
        if (week, t.day_number) not in g.saved_sessions
    }


def _save_week(g: GenerationRun, conn, out: WeekOutcome) -> None:
    """Insert a worker week's sessions on the main connection."""
    for session, template in zip(out.sessions, out.templates, strict=True):
        if session.get("session_id") is None:          # replayed sessions are saved already
            session["session_id"] = save_session(
                conn, g.program_id, session["week"], session["day"], template, session["exercises"])


def _week_worker(g: GenerationRun, week_target: WeekTarget, day_limit: int, anchor: BlockAnchor,
                 prefetched: dict[int, list[dict]]) -> WeekOutcome:
    """One week on a pool thread. Any error is raised as WeekFailed, with the
    sessions that were finished before it."""
    outcome = WeekOutcome(week_target.week_number)
    try:
        # Own psycopg2 connection per worker — never share one
        # across threads. It carries only generation_log writes.
        worker_conn = get_connection(g.settings.database_url)
        try:
            generate_week(g, week_target, worker_conn, day_limit, anchor,
                          prefetched=prefetched, save=False, outcome=outcome)
            worker_conn.commit()
            return outcome
        except BaseException:
            with contextlib.suppress(Exception):    # the week's own error is the one to report
                worker_conn.rollback()
            raise
        finally:
            worker_conn.close()
    except BaseException as e:
        g.spend.stop()
        raise WeekFailed(outcome, e) from e


def generate_week(g: GenerationRun, week_target: WeekTarget, conn, day_limit: int, anchor: BlockAnchor,
                  prefetched: dict[int, list[dict]] | None = None, save: bool = True,
                  outcome: WeekOutcome | None = None) -> WeekOutcome:
    """Generate one week's sessions in day order on `conn`.

    Weeks are independent: the Prilepin budget (week_cumulative_reps)
    and the already-prescribed list reset every week, and the only
    program-level state — spend, the stop flag — lives in `g.spend`.
    `prefetched` ({day: chunks}) replaces retrieval on worker threads;
    `save=False` buffers sessions for the main thread to insert in
    (week, day) order. Sessions are added to `outcome` as they finish, so a
    caller that passes one keeps them when a later session raises.
    """
    week = _WeekState()
    if outcome is None:
        outcome = WeekOutcome(week_target.week_number)
    for session_template in g.program_plan.session_templates[:day_limit]:
        slot = (week_target.week_number, session_template.day_number)
        saved = g.saved_sessions.get(slot)
        if saved is not None:
            _replay_saved_session(week_target, session_template, week, outcome, saved)
            continue
        if g.generate_only is not None and slot not in g.generate_only:
            continue        # FEAT-1: not the slot being regenerated, and nothing saved there
        if g.spend.stopped():       # another week hit the deadline / cost limit / an error
            outcome.abort = ("stopped", *slot)
            break
        logger.info(f"  Generating W{slot[0]}D{slot[1]}: {session_template.label}")
        prefetched_chunks = prefetched[session_template.day_number] if prefetched is not None else None
        if not _generate_session(g, conn, week_target, session_template, week, outcome,
                                 anchor, prefetched_chunks, save and not g.defer_save):
            break
    return outcome


# ── One session ────────────────────────────────────────────────

def _add_to_week(week: _WeekState, day_number: int, exercises: list[dict]) -> None:
    """Count a session's reps into the week's Prilepin total and list its
    exercises as already prescribed, for the sessions after it. A complex must
    carry its definition as `complex` (`annotate_complexes` on a new session,
    `load_saved_sessions` on a replayed one) to be counted by its components."""
    for zone, reps in session_comp_reps(exercises).items():
        week.cumulative_reps[zone] = week.cumulative_reps.get(zone, 0) + reps
    for ex in exercises:
        week.already_prescribed.append({**ex, "day_number": day_number})


def _replay_saved_session(week_target: WeekTarget, session_template: SessionTemplate,
                          week: _WeekState, outcome: WeekOutcome, saved: dict) -> None:
    """A session the resumed draft already holds (RESUME-1): no LLM call — its
    exercises feed the week's Prilepin running total and already-prescribed
    list exactly as if it had just been generated, and it joins the outcome
    (with its session_id, so nothing saves it again)."""
    logger.info(f"  W{week_target.week_number}D{session_template.day_number}: kept from the draft")
    _add_to_week(week, session_template.day_number, saved["exercises"])
    outcome.sessions.append({
        "week": week_target.week_number,
        "day": session_template.day_number,
        "label": saved.get("label") or session_template.label,
        "session_id": saved["session_id"],
        "exercises": saved["exercises"],
    })
    outcome.templates.append(session_template)
    if saved.get("flagged"):            # still to be reviewed before activating (BUG-80)
        outcome.flagged.append(f"W{week_target.week_number}D{session_template.day_number}")


def _session_chunks(g: GenerationRun, week_target: WeekTarget, session_template: SessionTemplate) -> list[dict]:
    """Per-session knowledge context (RAG-H4): this template's own query
    (cached per template + phase + intensity band), fault chunks
    round-robined, per-source cap — not the same four snippets for all
    sixteen sessions. Called on the main thread only: the VectorLoader holds a
    psycopg2 connection and the query cache is a plain dict (AUD-4)."""
    chunks = retrieve_session_context(
        g.vector_loader, g.athlete_context, g.program_plan, session_template, week_target,
        g.retrieval_context, top_k=g.settings.vector_search_top_k, cache=g.session_context_cache,
    )
    g.chunk_texts.update({c["id"]: c["raw_content"] for c in chunks if c.get("id") is not None and c.get("raw_content")})
    return chunks


def _session_principles(g: GenerationRun, week_target: WeekTarget, session_template: SessionTemplate) -> list[dict]:
    """Per-session principle selection (RAG-H3): the plan's list is a
    phase/level superset; apply every condition field for THIS week and THIS
    day's primary movement before prompting/validating. AUD-1: ranked by
    overlap with this session's retrieval query and capped per category;
    limited to what the prompt shows so the validator enforces exactly the
    rules the model saw."""
    session_state = build_session_state(
        g.athlete_context, g.program_plan, week_target.week_number, session_template
    )
    return select_principles(
        g.retrieval_context.active_principles, session_state,
        limit=MAX_PRINCIPLES_IN_PROMPT,
        query=build_session_query(g.athlete_context, g.program_plan, session_template, week_target),
    )


def _retrieval_set(session_chunks: list[dict]) -> list[dict]:
    """What this call was shown, labelled as in the prompt — logged with
    every attempt so retrieval can be audited per call (RAG-M5). A population
    chunk (RAGX-8) carries its `population`, which the audit's citation check
    reads: it is advice for the athlete, so it names no exercise."""
    return [
        {
            "label": f"C{i}", "id": c.get("id"), "chunk_type": c.get("chunk_type"),
            "source_id": c.get("source_id"), "similarity": c.get("similarity"),
            "score": c.get("score"), "session_query": c.get("session_query"),
            **({"population": c["population"]} if c.get("population") else {}),
        }
        for i, c in enumerate(session_chunks[:MAX_CONTEXT_CHUNKS], 1)
    ]


def _admit_session(g: GenerationRun, outcome: WeekOutcome, week_number: int, day_number: int) -> bool:
    """The deadline and cost guards; on False the week's abort is recorded and
    every week is told to stop. On True one session is in flight in `g.spend`."""
    # Deadline guard — the ARQ job timeout can only cancel the
    # awaiting coroutine, never this worker thread, so the thread
    # must stop itself before the deadline (WEB-M8). The draft is
    # marked once, by the main thread, after every week returns.
    if g.deadline is not None and time.monotonic() > g.deadline:
        logger.error(
            f"Job deadline reached. Aborting before W{week_number}D{day_number}."
        )
        outcome.abort = ("deadline", week_number, day_number)
        g.spend.stop()
        return False
    # Cost guard (the limit is per program; it also gates EXPLAIN).
    # try_start also counts sessions other weeks have in flight.
    if not g.spend.try_start():
        logger.error(
            f"Cost limit ${g.cost_limit:.2f} reached "
            f"(spent ${g.spend.spent:.4f}). Aborting before "
            f"W{week_number}D{day_number}."
        )
        outcome.abort = ("cost", week_number, day_number)
        g.spend.stop()
        return False
    return True


def _resolve_session_exercises(g: GenerationRun, exercises: list[dict], week_number: int, day_number: int,
                               session_chunks: list[dict]) -> list[dict]:
    """Exercise ids, absolute weights and [Cn]-citation chunk ids."""
    exercises = resolve_exercise_ids(exercises, g.exercise_lookup)
    unresolved = [ex.get("exercise_name") for ex in exercises if ex.get("exercise_id") is None]
    if unresolved:
        logger.warning(
            f"W{week_number}D{day_number}: {len(unresolved)} exercise(s) have no "
            f"exercise_id (will store with NULL): {unresolved}"
        )
    exercises = resolve_weights(exercises, g.effective_maxes)
    # Trace against what THIS session was shown: [Cn] citations in the
    # rationale map onto the labelled list; [none] stores no chunk (BUG-30)
    return attach_source_chunk_ids(exercises, {"context_chunks": session_chunks[:MAX_CONTEXT_CHUNKS]})


def _generate_session(g: GenerationRun, conn, week_target: WeekTarget, session_template: SessionTemplate,
                      week: _WeekState, outcome: WeekOutcome, anchor: BlockAnchor,
                      prefetched_chunks: list[dict] | None, save: bool) -> bool:
    """Prompt → guards → generate/validate → resolve → save one session.

    Returns False when the deadline or cost guard stopped the week (the abort
    is on `outcome`); a failed generation is stored empty and returns True.
    """
    week_number = week_target.week_number
    day_number = session_template.day_number

    # Session rep target from the week's volume table (Prilepin / Medvedev — PLAN-3d)
    rep_target = session_rep_target(
        week_target.volume_table,
        intensity_floor=week_target.intensity_floor,
        intensity_ceiling=week_target.intensity_ceiling,
        session_volume_share=session_template.session_volume_share,
        volume_modifier=week_target.volume_modifier,
        sessions_per_week=len(g.program_plan.session_templates),
        level=g.athlete_context.level,
        phase=g.program_plan.phase,
    )
    session_principles = _session_principles(g, week_target, session_template)
    session_chunks = (
        prefetched_chunks if prefetched_chunks is not None
        else _session_chunks(g, week_target, session_template)
    )

    prompt = build_session_prompt(
        athlete_context=g.athlete_context,
        plan=g.program_plan,
        week_target=week_target,
        session_template=session_template,
        retrieval_context=g.retrieval_context,
        already_prescribed=week.already_prescribed,
        session_rep_target=rep_target,
        cumulative_comp_reps=sum(week.cumulative_reps.values()),
        effective_maxes=g.effective_maxes,
        active_principles=session_principles,
        context_chunks=session_chunks,
        block_anchor=anchor,
        session_note=g.session_notes.get((week_number, day_number)),
    )

    if not _admit_session(g, outcome, week_number, day_number):
        return False

    try:
        result = generate_session_with_retries(
            prompt=prompt,
            llm_client=g.llm_client,
            settings=g.settings,
            available_exercise_names=g.available_exercise_names,
            week_target=asdict(week_target),
            athlete=g.athlete_context.athlete,
            active_principles=session_principles,
            week_cumulative_reps=week.cumulative_reps,
            program_id=g.program_id,
            week_number=week_number,
            day_number=day_number,
            conn=conn,  # this week's connection: generation_log rows per attempt
            fault_exercise_names=g.fault_exercise_names,
            retrieval_set=_retrieval_set(session_chunks),
            week_already_prescribed=week.already_prescribed,
            available_complexes=g.retrieval_context.available_complexes,
            session_rep_target=rep_target,
            deadline=g.deadline,   # BUG-7: no retry starts past it; the last call is timed out at it
            stage=g.stage,
        )
    except BaseException:
        g.spend.abandon()
        raise

    g.spend.finish(result.cost_usd)     # the sum of its generation_log rows (BUG-75)

    if result.exercises is None:
        outcome.failed.append(f"W{week_number}D{day_number}")
        logger.warning(
            f"  W{week_number}D{day_number} generation failed — "
            f"storing empty session"
        )
        exercises = []
    else:
        exercises = result.exercises
        if result.status == "flagged":
            outcome.flagged.append(f"W{week_number}D{day_number}")
    exercises = _resolve_session_exercises(g, exercises, week_number, day_number, session_chunks)
    _add_to_week(week, day_number, exercises)

    # Persist session to DB — inline weeks save as they go; worker
    # weeks buffer and the main thread inserts them in week order
    session_id = save_session(
        conn, g.program_id, week_number, day_number,
        session_template, exercises,
    ) if save else None

    outcome.sessions.append({
        "week": week_number,
        "day": day_number,
        "label": session_template.label,
        "session_id": session_id,
        "exercises": exercises,
    })
    outcome.templates.append(session_template)
    return True


def save_session(conn, program_id: int, week_number: int, day_number: int, session_template: SessionTemplate,
                 exercises: list[dict]) -> int:
    """Persist a program session + its exercises (program_store, CLEAN-2) and commit."""
    session_id, _ = program_store.insert_session(
        conn, program_id, week_number, day_number,
        label=session_template.label, focus_area=session_template.primary_movement, exercises=exercises,
    )
    conn.commit()
    return session_id


# ── Replacing stored sessions (FEAT-1, GEN-2) ──────────────────

def regenerate_slots(g: GenerationRun, conn, targets: Iterable[SlotRequest], saved: dict[tuple[int, int], dict], *,
                     last_attempt: int, stage: str, on_swap: Callable[[SlotResult], bool]) -> Iterator[SlotResult]:
    """Regenerate stored sessions one at a time, in (week, day) order.

    Each slot is generated with its note in the prompt's dynamic tail and every
    other session of `saved` ({(week, day): saved session}, as
    `load_saved_sessions` returns it) replayed, then swapped in: the old row goes,
    the new one comes in and `on_swap` runs (given the result the slot will have if
    it is kept), all in one transaction. `on_swap` may write to it; False rolls the
    swap back. Only a kept session joins what the
    next slot is generated against, so none is ever dosed against a rejected one
    (BUG-34). This is a generator so the caller can stop paying: a slot is
    generated only when the next result is asked for.

    `stage` is logged on the attempts: "repair" or "regenerate" (FEAT-36).
    `last_attempt` is the program's newest generation_log id before the round
    (`program_audit.last_attempt_id`): a slot's attempts up to it are superseded
    when the new session is kept, and those after it when it isn't — also when an
    error interrupts the slot, which is then re-raised with the old session still
    stored (BUG-32).
    """
    g = dataclasses.replace(g, stage=stage)
    stored = dict(saved)
    templates = {t.day_number: t for t in g.program_plan.session_templates}
    for target in sorted(targets):
        try:
            result = _regenerate_slot(g, conn, target, stored, templates.get(target.day), last_attempt, on_swap)
        except BaseException:
            try:
                conn.rollback()
                supersede_attempts(conn, g.program_id, target.week, target.day, after_id=last_attempt, execute=execute)
                conn.commit()
            except Exception as cleanup_error:  # noqa: BLE001 — the original failure is what matters
                logger.warning(f"Could not supersede the attempts of W{target.week}D{target.day}: {cleanup_error}")
            raise
        if result.status == "kept":
            old = stored.get((target.week, target.day), {})
            stored[(target.week, target.day)] = {**old, "session_id": result.session_id, "exercises": result.exercises}
        yield result


def _regenerate_slot(g: GenerationRun, conn, target: SlotRequest, stored: dict[tuple[int, int], dict],
                     template: SessionTemplate | None, last_attempt: int,
                     on_swap: Callable[[SlotResult], bool]) -> SlotResult:
    """One slot of `regenerate_slots`: generate, swap in, keep or roll back."""
    week, day, note = target
    slot = (week, day)

    def _not_kept(status: Literal["not_started", "empty", "logged", "rejected"],
                  exercises: list[dict] | None = None) -> SlotResult:
        # the old session stays, so its attempts stay the final ones
        conn.rollback()
        supersede_attempts(conn, g.program_id, week, day, after_id=last_attempt, execute=execute)
        conn.commit()
        return SlotResult(week, day, status, exercises=exercises)

    slot_run = dataclasses.replace(
        g, saved_sessions={k: v for k, v in stored.items() if k != slot},
        generate_only={slot}, session_notes={slot: note}, defer_save=True)
    # the weeks up to this one: its own sessions and its wave's anchor
    schedule = [sw for sw in schedule_weeks(g.program_plan, None) if sw.target.week_number <= week]
    outcomes = run_weeks(slot_run, conn, schedule, 1)
    conn.commit()                   # the attempts' generation_log rows: paid whatever is kept
    new = next((s for o in outcomes for s in o.sessions
                if (s["week"], s["day"]) == slot and s.get("session_id") is None), None)
    if new is None:
        return _not_kept("not_started")
    if not new["exercises"] or template is None:
        return _not_kept("empty")

    # A log saved while the model ran would make the DELETE fail on
    # training_logs.session_id (no cascade) and lose the paid result with a raw
    # DB error (BUG-42). Lock the row — a log insert's FK check then waits — and
    # re-check: a logged session is kept.
    locked = fetch_all(conn, """
        SELECT ps.id, EXISTS (SELECT 1 FROM training_logs tl WHERE tl.session_id = ps.id) AS logged
        FROM program_sessions ps WHERE ps.program_id = %s AND ps.week_number = %s AND ps.day_number = %s
        FOR UPDATE OF ps""", (g.program_id, week, day))
    if locked and locked[0]["logged"]:
        return _not_kept("logged", new["exercises"])

    # One transaction: the old row goes, the new one comes in (UNIQUE(program, week, day))
    if locked:
        execute(conn, "DELETE FROM program_sessions WHERE id = %s", (locked[0]["id"],))
    supersede_attempts(conn, g.program_id, week, day, up_to_id=last_attempt, execute=execute)
    session_id, _ = program_store.insert_session(
        conn, g.program_id, week, day, label=template.label, focus_area=template.primary_movement,
        exercises=new["exercises"])
    flagged = f"W{week}D{day}" in [f for o in outcomes for f in o.flagged]
    result = SlotResult(week, day, "kept", session_id, flagged, new["exercises"])
    if not on_swap(result):
        return _not_kept("rejected", new["exercises"])
    conn.commit()
    return result
