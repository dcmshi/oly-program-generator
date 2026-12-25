# shared/llm.py
"""
The LLM client: building it, sending with retries, and reading the reply.

The parts that need no client live next door and are re-exported here, so a call
site imports everything from `shared.llm` (REFAC-11):

    llm_models   MODEL_CAPS (prices, thinking / sampling rules), model ids, costs
    llm_schema   structured-output schemas and reply normalisation
    llm_batch    Message Batches
    spend        record_spend (the ledger, COST-2)
"""

import json
import logging
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from shared.constants import (
    FLEX_UNAVAILABLE_RETRIES,
    FLEX_UNAVAILABLE_RETRY_S,
    FLEX_UNAVAILABLE_WAIT_S,
    LLM_MAX_TOKENS_CEILING,
    LLM_REQUEST_TIMEOUT_S,
    RATE_LIMIT_MAX_WAITS,
    RATE_LIMIT_RETRY_S,
)
from shared.llm_batch import BatchRequestFailed, run_message_batch, supports_batches
from shared.llm_models import (
    BATCH_PRICE_MULTIPLIER,
    CACHE_READ_MULTIPLIER,
    CACHE_READ_MULTIPLIER_BY_MODEL,
    CACHE_WRITE_1H_MULTIPLIER,
    CACHE_WRITE_MULTIPLIER,
    DEFAULT_PRICING_PER_MTOK,
    EFFORT_LEVELS,
    FLEX_STANDARD_MULTIPLIER,
    MODEL_CAPS,
    MODEL_PRICING_PER_MTOK,
    OPEN_MODEL_THINKING_BUDGET_TOKENS,
    PROVIDERS,
    THINKING_MODES,
    ModelCaps,
    accepts_sampling_params,
    billed_cost,
    cache_read_multiplier,
    canonical_model,
    caps_for,
    estimate_cost,
    openrouter_model_id,
    pricing_for,
    response_cost,
    sampling_kwargs,
    served_provider,
    served_tier,
    thinking_kwargs,
    usage_tokens,
)
from shared.llm_schema import (
    adapt_schema_request,
    all_required_schema,
    json_schema_kwargs,
    normalize_schema_reply,
    request_schema,
    restore_enum_case,
    schema_from_model,
    strip_optional_nulls,
)
from shared.retry import backoff_delay, parse_retry_after
from shared.spend import record_spend

if TYPE_CHECKING:   # the SDK costs ~0.4 s to import and the web process never calls it (PERF-23)
    from anthropic import Anthropic
    from anthropic.resources import Messages

    from shared.config import Settings

__all__ = [
    # llm_models
    "BATCH_PRICE_MULTIPLIER", "CACHE_READ_MULTIPLIER", "CACHE_READ_MULTIPLIER_BY_MODEL", "CACHE_WRITE_1H_MULTIPLIER",
    "CACHE_WRITE_MULTIPLIER", "DEFAULT_PRICING_PER_MTOK", "EFFORT_LEVELS", "FLEX_STANDARD_MULTIPLIER", "MODEL_CAPS",
    "MODEL_PRICING_PER_MTOK", "OPEN_MODEL_THINKING_BUDGET_TOKENS", "PROVIDERS", "THINKING_MODES", "ModelCaps",
    "accepts_sampling_params", "billed_cost", "cache_read_multiplier", "canonical_model", "caps_for", "estimate_cost",
    "openrouter_model_id", "pricing_for", "response_cost", "sampling_kwargs", "served_provider", "served_tier", "thinking_kwargs",
    "usage_tokens",
    # llm_schema
    "all_required_schema", "json_schema_kwargs", "restore_enum_case", "schema_from_model", "strip_optional_nulls",
    # llm_batch, spend
    "BatchRequestFailed", "record_spend", "run_message_batch", "supports_batches",
    # here
    "ACCOUNT_ERROR_STATUS_CODES", "OPENROUTER_BASE_URL", "RETRYABLE_STATUS_CODES", "FlexUnavailable",
    "LLMAccountError", "LLMClient", "LLMDeadlineExceeded", "LLMErrorResponse", "LLMRefusal", "LLMRunStop",
    "create_llm_client", "create_message_growing", "create_message_with_retries", "is_refusal", "light_model_for",
    "message_text", "openrouter_routing", "parse_llm_json", "request_extras",
]

