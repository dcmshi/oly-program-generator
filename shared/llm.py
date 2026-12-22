# shared/llm.py
"""
LLM client initialization. Single Anthropic client shared across agent steps.
"""

import json
import logging
import re
import sys
import threading
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:   # the SDK costs ~0.4 s to import and the web process never calls it (PERF-23)
    from anthropic import Anthropic

    from shared.config import Settings

logger = logging.getLogger(__name__)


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

# ── Model capabilities & pricing ──────────────────────────────────────────
# USD per million tokens (input, output), every row checked against OpenRouter on
# 2026-12-22 (`python -m eval.openrouter_prices --check`, MODEL-6). Keys are
# id prefixes so dated snapshots (claude-haiku-4-5-20251001) resolve by
# longest-prefix match. Unknown ids fall back to DEFAULT_PRICING_PER_MTOK with
# a single warning — cost tracking must never crash a run.
MODEL_PRICING_PER_MTOK: dict[str, tuple[float, float]] = {
    "claude-haiku-4-5": (1.0, 5.0),
    "claude-sonnet-4-5": (3.0, 15.0),   # retired 2026-11-30; kept to price old logs
    "claude-sonnet-4-6": (3.0, 15.0),
    "claude-sonnet-5": (2.0, 10.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-opus-4-5": (5.0, 25.0),
    "claude-opus-4-6": (5.0, 25.0),
    "claude-opus-4-7": (5.0, 25.0),
    "claude-opus-4-8": (5.0, 25.0),
    "claude-opus-5": (5.0, 25.0),
    # Current Claude ids (BUG-5, list price 2026-12-08)
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-opus-5-5": (4.0, 20.0),
    "claude-fable-5": (10.0, 50.0),
    "claude-fable-5-1": (10.0, 50.0),
    "claude-fable-5-2": (8.0, 40.0),
    # Open models via OpenRouter: the endpoint eval.openrouter_prices picks (the
    # cheapest healthy one with structured outputs at its default call mix),
    # 2026-12-22. These move often; the bill is what counts.
    "z-ai/glm-5.3-flash": (0.0375, 0.125),          # fireworks/spot/flex
    "deepseek/deepseek-v4.1-flash": (0.03, 0.30),   # relace/prime
    "qwen/qwen3.8-flash": (0.15, 0.47),             # alibaba
    "moonshotai/kimi-k3": (0.3064, 10.656),         # wafer/us
    "moonshotai/kimi-k3.1-pro": (0.30, 8.00),       # kt/mxfp4
    # OpenAI via OpenRouter, flex tier (MODEL-3, 2026-10-11; standard is 2 / 10 —
    # FLEX_STANDARD_MULTIPLIER, applied by estimate_cost(service_tier="standard"))
    "openai/gpt-6.1-sol": (1.00, 5.00),
    # GPT 6.2 Sol has no flex endpoint on OpenRouter (MODEL-5a, 2026-12-10: the
    # cheapest is Azure at $2 / $10, and a flex request is served there at that
    # price — billed 2.2× 6.1 per session), so its entry is the standard rate.
    "openai/gpt-6.2-sol": (2.00, 10.00),
    # GPT 6.1 Terra: flex is half its $1 / $5 standard (openai/flex $0.50 / $2.50,
    # MODEL-5a, 2026-12-10).
    "openai/gpt-6.1-terra": (0.50, 2.50),
}
# _FLEX_TIER_PREFIXES models whose table entry is the standard rate, not flex
# (no flex endpoint), so a standard-tier call is never doubled.
_STANDARD_RATE_PRICED = ("openai/gpt-6.2-sol",)
DEFAULT_PRICING_PER_MTOK = MODEL_PRICING_PER_MTOK["claude-sonnet-4-6"]
# Prompt-cache multipliers on the input rate (5-minute ephemeral cache).
CACHE_READ_MULTIPLIER = 0.1
CACHE_WRITE_MULTIPLIER = 1.25
# Models whose cache reads aren't priced at CACHE_READ_MULTIPLIER (MODEL-7), from
# OpenRouter's `input_cache_read` on 2026-12-22 — for the open models, that of the
# endpoint their MODEL_PRICING_PER_MTOK row comes from, so change the two together.
# Keys are id prefixes in the same form. (Claude Fable 5 itself is at the usual 0.1.)
CACHE_READ_MULTIPLIER_BY_MODEL: dict[str, float] = {
    "claude-sonnet-5-5": 0.05,
    "claude-opus-5-5": 0.05,
    "claude-fable-5-1": 0.025,
    "claude-fable-5-2": 0.025,
    "openai/gpt-6.1-sol": 0.05,
    "openai/gpt-6.2-sol": 0.05,
    "openai/gpt-6.1-terra": 0.05,
    "z-ai/glm-5.3-flash": 0.2,               # 0.0075 / 0.0375
    "deepseek/deepseek-v4.1-flash": 0.95,    # 0.0285 / 0.03
    "moonshotai/kimi-k3": 0.471,             # 0.1443 / 0.3064
    "moonshotai/kimi-k3.1-pro": 0.5,         # 0.15 / 0.30
}

# Families that reject non-default `temperature` / `top_p` / `top_k` with a 400:
# Opus 4.7+, Opus 5 / 5.5, Sonnet 5 / 5.5, Haiku 5.5 and the Fable/Mythos tier.
# Sonnet 4.6, Opus 4.6 and Haiku 4.5 still accept one of them.
_NO_SAMPLING_PARAMS_PREFIXES = (
    "claude-sonnet-5", "claude-opus-4-7", "claude-opus-4-8", "claude-opus-5",
    "claude-haiku-5-5", "claude-fable-", "claude-mythos-",
    # OpenAI reasoning models list no `temperature`; with require_parameters
    # sending one leaves no endpoint ("No endpoints found", 404).
    "gpt-",
)
# Families where omitting `thinking` runs adaptive thinking (default-on) …
# Haiku 5.5 is one (effort medium by default) and accepts `disabled` at effort
# high or below, like Sonnet 5 / Opus 5.
_THINKING_DEFAULT_ON_PREFIXES = (
    "claude-sonnet-5", "claude-opus-5", "claude-haiku-5-5", "claude-fable-", "claude-mythos-",
)
_THINKING_ALWAYS_ON_PREFIXES = ("claude-fable-", "claude-mythos-")
# … and the wider set that understands `thinking={"type": "adaptive"}` and
# `output_config={"effort": …}` at all (4.6 and later; Haiku 4.5 takes neither).
_ADAPTIVE_THINKING_PREFIXES = _THINKING_DEFAULT_ON_PREFIXES + (
    "claude-sonnet-4-6", "claude-opus-4-6", "claude-opus-4-7", "claude-opus-4-8",
)
# Open models reached through OpenRouter's Anthropic-compatible endpoint
# (MODEL-2). OpenRouter translates `thinking` / `output_config.effort` for
# them. DeepSeek and Kimi honour `disabled`; GLM-5.3-Flash 400s on it
# ("Reasoning is mandatory for this endpoint") and ignores `effort`, so
# "disabled" there becomes a fixed `budget_tokens` (the one cap it honours;
# DeepSeek in turn ignores a budget — hence per-family handling).
_REASONING_MANDATORY_PREFIXES = ("z-ai/glm-",)
# GPT Sol also 400s on `disabled` ("Reasoning is mandatory"), but adaptive +
# effort low spent 0 reasoning tokens on a schema reply (2026-10-11) — the
# nearest thing to off. A budget there still spent 34.
_EFFORT_CAPPED_PREFIXES = ("openai/gpt-", "google/gemini-")   # Gemini 3.8 Flash / 3.1 Pro: same 400
_EFFORT_CAP = "low"
# Models with no reasoning parameter at all: with `require_parameters` any
# `thinking` field leaves no endpoint (404 "No endpoints found", 2026-10-12).
# The older Mistrals only: mistral-5-*, large-4, medium-3-5 and small-2603 list
# `reasoning` in OpenRouter's supported_parameters (2026-12-22, MODEL-12).
_NO_REASONING_PARAM_PREFIXES = (
    "mistralai/ministral-", "mistralai/mistral-large-2", "mistralai/mistral-medium-3.1",
    "mistralai/mistral-nemo", "mistralai/mistral-small-24b", "mistralai/mistral-small-3.",
)
# Sonnet 5.5 400s on `disabled` the same way ("Reasoning is mandatory for this
# endpoint and cannot be disabled", 2026-10-12) — the same adaptive + low cap.
# Opus 5.5 400s on `disabled` at every effort level (BUG-5); its prefix would
# otherwise match `claude-opus-5` and be sent `disabled`.
_CLAUDE_EFFORT_CAPPED_PREFIXES = ("claude-sonnet-5-5", "claude-opus-5-5")
# OpenAI's flex tier: half the standard rate for slower, best-effort serving.
# OpenRouter's price sort doesn't pick it on its own; the request has to ask.
_FLEX_TIER_PREFIXES = ("openai/",)
# The table prices _FLEX_TIER_PREFIXES models at the flex rate; a call served at
# standard processing (flex unavailable → fallback, or no price routing) costs
# this much more. OpenRouter reports the tier as `usage.service_tier`.
FLEX_STANDARD_MULTIPLIER = 2.0
# OpenAI's strict structured outputs reject an optional property ("'required'
# ... must include every key in properties"); our schemas use Anthropic's
# dialect, which allows them. `create_message_with_retries` translates.
_ALL_REQUIRED_SCHEMA_PREFIXES = ("openai/",)
OPEN_MODEL_THINKING_BUDGET_TOKENS = 1024
THINKING_MODES = ("", "adaptive", "disabled")
EFFORT_LEVELS = ("", "low", "medium", "high", "xhigh", "max")
_NON_TEXT_BLOCK_TYPES = frozenset({
    "thinking", "redacted_thinking", "tool_use", "server_tool_use", "fallback",
    "web_search_tool_result", "web_fetch_tool_result",
})
_warned_unknown_pricing: set[str] = set()

# ── Providers ─────────────────────────────────────────────────────────────
# "anthropic" talks to api.anthropic.com with ANTHROPIC_API_KEY.
# "openrouter" (the default, config.DEFAULT_LLM_PROVIDER) talks to OpenRouter's Anthropic-Messages-compatible endpoint
# with OPENROUTER_API_KEY and OpenRouter's model ids ("anthropic/claude-sonnet-5",
# "anthropic/claude-haiku-4.5"); same SDK, same request shape. No Message
# Batches there — `supports_batches()` is False and --batch falls back to sync.
PROVIDERS = ("anthropic", "openrouter")
OPENROUTER_BASE_URL = "https://openrouter.ai/api"
_OPENROUTER_VENDOR = "anthropic/"
_DATE_SUFFIX_RE = re.compile(r"-\d{8}$")
_MINOR_VERSION_RE = re.compile(r"^(claude-[a-z]+-\d)-(\d)$")


def openrouter_model_id(model: str) -> str:
    """Anthropic id → OpenRouter id: `anthropic/` prefix, dotted minor version,
    no dated snapshot (`claude-haiku-4-5-20251001` → `anthropic/claude-haiku-4.5`).
    Ids that already carry a vendor prefix pass through."""
    if "/" in model:
        return model
    base = _DATE_SUFFIX_RE.sub("", model)
    base = _MINOR_VERSION_RE.sub(r"\1.\2", base)
    return _OPENROUTER_VENDOR + base


def canonical_model(model: str | None) -> str:
    """The Anthropic-style id behind any provider's id, for the family and
    pricing tables: strips a `vendor/` prefix and turns a dotted minor version
    back into dashes (`anthropic/claude-sonnet-4.6` → `claude-sonnet-4-6`)."""
    if not model:
        return ""
    base = model.rsplit("/", 1)[-1]
    return re.sub(r"^(claude-[a-z]+-\d)\.(\d)", r"\1-\2", base)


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
    if not isinstance(routing, dict) or not routing:
        return {}
    body = dict(routing)
    if (flex and model and model.startswith(_FLEX_TIER_PREFIXES)
            and routing.get("provider", {}).get("sort") == "price"):
        body["service_tier"] = "flex"
    return {"extra_body": body}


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


# Account-level refusals: no retry, stop the run (403 is not here — OpenRouter
# uses it for a moderation flag on one request)
ACCOUNT_ERROR_STATUS_CODES = frozenset({401, 402})


def _is_account_error_code(code) -> bool:
    """A 200-body error's `code` may arrive as an int or a string ("402", BUG-35)."""
    try:
        return int(code) in ACCOUNT_ERROR_STATUS_CODES
    except (TypeError, ValueError):
        return False


# One decision per process: once the operator chose standard or abort, every
# later flex failure (any thread) follows it without asking again.
_flex_lock = threading.Lock()
_flex_decision: dict[str, object] = {"choice": None, "waited_at": 0.0}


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
    from shared.constants import FLEX_UNAVAILABLE_WAIT_S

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


def billed_cost(usage) -> float | None:
    """The USD cost OpenRouter reports on a response's usage (`usage.cost`) —
    what was actually billed, at whichever provider served it — or None on the
    first-party API, where `estimate_cost` is all there is."""
    extra = getattr(usage, "model_extra", None)
    value = extra.get("cost") if isinstance(extra, dict) else None
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def supports_batches(settings: "Settings") -> bool:
    """Message Batches exist on the first-party API only."""
    return settings.llm_provider in ("", "anthropic")


def _has_prefix(model: str | None, prefixes: tuple[str, ...]) -> bool:
    return bool(model) and canonical_model(model).startswith(prefixes)


def _is_open_model(model: str | None) -> bool:
    """A vendor-prefixed non-Claude id (`z-ai/glm-5.3-flash`) — reached via OpenRouter."""
    return bool(model) and "/" in model and not model.startswith(_OPENROUTER_VENDOR)


def _longest_prefix_key(model: str, table: dict) -> str | None:
    canon = model if _is_open_model(model) else canonical_model(model)
    return max((k for k in table if canon.startswith(k)), key=len, default=None)


def cache_read_multiplier(model: str | None) -> float:
    """A cached input token's price as a fraction of the model's input rate."""
    key = _longest_prefix_key(model, CACHE_READ_MULTIPLIER_BY_MODEL) if model else None
    return CACHE_READ_MULTIPLIER_BY_MODEL[key] if key else CACHE_READ_MULTIPLIER


def pricing_for(model: str | None) -> tuple[float, float]:
    """(input, output) USD per million tokens for a model id (longest-prefix match)."""
    if model:
        key = _longest_prefix_key(model, MODEL_PRICING_PER_MTOK)
        if key:
            return MODEL_PRICING_PER_MTOK[key]
        if model not in _warned_unknown_pricing:
            _warned_unknown_pricing.add(model)
            logger.warning(f"No pricing entry for model {model!r}; estimating at Sonnet 4.6 rates")
    return DEFAULT_PRICING_PER_MTOK


def accepts_sampling_params(model: str | None) -> bool:
    """False for models that 400 on a non-default temperature/top_p/top_k."""
    return not _has_prefix(model, _NO_SAMPLING_PARAMS_PREFIXES)


def sampling_kwargs(model: str | None, temperature: float | None) -> dict:
    """`{"temperature": t}` where the model accepts it, `{}` otherwise.

    Sonnet 5 / Opus 4.7+ / Opus 5 / Fable reject the parameter outright, so a
    Sonnet-4.6-tuned setting must be dropped, not clamped, when the model id is
    switched by env. Steer those models by prompt instead.
    """
    if temperature is None or not accepts_sampling_params(model):
        return {}
    return {"temperature": temperature}


def thinking_kwargs(model: str | None, mode: str = "", effort: str = "") -> dict:
    """Thinking / effort request kwargs for a model, from two settings strings.

    mode:   ""         → model default (off on 4.x, adaptive on Sonnet 5 / Opus 5 / Fable)
            "adaptive" → `thinking={"type": "adaptive"}` on 4.6+; ignored on older models
                         (they need the retired budget_tokens form)
            "disabled" → `thinking={"type": "disabled"}` on default-on models only; 4.x
                         is already off when the field is omitted, and Fable can't be
                         turned off — both are silently no-ops; models that reject it
                         (Sonnet 5.5, GPT Sol) get adaptive + effort low instead
    effort: "" | low | medium | high | xhigh | max → `output_config={"effort": …}` on 4.6+
    Raises ValueError on an unknown value, or on disabled + xhigh/max (a 400 on Opus 5).
    """
    mode = (mode or "").strip().lower()
    effort = (effort or "").strip().lower()
    if mode not in THINKING_MODES:
        raise ValueError(f"thinking mode must be one of {THINKING_MODES}, got {mode!r}")
    if effort not in EFFORT_LEVELS:
        raise ValueError(f"effort must be one of {EFFORT_LEVELS}, got {effort!r}")
    if mode == "disabled" and effort in ("xhigh", "max"):
        raise ValueError("thinking 'disabled' cannot be combined with effort 'xhigh'/'max'")
    kwargs: dict = {}
    if _is_open_model(model):
        if model.startswith(_NO_REASONING_PARAM_PREFIXES):
            return kwargs
        if mode == "disabled" and model.startswith(_EFFORT_CAPPED_PREFIXES):
            kwargs["thinking"] = {"type": "adaptive"}
            kwargs["output_config"] = {"effort": effort or _EFFORT_CAP}
        elif mode == "disabled" and model.startswith(_REASONING_MANDATORY_PREFIXES):
            # The only cap GLM honours: adaptive + effort=low still spent 16k
            # output tokens on thinking with no text on the real session prompt;
            # a fixed budget returned the answer with ~30 chars of thinking.
            kwargs["thinking"] = {"type": "enabled", "budget_tokens": OPEN_MODEL_THINKING_BUDGET_TOKENS}
        elif mode:
            kwargs["thinking"] = {"type": mode}
        if effort:      # with mode "" too: the model's default thinking at this effort (BUG-37)
            kwargs["output_config"] = {"effort": effort}
        return kwargs
    if not _has_prefix(model, _ADAPTIVE_THINKING_PREFIXES):
        return kwargs
    if mode == "disabled" and _has_prefix(model, _CLAUDE_EFFORT_CAPPED_PREFIXES):
        kwargs["thinking"] = {"type": "adaptive"}
        kwargs["output_config"] = {"effort": effort or _EFFORT_CAP}
        return kwargs
    if mode == "adaptive":
        kwargs["thinking"] = {"type": "adaptive"}
    elif (mode == "disabled" and _has_prefix(model, _THINKING_DEFAULT_ON_PREFIXES)
            and not _has_prefix(model, _THINKING_ALWAYS_ON_PREFIXES)):
        kwargs["thinking"] = {"type": "disabled"}
    if effort:
        kwargs["output_config"] = {"effort": effort}
    return kwargs


def json_schema_kwargs(schema: dict, base: dict | None = None) -> dict:
    """`base` kwargs plus an `output_config.format` constraining the reply to
    `schema` (structured outputs, STRUCT-1).

    `output_config` also carries `effort` (from `thinking_kwargs`), so pass those
    kwargs as `base` and this merges into them — `{**thinking_kwargs(...),
    **json_schema_kwargs(schema)}` would silently drop one of the two.

    The reply is still a text block holding JSON, so `message_text` + the
    existing parsers keep working — the schema just guarantees it parses and
    conforms, which retires the fence/regex salvage paths. Schema rules the API
    enforces (400 otherwise): every object carries `additionalProperties: false`,
    no `minimum`/`maximum`/`minLength`/`pattern`, arrays only `minItems` 0|1,
    enums of scalars only; optional properties are fine (leave them out of
    `required`). Supported on every model in MODEL_PRICING_PER_MTOK. Works with
    thinking (the JSON follows the thinking block), Message Batches and prompt
    caching; changing the schema invalidates the prompt cache for that request
    shape, so keep a schema constant across a program's sessions.
    """
    out = dict(base or {})
    out["output_config"] = {
        **(out.get("output_config") or {}),
        "format": {"type": "json_schema", "schema": schema},
    }
    return out


_SCHEMA_DROP_KEYS = frozenset({"title", "default"})


def schema_from_model(model) -> dict:
    """A pydantic model's JSON schema in the structured-output dialect (EVAL-3).

    `model.model_json_schema()` nests models through `$defs` / `$ref` and adds
    `title` / `default`; this inlines every `$ref`, drops those keys and sets
    `additionalProperties: false` on every object (declare models with
    `extra="forbid"` anyway, so validation matches). Keep constraints the API
    rejects (`ge`, `max_length`, `pattern`) out of the models; use `Literal`
    for bounded scores. Takes the model class, so this module needs no pydantic
    import."""
    raw = model.model_json_schema()
    defs = raw.get("$defs", {})

    def convert(node):
        if isinstance(node, list):
            return [convert(v) for v in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            return convert(defs[node["$ref"].rsplit("/", 1)[-1]])
        out = {k: convert(v) for k, v in node.items() if k not in _SCHEMA_DROP_KEYS and k != "$defs"}
        if out.get("type") == "object" or "properties" in out:
            out["additionalProperties"] = False
        return out

    return convert(raw)


# Keywords whose value maps names to schemas — the names are data, not keywords.
_SCHEMA_MAP_KEYS = frozenset({"properties", "$defs", "definitions"})


def all_required_schema(schema):
    """`schema` in OpenAI's strict dialect: every property listed in `required`,
    the ones that were optional made nullable (`anyOf [..., null]`)."""
    if isinstance(schema, list):
        return [all_required_schema(x) for x in schema]
    if not isinstance(schema, dict):
        return schema
    out = {k: {name: all_required_schema(sub) for name, sub in v.items()}
           if k in _SCHEMA_MAP_KEYS and isinstance(v, dict) else all_required_schema(v)
           for k, v in schema.items()}
    props = out.get("properties")
    if isinstance(props, dict):
        required = set(schema.get("required") or [])
        out["properties"] = {k: v if k in required else {"anyOf": [v, {"type": "null"}]} for k, v in props.items()}
        out["required"] = list(props)
    return out


def strip_optional_nulls(value, schema):
    """Drop the nulls `all_required_schema` forced into a reply: a key that was
    optional in `schema` and came back null is removed, so parsers see the
    shape the Anthropic dialect would have produced."""
    if not isinstance(schema, dict):
        return value
    if isinstance(value, list):
        items = schema.get("items")
        return [strip_optional_nulls(v, items) for v in value] if isinstance(items, dict) else value
    if not isinstance(value, dict):
        return value
    branches = [b for b in schema.get("anyOf") or [] if isinstance(b, dict) and "properties" in b]
    if branches and "properties" not in schema:
        return strip_optional_nulls(value, branches[0])
    props = schema.get("properties")
    if not isinstance(props, dict):
        return value
    required = set(schema.get("required") or [])
    return {k: strip_optional_nulls(v, props.get(k)) for k, v in value.items()
            if not (v is None and k in props and k not in required)}


def _schema_branches(schema: dict) -> list[dict]:
    """`schema` and every schema reachable through its `anyOf`s."""
    out = [schema]
    for branch in schema.get("anyOf") or []:
        if isinstance(branch, dict):
            out.extend(_schema_branches(branch))
    return out


def restore_enum_case(value, schema):
    """`value` with every enum string that matches `schema` only when case is
    ignored replaced by the schema's own spelling (MODEL-17). Structured outputs
    don't guarantee an enum's casing, and the parsers compare exactly."""
    if not isinstance(schema, dict):
        return value
    branches = _schema_branches(schema)
    if isinstance(value, str):
        allowed = [e for b in branches for e in [*(b.get("enum") or []), b.get("const")] if isinstance(e, str)]
        free_text = any(b.get("type") == "string" and "enum" not in b and "const" not in b for b in branches)
        if value in allowed or free_text:
            return value
        return next((e for e in allowed if e.casefold() == value.casefold()), value)
    if isinstance(value, list):
        items = next((b["items"] for b in branches if isinstance(b.get("items"), dict)), None)
        return [restore_enum_case(v, items) for v in value] if items else value
    if isinstance(value, dict):
        # the anyOf branch that declares the most of this object's keys
        props = max((b["properties"] for b in branches if isinstance(b.get("properties"), dict)),
                    key=lambda p: len(p.keys() & value.keys()), default=None)
        return {k: restore_enum_case(v, props.get(k)) for k, v in value.items()} if props else value
    return value


def _request_schema(kwargs: dict) -> dict | None:
    schema = ((kwargs.get("output_config") or {}).get("format") or {}).get("schema")
    return schema if isinstance(schema, dict) else None


def _adapt_schema_request(kwargs: dict) -> dict | None:
    """For an all-required-dialect model, rewrite the request's schema in place
    (on a copy) and return the original schema, else None."""
    model = kwargs.get("model") or ""
    fmt = (kwargs.get("output_config") or {}).get("format") or {}
    if not model.startswith(_ALL_REQUIRED_SCHEMA_PREFIXES) or not isinstance(fmt.get("schema"), dict):
        return None
    original = fmt["schema"]
    kwargs["output_config"] = {**kwargs["output_config"], "format": {**fmt, "schema": all_required_schema(original)}}
    return original


def _normalize_schema_reply(response, schema: dict, *, strip_nulls: bool = False):
    """Rewrite a reply's JSON text to the shape and enum spelling of `schema`;
    text that already conforms is left byte for byte."""
    for block in getattr(response, "content", None) or []:
        text = getattr(block, "text", None)
        if getattr(block, "type", "text") != "text" or not isinstance(text, str):
            continue
        try:
            parsed = json.loads(text)
            fixed = restore_enum_case(strip_optional_nulls(parsed, schema) if strip_nulls else parsed, schema)
            if fixed != parsed:
                block.text = json.dumps(fixed, ensure_ascii=False)
        except (ValueError, TypeError, AttributeError):
            pass      # not JSON (truncated reply) — the caller's parser reports it
    return response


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


def served_tier(usage) -> str | None:
    """The service tier that served a call (`"flex"` / `"standard"` / …) as
    OpenRouter reports it on `usage.service_tier`, else None."""
    tier = getattr(usage, "service_tier", None)
    if tier is None:
        tier = (getattr(usage, "model_extra", None) or {}).get("service_tier")
    return tier if isinstance(tier, str) and tier else None


def usage_tokens(usage) -> dict[str, int]:
    """input / output / cache_read / cache_creation token counts from a usage object.

    Missing or non-int fields (older SDKs, mocks) read as 0. With prompt caching,
    `input_tokens` counts only the *uncached* prefix — the cached part is billed
    separately, which is why cost needs all four numbers.
    """
    out = {}
    for key, attr in (("input", "input_tokens"), ("output", "output_tokens"),
                      ("cache_read", "cache_read_input_tokens"),
                      ("cache_creation", "cache_creation_input_tokens")):
        value = getattr(usage, attr, 0)
        out[key] = value if isinstance(value, int) and not isinstance(value, bool) else 0
    return out

# Message Batches bill half the synchronous rate; applied to the table
# estimate only (a billed figure already reflects it).
BATCH_PRICE_MULTIPLIER = 0.5


def record_spend(role: str | None, model: str | None, response, *, batch: bool = False) -> None:
    """Add one LLM response to the open spend ledgers (COST-2, `shared.spend`):
    tokens, and USD from OpenRouter's bill when present, else `estimate_cost`.
    A no-op when no ledger is open; never raises."""
    from shared import spend

    if not spend.recording():
        return
    try:
        usage = getattr(response, "usage", None)
        if usage is None:
            return
        tokens = usage_tokens(usage)
        billed = billed_cost(usage)
        usd = estimate_cost(tokens["input"], tokens["output"], model,
                            cache_read_tokens=tokens["cache_read"], cache_creation_tokens=tokens["cache_creation"],
                            billed_usd=billed, service_tier=served_tier(usage))
        if billed is None and batch:
            usd *= BATCH_PRICE_MULTIPLIER
        spend.add(kind="llm", role=role, model=model, usd=usd,
                  input_tokens=tokens["input"], output_tokens=tokens["output"],
                  cache_read_tokens=tokens["cache_read"], cache_creation_tokens=tokens["cache_creation"],
                  estimated=billed is None)
    except Exception as e:  # noqa: BLE001 — bookkeeping never fails a billed call
        logger.warning(f"spend ledger: could not record a {role or 'unlabelled'} call: {e}")


# HTTP statuses worth retrying: rate limit, server errors, Anthropic overloaded
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 529})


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

    from shared.constants import (
        FLEX_UNAVAILABLE_RETRIES,
        FLEX_UNAVAILABLE_RETRY_S,
        LLM_REQUEST_TIMEOUT_S,
        RATE_LIMIT_MAX_WAITS,
        RATE_LIMIT_RETRY_S,
    )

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
            request = {**request_extras(client, kwargs.get("model"), flex=flex), **kwargs}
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
            original_schema = _adapt_schema_request(request)
            response = client.messages.create(**request)
            error = _error_body(response)
            if error is not None:
                raise LLMErrorResponse(error)
            record_spend(spend_role, request.get("model"), response)
            schema = original_schema or _request_schema(request)
            return (_normalize_schema_reply(response, schema, strip_nulls=original_schema is not None)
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
                retry_after = None
                try:
                    retry_after = float((e.response.headers or {}).get("retry-after") or 0) or None
                except (TypeError, ValueError, AttributeError):
                    pass
                delay = max(RATE_LIMIT_RETRY_S, retry_after or 0.0)
                logger.warning(f"Rate limited (429); waiting {delay:.0f}s ({rate_limit_waits}/{RATE_LIMIT_MAX_WAITS})")
                _wait(delay)
                continue
        if attempt < max_attempts:
            delay = base_delay * (2 ** (attempt - 1))
            logger.warning(
                f"Anthropic call failed ({type(last_exc).__name__}: {last_exc}); "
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
    from shared.constants import LLM_MAX_TOKENS_CEILING

    ceiling = ceiling or LLM_MAX_TOKENS_CEILING
    budget = max_tokens
    while True:
        response = create_message_with_retries(client, max_tokens=budget, max_attempts=max_attempts, **kwargs)
        if getattr(response, "stop_reason", None) != "max_tokens" or budget >= ceiling:
            return response
        grown = min(budget * 2, ceiling)
        logger.warning(f"{label}: response truncated at max_tokens={budget} — retrying with {grown}")
        budget = grown


# The API's constraint on a batch request's custom_id (a colon in "3:0" 400'd
# the first --batch principle run on 2026-09-20, after the OCR batch had run).
_BATCH_CUSTOM_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


class BatchRequestFailed(RuntimeError):
    """One request in a Message Batch did not succeed (errored / expired / canceled)."""

    def __init__(self, custom_id: str, result_type: str, detail: str = ""):
        self.custom_id = custom_id
        self.result_type = result_type
        super().__init__(f"batch request {custom_id!r} {result_type}{': ' + detail if detail else ''}")


def _batch_error_detail(result) -> str:
    error = getattr(result, "error", None)
    inner = getattr(error, "error", None) or error
    message = getattr(inner, "message", None)
    if message:
        return str(message)
    return str(error) if error else ""


def run_message_batch(client, requests: dict[str, dict], *, label: str = "batch",
                      poll_interval: float | None = None, timeout: float | None = None,
                      grow: bool = True, ceiling: int | None = None,
                      spend_role: str | None = None) -> dict[str, object]:
    """Send `requests` ({custom_id: messages.create kwargs}) through the Message
    Batches API and return {custom_id: Message | BatchRequestFailed}.

    Half the price of synchronous calls (COST-1) for work that can wait — the
    ingestion pipeline's principle extraction, template parsing, OCR and
    relabelling. Submits in slices of BATCH_MAX_REQUESTS, polls each until it
    has ended, then collects results. With `grow`, requests whose reply stopped
    on `max_tokens` are re-sent in a follow-up batch with a doubled budget, up
    to `ceiling` (default LLM_MAX_TOKENS_CEILING) — the batch counterpart of
    `create_message_growing`. Requests that error, expire or are canceled come
    back as BatchRequestFailed so the caller can decide per item; a batch that
    never ends within `timeout` raises TimeoutError. Each succeeded reply is
    filed under `spend_role` in the open spend ledgers (COST-2) at the batch
    price.
    """
    from shared.constants import (
        BATCH_MAX_REQUESTS,
        BATCH_POLL_INTERVAL_S,
        BATCH_TIMEOUT_S,
        LLM_MAX_TOKENS_CEILING,
    )

    poll_interval = BATCH_POLL_INTERVAL_S if poll_interval is None else poll_interval
    timeout = BATCH_TIMEOUT_S if timeout is None else timeout
    ceiling = ceiling or LLM_MAX_TOKENS_CEILING

    bad = [cid for cid in requests if not _BATCH_CUSTOM_ID_RE.fullmatch(cid)]
    if bad:
        raise ValueError(
            f"{label}: custom_id must match {_BATCH_CUSTOM_ID_RE.pattern!r}; got {bad[:3]!r}"
        )

    results: dict[str, object] = {}
    pending = dict(requests)
    round_no = 0
    while pending:
        round_no += 1
        ids = list(pending)
        for start in range(0, len(ids), BATCH_MAX_REQUESTS):
            slice_ids = ids[start:start + BATCH_MAX_REQUESTS]
            batch = client.messages.batches.create(
                requests=[{"custom_id": cid, "params": pending[cid]} for cid in slice_ids]
            )
            logger.info(
                f"{label}: submitted batch {batch.id} ({len(slice_ids)} requests"
                f"{f', round {round_no}' if round_no > 1 else ''})"
            )
            batch = _wait_for_batch(client, batch, label, poll_interval, timeout)
            for item in client.messages.batches.results(batch.id):
                result = item.result
                kind = getattr(result, "type", "errored")
                if kind == "succeeded":
                    schema = _request_schema(pending.get(item.custom_id, {}))
                    results[item.custom_id] = (_normalize_schema_reply(result.message, schema)
                                               if schema else result.message)
                    record_spend(spend_role, pending.get(item.custom_id, {}).get("model"), result.message, batch=True)
                else:
                    results[item.custom_id] = BatchRequestFailed(
                        item.custom_id, kind, _batch_error_detail(result)
                    )
            missing = [cid for cid in slice_ids if cid not in results]
            for cid in missing:  # a result the API never returned — treat as errored
                results[cid] = BatchRequestFailed(cid, "missing")

        if not grow:
            break
        regrow: dict[str, dict] = {}
        for cid in ids:
            message = results.get(cid)
            if getattr(message, "stop_reason", None) != "max_tokens":
                continue
            budget = pending[cid].get("max_tokens", 0)
            if budget >= ceiling:
                continue
            regrow[cid] = {**pending[cid], "max_tokens": min(budget * 2, ceiling)}
        if regrow:
            logger.warning(
                f"{label}: {len(regrow)} response(s) truncated at max_tokens — "
                f"re-sending with a doubled budget"
            )
        pending = regrow
    return results


def _wait_for_batch(client, batch, label: str, poll_interval: float, timeout: float):
    """Poll a Message Batch until `processing_status == 'ended'`."""
    deadline = time.monotonic() + timeout
    while getattr(batch, "processing_status", None) != "ended":
        if time.monotonic() >= deadline:
            raise TimeoutError(f"{label}: batch {batch.id} did not end within {timeout:.0f}s")
        time.sleep(poll_interval)
        batch = client.messages.batches.retrieve(batch.id)
        counts = getattr(batch, "request_counts", None)
        if counts is not None:
            logger.info(
                f"{label}: batch {batch.id} {batch.processing_status} — "
                f"{getattr(counts, 'succeeded', 0)} ok / {getattr(counts, 'errored', 0)} err / "
                f"{getattr(counts, 'processing', 0)} pending"
            )
    return batch


def create_llm_client(settings: "Settings") -> "Anthropic":
    """The one place an Anthropic-SDK client is built (agent, ingestion, eval).

    `settings.llm_provider` picks the endpoint: the first-party API with
    ANTHROPIC_API_KEY, or OpenRouter's Anthropic-compatible endpoint with
    OPENROUTER_API_KEY (Settings has already rewritten the model ids).
    """
    from anthropic import Anthropic

    from shared.constants import LLM_REQUEST_TIMEOUT_S

    provider = settings.llm_provider or "anthropic"
    if provider == "openrouter":
        if not settings.openrouter_api_key:
            raise ValueError("OPENROUTER_API_KEY is required when LLM_PROVIDER=openrouter. Set it in .env.")
        client = Anthropic(
            api_key=settings.openrouter_api_key,
            base_url=settings.llm_base_url or OPENROUTER_BASE_URL,
            timeout=LLM_REQUEST_TIMEOUT_S, max_retries=0,   # our wrapper retries, with logging
        )
        client.openrouter_routing = openrouter_routing(settings.openrouter_provider_sort,
                                                       settings.openrouter_provider_ignore)
        client.flex_fallback = settings.flex_fallback or "ask"
        return client
    if provider != "anthropic":
        raise ValueError(f"LLM_PROVIDER must be one of {PROVIDERS}, got {provider!r}")
    if not settings.anthropic_api_key:
        raise ValueError(
            "ANTHROPIC_API_KEY is required. Set it in .env or as an environment variable."
        )
    return Anthropic(api_key=settings.anthropic_api_key, timeout=LLM_REQUEST_TIMEOUT_S, max_retries=0)


def estimate_cost(
    input_tokens: int,
    output_tokens: int,
    model: str | None = None,
    *,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
    billed_usd: float | None = None,
    service_tier: str | None = None,
) -> float:
    """Estimate USD cost for a single LLM call at the model's list price.

    `model=None` prices at Sonnet 4.6 rates (the pre-2026-09 behaviour, when the
    rate was a module constant). Pass the cache token counts too when the call
    used prompt caching — `input_tokens` alone excludes the cached prefix.
    `billed_usd` (from `billed_cost`, OpenRouter's own figure) wins when given:
    with price routing the serving provider's rate isn't the table's — and it
    already reflects the tier. Without it, `service_tier` (`served_tier(usage)`)
    prices a flex-table model served at standard processing at
    FLEX_STANDARD_MULTIPLIER × the table rate; None assumes flex.
    """
    if billed_usd is not None:
        return billed_usd
    in_rate, out_rate = pricing_for(model)
    if (service_tier and service_tier != "flex" and model
            and model.startswith(_FLEX_TIER_PREFIXES)
            and not model.startswith(_STANDARD_RATE_PRICED)):
        in_rate, out_rate = in_rate * FLEX_STANDARD_MULTIPLIER, out_rate * FLEX_STANDARD_MULTIPLIER
    return (
        input_tokens * in_rate
        + cache_read_tokens * in_rate * cache_read_multiplier(model)
        + cache_creation_tokens * in_rate * CACHE_WRITE_MULTIPLIER
        + output_tokens * out_rate
    ) / 1_000_000


def light_model_for(settings, explicit: str | None = None) -> str:
    """The model for a cheap label/summary task: an explicit CLI/API choice wins,
    then ``settings.light_model``, then ``settings.llm_model`` (for callers built
    with a partial settings object)."""
    if explicit:
        return explicit
    light = getattr(settings, "light_model", None)
    return light if isinstance(light, str) and light else settings.llm_model
