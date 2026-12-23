# oly-agent/generate.py
"""
Step 4: GENERATE — Build the program session by session.

One LLM call per session. Each call receives:
- Athlete profile + current maxes
- Week targets (intensity range, volume modifier, rep targets)
- Session template (primary + secondary movements)
- Already-prescribed exercises earlier in the week (for cumulative volume tracking)
- Available exercises + active principles + retrieved knowledge
"""

import json
import logging
import re
import time
from dataclasses import dataclass, field

from complexes import annotate_complexes
from dosing import dose_session
from models import GenerationResult, ValidationResult
from session_prompt import prompt_content_blocks
from validate import storable_errors, validate_session

from shared.config import Settings
from shared.constants import (
    LLM_MAX_TOKENS_CEILING,
    LLM_REQUEST_TIMEOUT_S,
)
from shared.llm import (
    LLMErrorResponse,
    LLMRefusal,
    create_message_with_retries,
    json_schema_kwargs,
    message_text,
    response_cost,
    sampling_kwargs,
    served_provider,
    thinking_kwargs,
    usage_tokens,
)

logger = logging.getLogger(__name__)


# ── JSON parsing ───────────────────────────────────────────────

def _is_exercise_list(result) -> bool:
    """A parsed result is usable only if it's a list of dicts (empty is fine).

    A list of strings (`["Snatch 5x2 @75%", ...]`) or other non-dict items is
    rejected here so it flows into the parse-retry path instead of reaching the
    caller, where `ex.get(...)` would raise AttributeError and abort the run.
    """
    return isinstance(result, list) and all(isinstance(x, dict) for x in result)


_INT_FIELDS = ("sets", "reps", "rest_seconds", "exercise_order")
_FLOAT_FIELDS = ("intensity_pct", "rpe_target")

# The session reply's schema (STRUCT-1), sent as `output_config.format` so the
# API guarantees a parseable, typed reply: the salvage paths in
# parse_llm_response and the string→number coercion become fallbacks for
# replies produced without it. Field list mirrors the prompt's Instructions
# block. `exercise_name` stays a free string — the catalogue is per program and
# a per-program enum would recompile the grammar and invalidate the prompt
# cache each time; validate_exercise_names + the validation retry cover it.
SESSION_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "exercises": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "exercise_name": {"type": "string"},
                    "exercise_order": {"type": "integer"},
                    "sets": {"type": "integer"},
                    "reps": {"type": "integer"},
                    "intensity_pct": {"type": ["number", "null"]},
                    "intensity_reference": {"type": "string"},
                    "rest_seconds": {"type": "integer"},
                    "rpe_target": {"type": "number"},
                    "selection_rationale": {"type": "string"},
                    "source_principle_ids": {"type": "array", "items": {"type": "integer"}},
                },
                "required": ["exercise_name", "exercise_order", "sets", "reps", "intensity_pct",
                             "intensity_reference", "rest_seconds", "rpe_target",
                             "selection_rationale", "source_principle_ids"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["exercises"],
    "additionalProperties": False,
}


def _coerce_numeric_fields(exercises: list[dict]) -> list[dict]:
    """Coerce numeric fields the LLM sometimes emits as strings ("75").

    Strings passed validation (which compares via float()) and then crashed
    arithmetic in the orchestrator/resolver, aborting the whole run (AGT-L1).
    Unparseable values become None so validation flags them into a retry.
    Booleans become None too (psycopg2 sends SQL true → INSERT dies), and a
    fractional value in an int field ("2.9" reps) is rejected rather than
    silently truncated past the Prilepin reps/set check (audit2-L1).
    """
    for ex in exercises:
        for key in _INT_FIELDS:
            if key in ex and ex[key] is not None:
                if isinstance(ex[key], bool):
                    ex[key] = None
                    continue
                try:
                    as_float = float(ex[key])
                    ex[key] = int(as_float) if as_float.is_integer() else None
                except (TypeError, ValueError):
                    ex[key] = None
        for key in _FLOAT_FIELDS:
            if key in ex and ex[key] is not None:
                if isinstance(ex[key], bool):
                    ex[key] = None
                    continue
                try:
                    ex[key] = float(ex[key])
                except (TypeError, ValueError):
                    ex[key] = None
        # source_principle_ids is an INT[]; a non-int element ("P-3") or a bare
        # scalar passed parse+validate and then IntegrityError'd the save after
        # all LLM spend (audit5-M4). Keep int-castable elements, drop the rest.
        if "source_principle_ids" in ex:
            ex["source_principle_ids"] = _coerce_int_list(ex["source_principle_ids"])
    return exercises