logger = logging.getLogger(__name__)

OPENROUTER_BASE_URL = "https://openrouter.ai/api"
_NON_TEXT_BLOCK_TYPES = frozenset({
    "thinking", "redacted_thinking", "tool_use", "server_tool_use", "fallback",
    "web_search_tool_result", "web_fetch_tool_result",
})


# ── Reading a reply ───────────────────────────────────────────────────────

def parse_llm_json(raw_text: str):
    """Parse JSON from an LLM response, stripping markdown code fences.

    Consolidates three hand-rolled fence-strippers (pipeline, classifier,
    principle_extractor) — the classifier's used `lstrip("json")`, a character-set
    strip that only worked because JSON starts with `{` (I-L8). Raises
    json.JSONDecodeError on unparseable input so callers keep their own handling.
    """
    text = raw_text.strip()
    text = re.sub(r"^```(?:json)?\s*\n?", "", text)
    text = re.sub(r"\n?```\s*$", "", text)
    return json.loads(text.strip())


class LLMRefusal(RuntimeError):
    """The model's safety classifiers declined the request (stop_reason='refusal')."""


def message_text(response) -> str:
    """Concatenate the text blocks of a Messages response.

    Claude 5 models run adaptive thinking by default, so `content[0]` can be a
    thinking block rather than the answer; indexing it broke every caller that
    read `response.content[0].text`. Skips thinking / tool blocks, and raises
    LLMRefusal when the response is an empty refusal so callers surface it
    instead of trying to parse "".
    """
    parts = []
    for block in getattr(response, "content", None) or []:
        if getattr(block, "type", "text") in _NON_TEXT_BLOCK_TYPES:
            continue
        text = getattr(block, "text", None)
        if isinstance(text, str):
            parts.append(text)
    text = "".join(parts)
    if not text and getattr(response, "stop_reason", None) == "refusal":
        raise LLMRefusal("model declined the request (stop_reason='refusal')")
    return text


_REFUSAL_OPENER_RE = re.compile(
    r"^\W*(?:sorry\b|i\s+(?:can'?t|cannot|can\s+not|won'?t|am\s+(?:not\s+able|unable))\b|"
    r"i[’']?m\s+(?:not\s+able|unable|sorry)\b)", re.IGNORECASE)
_REFUSAL_TOPIC_RE = re.compile(r"copyright|transcri|reproduc|verbatim|word[- ]for[- ]word", re.IGNORECASE)


def is_refusal(response=None, text: str | None = None) -> bool:
    """True when a reply declines the task instead of doing it: stop_reason
    'refusal', or text that opens with a decline ("I can't transcribe these
    pages …") and is about copying the source. Some models answer transcription
    requests this way with stop_reason 'end_turn' — stored as page text, the
    decline would enter the corpus."""
    if response is not None and getattr(response, "stop_reason", None) == "refusal":
        return True
    if text is None:
        return False
    head = text.lstrip()[:600]
    return bool(_REFUSAL_OPENER_RE.search(head) and _REFUSAL_TOPIC_RE.search(head))


# ── Provider routing ──────────────────────────────────────────────────────

def openrouter_routing(sort: str, ignore: str | list[str] | None = None) -> dict:
    """OpenRouter's `provider` request field for a sort order (MODEL-3).

    `require_parameters` restricts the pick to providers that support every
    parameter sent — structured outputs above all, which the cheapest backends
    don't always serve. "none" / "" leaves the order to OpenRouter. `ignore`
    (OPENROUTER_PROVIDER_IGNORE, comma-separated or a list; "none" = no list)
    names providers never to route to — an endpoint that answers with empty
    replies is cheapest exactly because nobody can use it.
    """
    if isinstance(ignore, str):
        ignore = [] if ignore.strip().lower() == "none" else [s.strip() for s in ignore.split(",") if s.strip()]
    provider: dict = {}
    if sort and sort != "none":
        provider.update({"sort": sort, "require_parameters": True})
    if ignore:
        provider["ignore"] = list(ignore)
    return {"provider": provider} if provider else {}


def request_extras(client, model: str | None = None, *, flex: bool = True) -> dict:
    """`{"extra_body": …}` carrying the client's OpenRouter routing, else `{}`.

    Under price routing an OpenAI model also asks for the flex tier, which the
    price sort alone never selects (`flex=False` asks for standard processing —
    the fallback when flex is unavailable). Every `messages.create` goes through
    `create_message_with_retries`, which applies this; a call site that calls
    the SDK directly spreads it in."""
    routing = getattr(client, "openrouter_routing", None)
    if not isinstance(routing, dict) or not routing:      # a test double's attribute is not a dict
        return {}
    body = dict(routing)
    if flex and caps_for(model).flex and routing.get("provider", {}).get("sort") == "price":
        body["service_tier"] = "flex"
    return {"extra_body": body}


# ── Errors ────────────────────────────────────────────────────────────────

class LLMErrorResponse(RuntimeError):
    """An error delivered as an HTTP 200 body (`{"type": "error", "error": …}`).

    OpenRouter does this when the routed provider fails after accepting the
    request — e.g. OpenAI's flex tier under load ("Flex processing is
    temporarily unavailable", 2026-10-12). The SDK parses it as a Message with
    `content=None`, which read as an empty reply: 20 of 30 Kono OCR groups came
    back blank before this was caught. Retryable."""

    def __init__(self, error):
        self.error = error if isinstance(error, dict) else getattr(error, "__dict__", {}) or {}
        super().__init__(self.error.get("message") or str(error))


def _error_body(response):
    """The error payload of a 200 response that is really an error, else None."""
    if getattr(response, "type", None) != "error":
        return None
    error = getattr(response, "error", None)
    if error is None:
        error = (getattr(response, "model_extra", None) or {}).get("error")
    return error or {"message": "error response with no detail"}


def _is_flex_unavailable(exc: "LLMErrorResponse") -> bool:
    msg = str(exc.error.get("message", "")).lower()
    return "flex" in msg or "standard processing" in msg


class LLMRunStop(BaseException):  # noqa: N818 — an operator stop, like KeyboardInterrupt
    """No further LLM call in this run can succeed: stop it. A BaseException on
    purpose, like KeyboardInterrupt, so the per-section / per-attempt
    `except Exception` handlers (which log and carry on) must not swallow it.
    `pipeline.ingest` marks the run failed (resumable) and re-raises;
    `orchestrator.run` fails the program (the draft stays resumable); EXPLAIN
    records it in the rationale. Catch this base, not a subclass."""


class FlexUnavailable(LLMRunStop):
    """The flex tier stayed unavailable and standard processing (2x) was not
    approved (FLEX_FALLBACK)."""


class LLMAccountError(LLMRunStop):
    """The provider refused the account, not the request: an expired or invalid
    key (401) or no credit left (402). Every later call fails the same way, so
    retrying each session four times only stored empty sessions labelled
    "parse failure" (2026-12-09: the OpenRouter key expired mid-session)."""


class LLMDeadlineExceeded(TimeoutError):
    """The caller's `deadline` (create_message_with_retries) passed, or the next
    wait would outlast it, before a reply arrived (BUG-29). An ordinary
    Exception — one call ran out of time, the run itself is not stopped — so
    generate's attempt loop logs it and then ends the session at its own
    deadline check. `__cause__` is the last transient error, when there was one."""


# HTTP statuses worth retrying: rate limit, server errors, Anthropic overloaded
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 529})
# Account-level refusals: no retry, stop the run (403 is not here — OpenRouter
# uses it for a moderation flag on one request)
ACCOUNT_ERROR_STATUS_CODES = frozenset({401, 402})


def _is_account_error_code(code) -> bool:
    """A 200-body error's `code` may arrive as an int or a string ("402", BUG-35)."""
    try:
        return int(code) in ACCOUNT_ERROR_STATUS_CODES
    except (TypeError, ValueError):
        return False