def _coerce_int_list(value) -> list[int]:
    """Best-effort list-of-ints from LLM output (scalar → [scalar], junk dropped)."""
    if value is None:
        return []
    items = value if isinstance(value, list) else [value]
    out: list[int] = []
    for item in items:
        if isinstance(item, bool) or item is None:
            continue
        try:
            f = float(item)
        except (TypeError, ValueError):
            continue
        if f.is_integer():
            out.append(int(f))
    return out


def parse_llm_response(raw_response: str) -> list[dict]:
    """Parse LLM response into exercise list.

    Handles: markdown fences, preamble text, single-object responses, and
    numeric fields emitted as strings (coerced once here — AGT-L1).
    Raises ValueError if all parsing attempts fail or the parsed JSON is not a
    list of objects (so malformed-but-parseable output triggers a retry).
    """
    text = raw_response.strip()
    text = re.sub(r"^```(?:json)?\s*\n?", "", text)
    text = re.sub(r"\n?```\s*$", "", text)
    text = text.strip()

    # Direct parse — the schema reply is {"exercises": [...]}; a bare array or a
    # single object are the pre-schema shapes.
    try:
        result = json.loads(text)
        if isinstance(result, dict) and isinstance(result.get("exercises"), list):
            result = result["exercises"]
        elif isinstance(result, dict):
            result = [result]
        if _is_exercise_list(result):
            return _coerce_numeric_fields(result)
    except json.JSONDecodeError:
        pass

    # Find JSON array in response — skip empty arrays so [] inside a dict field
    # doesn't shadow the real object that follows
    match = re.search(r"\[[\s\S]*\]", text)
    if match:
        try:
            result = json.loads(match.group())
            if _is_exercise_list(result) and len(result) > 0:
                return _coerce_numeric_fields(result)
        except json.JSONDecodeError:
            pass

    # Find JSON object and wrap
    match = re.search(r"\{[\s\S]*\}", text)
    if match:
        try:
            result = json.loads(match.group())
            if isinstance(result, dict):
                return _coerce_numeric_fields([result])
        except json.JSONDecodeError:
            pass

    raise ValueError(f"Could not parse JSON from LLM response: {text[:200]}...")


def validate_exercise_names(
    exercises: list[dict],
    available_exercises: list[str],
) -> list[str]:
    """Check that all exercise names match the available list.

    Returns list of error strings for mismatched names.
    """
    available_lower = {name.lower(): name for name in available_exercises}
    errors = []
    for ex in exercises:
        # exercise_name may be present-but-null in LLM output; coerce to str so
        # .lower() never raises (a blank name still fails the membership check).
        name = str(ex.get("exercise_name") or "")
        if name.lower() not in available_lower:
            # A blank name substring-matches every catalogue entry — suggest
            # nothing rather than the first 3 alphabetical exercises (AGT-L8).
            close = [n for n in available_exercises
                     if name.lower() in n.lower() or n.lower() in name.lower()] if name else []
            if close:
                errors.append(
                    f"Unknown exercise '{name}'. Did you mean: {', '.join(close[:3])}?"
                )
            else:
                errors.append(f"Unknown exercise '{name}'. Not in available exercises list.")
    return errors


# ── Session generation with retries ───────────────────────────