# ── Flex fallback ─────────────────────────────────────────────────────────
# One decision per process: once the operator chose standard or abort, every
# later flex failure (any thread) follows it without asking again.
_flex_lock = threading.Lock()
_flex_decision: dict[str, Any] = {"choice": None, "waited_at": 0.0}


def _stdin_is_interactive() -> bool:
    try:
        return bool(sys.stdin) and sys.stdin.isatty()
    except (AttributeError, ValueError, OSError):
        return False


def _flex_fallback_choice(policy: str, model: str, exc: "LLMErrorResponse", seen_wait: float) -> str:
    """"standard" (re-send at standard processing) or "wait" (retry flex after
    a pause), or raise FlexUnavailable. The lock makes every thread that hits
    an outage block on the one prompt — the pipeline stops until answered.
    `seen_wait` is the last wait this caller already retried after: a newer
    one (another thread chose "wait" meanwhile) means retry flex, not re-ask."""
    abort_msg = (f"Flex tier unavailable for {model} ({exc}) and standard processing (2x the flex price) "
                 f"was not approved. Retry later, or set FLEX_FALLBACK=standard to pay standard pricing.")
    with _flex_lock:
        choice = _flex_decision["choice"]
        if choice == "standard" or policy == "standard":
            return "standard"
        if choice == "abort":
            raise FlexUnavailable(abort_msg)
        if float(_flex_decision["waited_at"]) > seen_wait:
            return "wait"                      # another thread chose to wait meanwhile — retry flex, don't re-ask
        if policy == "fail" or not _stdin_is_interactive():
            _flex_decision["choice"] = "abort"
            logger.error(abort_msg)
            raise FlexUnavailable(abort_msg)
        while True:
            sys.stderr.write(
                f"\n*** Flex tier unavailable for {model}: {exc}\n"
                f"    [s] continue at standard processing (2x price) for the rest of this run\n"
                f"    [w] wait {FLEX_UNAVAILABLE_WAIT_S:.0f}s and retry flex\n"
                f"    [a] abort (default)\n    > ")
            sys.stderr.flush()
            answer = (sys.stdin.readline() or "a").strip().lower()[:1] or "a"
            if answer == "s":
                _flex_decision["choice"] = "standard"
                return "standard"
            if answer == "a":
                _flex_decision["choice"] = "abort"
                raise FlexUnavailable(abort_msg)
            if answer == "w":
                break
        logger.warning(f"Flex tier unavailable — waiting {FLEX_UNAVAILABLE_WAIT_S:.0f}s before retrying flex")
        time.sleep(FLEX_UNAVAILABLE_WAIT_S)
        _flex_decision["waited_at"] = time.monotonic()
        return "wait"


# ── Sending ───────────────────────────────────────────────────────────────