def _repair_suffix(exercises: list[dict], problem: str, errors: list[str], instruction: str) -> str:
    """The retry tail: the previous attempt's exercises and its errors, so the
    model repairs that session instead of writing a new one blind (Self-Refine
    with external feedback). Below the marker, so the cached prefix is kept."""
    previous = [{k: ex.get(k) for k in ("exercise_order", "exercise_name", "sets", "reps", "intensity_pct",
                                        "intensity_reference")} for ex in exercises]
    return (f"\n\nIMPORTANT: Your previous response {problem}:\n"
            + "\n".join(f"- {e}" for e in errors)
            + "\nYour previous exercises were:\n" + json.dumps(previous, ensure_ascii=False, default=str)
            + f"\n{instruction}")


@dataclass
class _AttemptUsage:
    """What one attempt used, for its generation_log row and the session's
    cost — one number for both (BUG-75). Built fresh per attempt, so a failed
    call's row never carries the previous attempt's tokens or cost (BUG-36)."""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0
    cache_creation: int = 0
    cost_usd: float = 0.0              # `response_cost`: the bill, else the estimate at the served tier
    provider: str | None = None        # who served it (OpenRouter); None without a reply
    duration_ms: int = 0               # the call's wall time, its own waits and re-sends included

    @classmethod
    def of(cls, response, model: str) -> "_AttemptUsage":
        tokens = usage_tokens(response.usage)
        return cls(tokens["input"], tokens["output"], tokens["cache_read"], tokens["cache_creation"],
                   cost_usd=response_cost(response, model)[0], provider=served_provider(response))


@dataclass
class _SessionUsage:
    """Usage summed over ALL of a session's attempts: each retry is a full paid
    call, and the totals feed the orchestrator's per-program cost guard, which
    undercounted by up to max_attempts× when only the last one was returned (A-M2)."""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0
    cache_creation: int = 0
    cost_usd: float = 0.0

    def add(self, used: _AttemptUsage) -> None:
        self.input_tokens += used.input_tokens
        self.output_tokens += used.output_tokens
        self.cache_read += used.cache_read
        self.cache_creation += used.cache_creation
        self.cost_usd += used.cost_usd

    def result(self, status: str, exercises: list[dict] | None, raw_response: str, attempt: int,
               error_message: str | None = None) -> GenerationResult:
        return GenerationResult(
            exercises=exercises, raw_response=raw_response, input_tokens=self.input_tokens,
            output_tokens=self.output_tokens, status=status, error_message=error_message, attempt_number=attempt,
            cache_read_tokens=self.cache_read, cache_creation_tokens=self.cache_creation, cost_usd=self.cost_usd)


@dataclass
class _Reply:
    """One call's outcome: the reply's text, or the error that ended the call.
    `used` is set on both, because a refused reply is still paid (BUG-8)."""
    used: _AttemptUsage
    text: str = ""
    truncated: bool = False            # the output budget ran out (stop_reason=max_tokens)
    error: Exception | None = None


def _call_llm(client, *, spend_role: str = "generate", **request) -> _Reply:
    """Send one attempt. Failures of the call — API errors, timeouts and the
    deadline, an error or unreadable body, a refusal — come back as
    `_Reply.error` for the retry loop. Anything else is a bug in our code: it
    propagates, instead of being re-sent and slept on until retries run out."""
    from anthropic import APIError

    used = _AttemptUsage()
    started = time.perf_counter()
    try:
        response = create_message_with_retries(client, spend_role=spend_role, **request)
        # Usage before text (BUG-8): message_text raises LLMRefusal on a
        # refused / empty reply, and that attempt is still paid.
        used = _AttemptUsage.of(response, request["model"])
        return _Reply(used, message_text(response),        # text blocks only — v5 may lead with thinking
                      truncated=getattr(response, "stop_reason", None) == "max_tokens")
    except (APIError, TimeoutError, LLMErrorResponse, LLMRefusal,
            json.JSONDecodeError) as e:                    # the SDK lets a cut-off 200 body through as this
        return _Reply(used, error=e)
    finally:
        used.duration_ms = round((time.perf_counter() - started) * 1000)    # `used` is the reply's own object