def create_message_with_retries(client, *, max_attempts: int = 3, base_delay: float = 2.0,
                                deadline: float | None = None, **kwargs):
    """client.messages.create with exponential backoff on transient errors.

    Retries connection errors, timeouts, rate limits, 5xx/overloaded
    responses and errors delivered in a 200 body (`LLMErrorResponse`). When the
    flex tier itself is unavailable the call is retried on flex
    (FLEX_UNAVAILABLE_RETRIES, free) and then the client's `flex_fallback`
    policy decides — ask on the terminal / standard / fail — before anything
    is sent at standard processing (twice the price); none of it spends an
    attempt. A refusal to pay standard raises FlexUnavailable.
    An account refusal (401 / 402) raises LLMAccountError at once; other
    non-retryable API errors (bad request) raise immediately, as does the
    last error once attempts are exhausted.

    `spend_role` (ocr / contextualize / principles / …) files the call in the
    open spend ledgers (COST-2); it is not sent.

    `deadline` (a time.monotonic() timestamp, the job deadline; BUG-29) bounds
    the whole call, waits that don't spend an attempt included: every send
    gets the time left as its timeout when that is shorter than the request
    timeout, and LLMDeadlineExceeded is raised instead of a send once it has
    passed, or instead of a wait (429, flex retry, backoff) that would reach
    it. Without one nothing changes.
    """
    from anthropic import APIConnectionError, APIStatusError

    spend_role = kwargs.pop("spend_role", None)
    last_exc = None
    attempt = 0
    rate_limit_waits = 0
    flex = True
    flex_retries = 0
    seen_wait = float(_flex_decision["waited_at"])

    def _wait(delay: float) -> None:
        """Sleep before a re-send — or, when the wait would reach the deadline
        (no re-send could follow it), stop now."""
        if deadline is not None and time.monotonic() + delay >= deadline:
            raise LLMDeadlineExceeded(
                f"job deadline reached while waiting to retry the LLM call (last error: {last_exc})"
            ) from last_exc
        time.sleep(delay)

    while True:
        attempt += 1
        try:
            request: dict[str, Any] = {**request_extras(client, kwargs.get("model"), flex=flex), **kwargs}
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise LLMDeadlineExceeded(
                        "job deadline reached before the LLM call could be sent"
                        + (f" (last error: {last_exc})" if last_exc else "")
                    ) from last_exc
                # the time left, when shorter than this request's own timeout
                # (the caller's, else the client's LLM_REQUEST_TIMEOUT_S)
                own = request.get("timeout")
                limit = float(own) if isinstance(own, (int, float)) and not isinstance(own, bool) else (
                    LLM_REQUEST_TIMEOUT_S if own is None else None)
                if limit is not None and remaining < limit:
                    request["timeout"] = remaining
            if "temperature" in request:     # not an SDK argument since anthropic 1.0; open models still take it
                request["extra_body"] = {**request.get("extra_body", {}), "temperature": request.pop("temperature")}
            original_schema = adapt_schema_request(request)
            response = client.messages.create(**request)
            error = _error_body(response)
            if error is not None:
                raise LLMErrorResponse(error)
            record_spend(spend_role, request.get("model"), response)
            schema = original_schema or request_schema(request)
            return (normalize_schema_reply(response, schema, strip_nulls=original_schema is not None)
                    if schema else response)
        except LLMErrorResponse as e:
            last_exc = e
            if _is_account_error_code(e.error.get("code")):
                raise LLMAccountError(f"{e.error.get('code')}: {e.error.get('message', '')}") from e
            if flex and _is_flex_unavailable(e) and request.get("extra_body", {}).get("service_tier") == "flex":
                attempt -= 1
                if flex_retries < FLEX_UNAVAILABLE_RETRIES and _flex_decision["choice"] != "standard":
                    flex_retries += 1
                    logger.warning(f"Flex tier unavailable ({e}); retrying flex in {FLEX_UNAVAILABLE_RETRY_S:.0f}s "
                                   f"({flex_retries}/{FLEX_UNAVAILABLE_RETRIES})")
                    _wait(FLEX_UNAVAILABLE_RETRY_S)
                    continue
                choice = _flex_fallback_choice(getattr(client, "flex_fallback", "ask") or "ask",
                                               kwargs.get("model", "?"), e, seen_wait)
                if choice == "wait":
                    flex_retries = 0
                    seen_wait = float(_flex_decision["waited_at"])
                    continue
                logger.warning(f"Flex tier unavailable ({e}) — re-sending at standard processing")
                flex = False
                continue
        except APIConnectionError as e:  # includes APITimeoutError
            last_exc = e
        except APIStatusError as e:  # includes RateLimitError (429), 5xx, 529
            if e.status_code in ACCOUNT_ERROR_STATUS_CODES:
                raise LLMAccountError(f"{e.status_code}: {e.message}") from e
            if e.status_code not in RETRYABLE_STATUS_CODES:
                raise
            last_exc = e
            if e.status_code == 429 and rate_limit_waits < RATE_LIMIT_MAX_WAITS:
                # A per-minute cap (OpenRouter: 20 rpm for Haiku on new accounts) is
                # not a transient fault — wait for the window, honour Retry-After,
                # and don't spend the attempt budget on it.
                rate_limit_waits += 1
                attempt -= 1
                delay = max(RATE_LIMIT_RETRY_S, parse_retry_after(getattr(e.response, "headers", None)) or 0.0)
                logger.warning(f"Rate limited (429); waiting {delay:.0f}s ({rate_limit_waits}/{RATE_LIMIT_MAX_WAITS})")
                _wait(delay)
                continue
        if attempt < max_attempts:
            delay = backoff_delay(attempt, base=base_delay)
            logger.warning(
                f"LLM call failed ({type(last_exc).__name__}: {last_exc}); "
                f"retrying in {delay:.0f}s (attempt {attempt}/{max_attempts})"
            )
            _wait(delay)
            continue
        raise last_exc