@dataclass
class _Verdict:
    """What checking one reply found; `status` is its generation_log status."""
    status: str
    exercises: list[dict] | None = None
    errors: list[str] = field(default_factory=list)
    error_message: str | None = None                       # the parse error
    validation: ValidationResult | None = None             # None: Step 5 didn't run
    dosing_edits: list[str] | None = None                  # None: dosing didn't run
    retry_suffix: str = ""                                 # appended to the prompt for the next attempt


def _check_reply(
    raw: str,
    *,
    exercise_names: list[str],
    complexes: list[dict] | None,
    week_target: dict,
    session_rep_target: int | None,
    **validation_inputs,
) -> _Verdict:
    """Parse a reply, check its exercise names, dose it (dosing.dose_session)
    and run Step 5. `validation_inputs` go to validate_session."""
    try:
        exercises = parse_llm_response(raw)
    except ValueError as e:
        return _Verdict("parse_error", errors=["parse failure"], error_message=str(e), retry_suffix=(
            "\n\nIMPORTANT: Your previous response was not valid JSON. "
            "Respond with ONLY the JSON object. No markdown, no explanation."))

    name_errors = validate_exercise_names(exercises, exercise_names + [c["name"] for c in (complexes or [])])
    if name_errors:
        return _Verdict("validation_error", exercises, name_errors, retry_suffix=_repair_suffix(
            exercises, "contained invalid exercise names", name_errors,
            "Replace only those exercises, with names from the Available Exercises list exactly as written."))

    # Complexes carry their definition from here on (PLAN-3a): reps = the
    # complex total, complex_id, scheme note — the validator judges them
    # by their competition-lift components.
    exercises = annotate_complexes(exercises, complexes)
    exercises, dosing_edits = dose_session(exercises, week_target, session_rep_target)
    validation = validate_session(session_exercises=exercises, week_target=week_target, **validation_inputs)
    if validation.is_valid:
        return _Verdict("success", exercises, validation=validation, dosing_edits=dosing_edits)
    return _Verdict("validation_error", exercises, list(validation.errors), validation=validation,
                    dosing_edits=dosing_edits, retry_suffix=_repair_suffix(
                        exercises, "failed validation", validation.errors,
                        "Keep every exercise that is not named in an error; change only what the errors require."))


def generate_session_with_retries(
    prompt: str,
    llm_client,
    settings: Settings,
    available_exercise_names: list[str],
    week_target: dict,
    athlete: dict,
    active_principles: list[dict],
    week_cumulative_reps: dict,
    program_id: int,
    week_number: int,
    day_number: int,
    conn,
    fault_exercise_names: list[str] | None = None,
    retrieval_set: list[dict] | None = None,
    week_already_prescribed: list[dict] | None = None,
    available_complexes: list[dict] | None = None,
    session_rep_target: int | None = None,
    deadline: float | None = None,
    stage: str = "generate",
) -> GenerationResult:
    """Generate one session with parse + validation retries.

    deadline: the job's time.monotonic() deadline (BUG-7). No attempt starts
    after it — the session ends with what it has (the best storable candidate,
    flagged, else failed) — and near it a call is sent once, timed out when the
    time runs out (``deadline_call_kwargs``). The call's own waits (429, flex
    retries) and the pause after a failed call stop at it too (BUG-29).

    Retry flow:
    1. LLM call -> parse JSON -> validate names -> validate (Step 5)
    2. Parse error: retry with "respond only with valid JSON" appended
    3. Dosing: code fits sets × reps × % to the week (dosing.dose_session) —
       the model chooses exercises, so number errors don't cost a retry
    4. Validation error: retry with the previous exercises and the errors, asked
       to change only what the errors require (a repair, not a new session)
    5. Max retries exhausted: the storable candidate with the fewest errors is
       returned flagged (status "flagged"), else a failed GenerationResult

    retrieval_set: the labelled knowledge chunks the prompt showed
    ([{"label": "C1", "id": …, "similarity": …}, …]); written to
    generation_log.retrieval_set on every attempt so retrieval can be audited
    per call (RAG-M5).

    stage: what asked for the session (shared.schema_enums.GENERATION_STAGES),
    recorded on every attempt with its call time and provider (FEAT-36).

    Each attempt's generation_log row is priced with that attempt's cache
    tokens, and carries validate_session's warnings in parsed_response
    (``_log_generation``).
    """
    def _attempt(used: _AttemptUsage, status, raw, exercises=None, **kwargs):
        """This attempt's generation_log row: the session, attempt number, model
        and current prompt are filled in here (CLEAN-4 — they were repeated in
        six call sites). Reads `attempt` / `current_prompt` at call time."""
        _log_generation(conn, program_id, week_number, day_number, attempt, settings.generation_model,
                        current_prompt, raw, exercises, used.input_tokens, used.output_tokens, status,
                        retrieval_set=retrieval_set, cache_read_tokens=used.cache_read,
                        cache_creation_tokens=used.cache_creation, cost_usd=used.cost_usd,
                        stage=stage, duration_ms=used.duration_ms, provider=used.provider, **kwargs)

    max_attempts = settings.max_generation_retries + settings.max_parse_retries
    current_prompt = prompt
    last_raw = ""
    last_errors = ["no attempt was made"]         # why the newest attempt failed
    best: tuple[int, list[dict], list[str], int] | None = None   # (n errors, exercises, errors, attempt)
    totals = _SessionUsage()
    max_tokens = settings.generation_max_tokens   # grows on truncation, see below
    # Request shape per model family: Sonnet 5 / Opus 5 reject `temperature`
    # and run adaptive thinking unless told otherwise; 4.x accept the
    # temperature and ignore thinking when omitted. Resolved once per session.
    # json_schema_kwargs merges its `output_config.format` with the effort's
    # `output_config.effort` — both live under the same key.
    request_kwargs = json_schema_kwargs(SESSION_SCHEMA, {
        **sampling_kwargs(settings.generation_model, settings.generation_temperature),
        **thinking_kwargs(settings.generation_model, settings.generation_thinking, settings.generation_effort),
    })

    deadline_hit = False
    for attempt in range(1, max_attempts + 1):
        call_kwargs = deadline_call_kwargs(deadline)
        if call_kwargs is None:
            logger.error(f"  W{week_number}D{day_number}: job deadline reached — no attempt {attempt}")
            deadline_hit = True
            break
        logger.info(f"  Generating W{week_number}D{day_number} (attempt {attempt}/{max_attempts})")
        reply = _call_llm(
            llm_client,
            base_delay=settings.retry_delay_seconds,
            model=settings.generation_model,
            max_tokens=max_tokens,
            messages=[{"role": "user", "content": prompt_content_blocks(current_prompt)}],
            **request_kwargs,
            **call_kwargs,
        )
        totals.add(reply.used)
        if reply.error is not None:
            logger.error(f"  LLM API error (attempt {attempt}): {reply.error}")
            _attempt(reply.used, "failed", str(reply.error), error_message=str(reply.error))
            last_errors = [f"LLM call failed: {reply.error}"]
            # The only pause (PERF-9): a reply that parsed or validated badly is
            # re-asked at once — waiting helps a failing API, not a bad answer.
            _sleep_before_retry(settings.retry_delay_seconds * attempt, deadline)
            continue
        last_raw = reply.text

        # stop_reason == max_tokens means the output budget ran out — on
        # Sonnet 5 / Opus 5 with adaptive thinking, usually before a single
        # text block was written. Re-sending the same request cannot
        # succeed; grow the budget for the next attempt instead (MODEL-1).
        if reply.truncated:
            grown = min(max_tokens * 2, LLM_MAX_TOKENS_CEILING)
            error_message = (
                f"Response truncated at max_tokens={max_tokens} (stop_reason=max_tokens, "
                f"{reply.used.output_tokens} output tokens, {len(last_raw)} chars of text)"
                + (f" — retrying with max_tokens={grown}" if grown > max_tokens else
                   f" — already at the {LLM_MAX_TOKENS_CEILING} ceiling; set GENERATION_THINKING=disabled "
                   f"or a lower GENERATION_EFFORT for {settings.generation_model}")
            )
            logger.warning(f"  {error_message} (attempt {attempt})")
            _attempt(reply.used, "parse_error", last_raw, error_message=error_message)
            last_errors = [f"response truncated at max_tokens={max_tokens}"]
            max_tokens = grown
            continue

        verdict = _check_reply(
            last_raw,
            exercise_names=list(available_exercise_names),
            complexes=available_complexes,
            week_target=week_target,
            session_rep_target=session_rep_target,
            active_principles=active_principles,
            athlete=athlete,
            week_cumulative_reps=week_cumulative_reps,
            fault_exercise_names=fault_exercise_names,
            week_already_prescribed=week_already_prescribed,
        )
        if verdict.dosing_edits:
            logger.info(f"  Dosing W{week_number}D{day_number}: {verdict.dosing_edits}")
        warnings = verdict.validation.warnings if verdict.validation else None
        _attempt(reply.used, verdict.status, last_raw, verdict.exercises,
                 validation_errors=verdict.errors if verdict.status == "validation_error" else None,
                 validation_warnings=warnings, dosing_edits=verdict.dosing_edits, error_message=verdict.error_message)
        if verdict.status == "success":
            if warnings:
                logger.info(f"  Validation warnings (non-blocking): {warnings}")
            return totals.result("success", verdict.exercises, last_raw, attempt)

        logger.warning(f"  {verdict.status} (attempt {attempt}): {verdict.error_message or verdict.errors}")
        last_errors = verdict.errors
        if verdict.validation and verdict.exercises and not storable_errors(verdict.exercises, athlete):
            n = len(verdict.errors)
            if best is None or n < best[0]:
                best = (n, verdict.exercises, verdict.errors, attempt)
        current_prompt = prompt + verdict.retry_suffix

    # All retries exhausted: keep the best storable candidate, flagged, rather
    # than an empty session the athlete can't train from
    if best is not None:
        n, exercises, errors, attempt = best
        logger.error(f"  W{week_number}D{day_number}: retries exhausted — saving attempt {attempt} "
                     f"with {n} unresolved validation error(s): {errors}")
        _mark_kept_attempt(conn, program_id, week_number, day_number, attempt)
        return totals.result("flagged", exercises, last_raw, max_attempts,
                             f"Saved with unresolved validation errors: {errors}")
    logger.error(
        f"  Failed W{week_number}D{day_number} after {max_attempts} attempts: {last_errors}"
    )
    return totals.result("failed", None, last_raw, max_attempts,
                         f"{'Job deadline reached' if deadline_hit else 'Exhausted retries'}. "
                         f"Last errors: {last_errors}")