def create_message_growing(client, *, max_tokens: int, ceiling: int | None = None,
                           label: str = "LLM call", max_attempts: int = 3, **kwargs):
    """`create_message_with_retries` that re-sends with a doubled `max_tokens`
    (up to `ceiling`, default LLM_MAX_TOKENS_CEILING) whenever the response
    stops on `max_tokens`. A truncated JSON payload (a program template, a
    principle list) is worthless, and on Sonnet 5 / Opus 5 adaptive thinking
    can spend the whole budget before any text — so re-sending the same
    request never helps; a bigger budget does. Returns the final response.
    """
    ceiling = ceiling or LLM_MAX_TOKENS_CEILING
    budget = max_tokens
    while True:
        response = create_message_with_retries(client, max_tokens=budget, max_attempts=max_attempts, **kwargs)
        if getattr(response, "stop_reason", None) != "max_tokens" or budget >= ceiling:
            return response
        grown = min(budget * 2, ceiling)
        logger.warning(f"{label}: response truncated at max_tokens={budget} — retrying with {grown}")
        budget = grown


# ── The client ────────────────────────────────────────────────────────────

@dataclass(frozen=True, eq=False)
class LLMClient:
    """An SDK client plus the two things every request needs from Settings: the
    OpenRouter routing (`request_extras`) and the flex policy. Calls go through
    `messages`; anything else of the SDK is on `sdk`."""

    sdk: "Anthropic"
    openrouter_routing: dict = field(default_factory=dict)
    flex_fallback: str = "ask"

    @property
    def messages(self) -> "Messages":
        return self.sdk.messages


def create_llm_client(settings: "Settings") -> LLMClient:
    """The one place an Anthropic-SDK client is built (agent, ingestion, eval).

    `settings.llm_provider` picks the endpoint: the first-party API with
    ANTHROPIC_API_KEY, or OpenRouter's Anthropic-compatible endpoint with
    OPENROUTER_API_KEY (Settings has already rewritten the model ids).
    """
    from anthropic import Anthropic

    provider = settings.llm_provider or "anthropic"
    if provider == "openrouter":
        if not settings.openrouter_api_key:
            raise ValueError("OPENROUTER_API_KEY is required when LLM_PROVIDER=openrouter. Set it in .env.")
        sdk = Anthropic(
            api_key=settings.openrouter_api_key,
            base_url=settings.llm_base_url or OPENROUTER_BASE_URL,
            timeout=LLM_REQUEST_TIMEOUT_S, max_retries=0,   # our wrapper retries, with logging
        )
        return LLMClient(sdk, openrouter_routing(settings.openrouter_provider_sort, settings.openrouter_provider_ignore),
                         settings.flex_fallback or "ask")
    if provider != "anthropic":
        raise ValueError(f"LLM_PROVIDER must be one of {PROVIDERS}, got {provider!r}")
    if not settings.anthropic_api_key:
        raise ValueError(
            "ANTHROPIC_API_KEY is required. Set it in .env or as an environment variable."
        )
    return LLMClient(Anthropic(api_key=settings.anthropic_api_key, timeout=LLM_REQUEST_TIMEOUT_S, max_retries=0))


def light_model_for(settings, explicit: str | None = None) -> str:
    """The model for a cheap label/summary task: an explicit CLI/API choice wins,
    then ``settings.light_model``, then ``settings.llm_model`` (for callers built
    with a partial settings object)."""
    if explicit:
        return explicit
    light = getattr(settings, "light_model", None)
    return light if isinstance(light, str) and light else settings.llm_model