def deadline_call_kwargs(deadline: float | None) -> dict | None:
    """Extra `create_message_with_retries` kwargs for a call under the job
    deadline (a time.monotonic() timestamp; BUG-7).

    None: the deadline has passed, so don't send. Closer to it than one request
    timeout (LLM_REQUEST_TIMEOUT_S): a single attempt that times out when the
    time runs out, so a slow reply or a retry can't carry the thread past the
    job timeout. Without a deadline nothing changes: {}.

    Under a deadline the call always carries it (BUG-29): the 429 and
    flex-unavailable waits inside `create_message_with_retries` spend no
    attempt, so `max_attempts=1` never bounded them, and each re-send reused
    the first timeout. With `deadline` the call re-times every send and raises
    `LLMDeadlineExceeded` rather than wait or send past it."""
    if deadline is None:
        return {}
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    if remaining < LLM_REQUEST_TIMEOUT_S:
        return {"max_attempts": 1, "timeout": remaining, "deadline": deadline}
    return {"deadline": deadline}


def _sleep_before_retry(seconds: float, deadline: float | None) -> None:
    """The pause after a failed call, never past the job deadline (BUG-29):
    under a deadline it is cut to the time left, and skipped once that is gone
    — the loop's next deadline check then ends the session."""
    if deadline is not None:
        seconds = min(seconds, deadline - time.monotonic())
        if seconds <= 0:
            return
    time.sleep(seconds)


def _mark_kept_attempt(conn, program_id, week_number, day_number, attempt) -> None:
    """Mark the flagged session's kept candidate in generation_log (BUG-6).

    The status CHECK has no 'flagged' (and a migration isn't worth it), so the
    kept 'validation_error' row gets ``parsed_response._kept = true``; the
    final-attempt reader (``program_audit.final_attempts_sql``) prefers it and
    reports the session as flagged. The newest row with that attempt number is
    the one: a session regenerated on resume logs attempts 1..N again. A
    failure here is logged and ignored — it only costs the marker: the
    savepoint keeps whatever the caller has uncommitted on `conn` (REFAC-40)."""
    try:
        with conn.cursor() as cursor:
            cursor.execute("SAVEPOINT kept_marker")            # released by the commit
            cursor.execute(
                """
                UPDATE generation_log
                SET parsed_response = parsed_response || '{"_kept": true}'::jsonb
                WHERE id = (SELECT MAX(id) FROM generation_log
                            WHERE program_id = %s AND week_number = %s AND day_number = %s
                              AND attempt_number = %s AND parsed_response IS NOT NULL)
                """,
                (program_id, week_number, day_number, attempt),
            )
            conn.commit()
    except Exception as e:                               # noqa: BLE001 — the marker is best-effort
        logger.warning(f"  Could not mark W{week_number}D{day_number} attempt {attempt} as kept: {e}")
        try:
            with conn.cursor() as cursor:
                cursor.execute("ROLLBACK TO SAVEPOINT kept_marker")
        except Exception:                                # noqa: BLE001
            try:                                         # no savepoint: the transaction was already aborted
                conn.rollback()
            except Exception:                            # noqa: BLE001
                pass


def _log_generation(
    conn, program_id, week_number, day_number,
    attempt, model, prompt, raw_response, parsed,
    input_tokens, output_tokens, status,
    validation_errors=None, error_message=None, retrieval_set=None,
    cache_read_tokens=0, cache_creation_tokens=0, validation_warnings=None, cost_usd=0.0,
    dosing_edits=None, stage=None, duration_ms=None, provider=None,
):
    """Insert a row into generation_log (incl. the labelled retrieval set — RAG-M5).

    estimated_cost_usd is `cost_usd`, the attempt's `response_cost`: it includes
    the prompt-cache reads / writes — input_tokens is only the uncached part.
    parsed_response is ``{"exercises": [...], "_validation_warnings": [...], "_dosing_edits": [...],
    "_cache_read_tokens": n, "_cache_creation_tokens": n}``: the table has no
    warnings column, and folding warnings into validation_errors would inflate
    every error count (eval/model_baseline); ``_validation_warnings`` is null
    when Step 5 didn't run on the attempt. The cache counts (PERF-5) are on
    every paid attempt, so the prompt-cache hit rate can be read back; a paid
    reply that didn't parse has only them. NULL: the call failed unpaid.
    created_at is the clock, not the column's NOW(): that is the transaction's
    start, which for the first session is before RETRIEVE (FEAT-36).
    """
    record: dict = {}
    if parsed is not None:             # an empty list too: its warnings and edits are kept (REFAC-31)
        record |= {"exercises": parsed, "_validation_warnings": validation_warnings, "_dosing_edits": dosing_edits}
    if parsed is not None or input_tokens or output_tokens or cache_read_tokens or cache_creation_tokens:
        record |= {"_cache_read_tokens": cache_read_tokens, "_cache_creation_tokens": cache_creation_tokens}
    parsed_response = json.dumps(record, default=str) if record else None
    with conn.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO generation_log
                (program_id, week_number, day_number, attempt_number,
                 model, prompt_text, raw_response, parsed_response,
                 input_tokens, output_tokens, estimated_cost_usd, status,
                 validation_errors, error_message, stage, duration_ms, provider,
                 retrieval_set, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, clock_timestamp())
            """,
            (
                program_id, week_number, day_number, attempt,
                model, prompt, raw_response,
                parsed_response,
                input_tokens, output_tokens, cost_usd, status,
                validation_errors, error_message, stage, duration_ms, provider,
                json.dumps(retrieval_set, default=str) if retrieval_set is not None else None,
            ),
        )
        conn.commit()
