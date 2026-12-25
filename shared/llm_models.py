# shared/llm_models.py
"""What each model is called, accepts and costs (REFAC-11).

`MODEL_CAPS` is the one table: a row per id prefix with its price and how it
takes `temperature` / `thinking`. Everything else here reads it: the request
kwargs (`sampling_kwargs`, `thinking_kwargs`), the id translation between
providers, and the cost of a call (`response_cost`, `estimate_cost`).

No SDK import and nothing from the rest of `shared/`, so `config.py` and the web
process can use it freely (PERF-23). Call sites import these names from
`shared.llm`, which re-exports them.
"""

import logging
import re
from dataclasses import dataclass, replace
from typing import Literal

logger = logging.getLogger(__name__)

# ── Provider ids ──────────────────────────────────────────────────────────
# "anthropic" talks to api.anthropic.com with ANTHROPIC_API_KEY.
# "openrouter" (the default, config.DEFAULT_LLM_PROVIDER) talks to OpenRouter's Anthropic-Messages-compatible endpoint
# with OPENROUTER_API_KEY and OpenRouter's model ids ("anthropic/claude-sonnet-5",
# "anthropic/claude-haiku-4.5"); same SDK, same request shape. No Message
# Batches there — `supports_batches()` is False and --batch falls back to sync.
PROVIDERS = ("anthropic", "openrouter")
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


# ── Capabilities & pricing ────────────────────────────────────────────────

# Prompt-cache multipliers on the input rate. Writes cost the same multiple on
# every model that bills them (OpenRouter's `input_cache_write` / `…_1h`,
# 2026-12-22); reads vary, see ModelCaps.cache_read.
CACHE_READ_MULTIPLIER = 0.1
CACHE_WRITE_MULTIPLIER = 1.25      # 5-minute ephemeral cache
CACHE_WRITE_1H_MULTIPLIER = 2.0    # `cache_control: {"ttl": "1h"}`
# Message Batches bill half the synchronous rate; applied to the table
# estimate only (a billed figure already reflects it).
BATCH_PRICE_MULTIPLIER = 0.5
# OpenAI's flex tier is half the standard rate for slower, best-effort serving.
# Rows priced at the flex rate cost this much more when a call is served at
# standard processing (flex unavailable → fallback, or no price routing).
# OpenRouter reports the tier as `usage.service_tier`.
FLEX_STANDARD_MULTIPLIER = 2.0

# How a model takes `thinking` / `output_config.effort`, named for what
# mode "disabled" turns into:
#   unsupported  neither field is sent (Haiku 4.5 and older; Mistrals that list no
#                `reasoning`: with `require_parameters` it leaves no endpoint, a 404)
#   send         `{"type": "disabled"}` — thinking is on by default and can be turned off
#   omit         nothing: already off when the field is left out (4.6–4.8), or
#                always on (Fable / Mythos)
#   effort_low   adaptive + effort low: the model 400s on `disabled` ("Reasoning is
#                mandatory"). On GPT Sol low spent 0 reasoning tokens on a schema
#                reply (2026-10-11), the nearest thing to off; a budget still spent 34.
#   budget       a fixed `budget_tokens`, the one cap GLM honours: adaptive + effort
#                low still spent 16k output tokens on thinking with no text on the
#                real session prompt, a budget returned the answer with ~30 chars of it.
Reasoning = Literal["unsupported", "send", "omit", "effort_low", "budget"]


@dataclass(frozen=True)
class ModelCaps:
    # USD per million tokens (input, output); None = no price known, estimate at the default
    price: tuple[float, float] | None = None
    # (minimum prompt tokens, price) of the tier for long prompts, cached tokens included
    long_prompt: tuple[int, tuple[float, float]] | None = None
    cache_read: float = CACHE_READ_MULTIPLIER    # a cached input token, as a fraction of the input rate
    standard_tier: float = 1.0                   # × price when served at standard processing
    sampling: bool = True                        # takes temperature / top_p / top_k (else a 400 / 404)
    reasoning: Reasoning = "unsupported"
    flex: bool = False                           # ask for the flex tier under price routing
    # Strict structured outputs reject an optional property ("'required' ... must
    # include every key in properties"); shared.llm_schema translates.
    strict_schema: bool = False


# The SDK (2.x) sends API version 2026-10-21, on which every Claude model 400s on
# temperature / top_p / top_k; only open models still take them.
_CLAUDE_OLD = ModelCaps(sampling=False)           # 4.5 and older, and ids with no row
_CLAUDE_4_6 = ModelCaps(sampling=False, reasoning="omit")
_CLAUDE_5 = ModelCaps(sampling=False, reasoning="send")
# Sonnet / Opus 5.5 and 5.6 400 on `disabled` at every effort level (BUG-5; the
# 5.6 pair is listed as `reasoning.mandatory`, 2026-12-22).
_CLAUDE_5_5 = replace(_CLAUDE_5, reasoning="effort_low", cache_read=0.05)
_CLAUDE_ALWAYS_ON = ModelCaps(sampling=False, reasoning="omit")
_OPENAI = ModelCaps(reasoning="send", flex=True, strict_schema=True, standard_tier=FLEX_STANDARD_MULTIPLIER)
# OpenAI reasoning models list no `temperature`; with require_parameters
# sending one leaves no endpoint ("No endpoints found", 404).
_GPT = replace(_OPENAI, sampling=False, reasoning="effort_low")
_OPEN = ModelCaps(reasoning="send")              # OpenRouter translates `thinking` / effort for them
_NO_REASONING = ModelCaps()

# Keys are id prefixes, so dated snapshots (claude-haiku-4-5-20251001) resolve by
# longest-prefix match: Claude ids in Anthropic's form, open models with their
# vendor. Prices were checked against OpenRouter on 2026-12-22
# (`python -m eval.openrouter_prices --check`, MODEL-6); rows without one only
# say how a family behaves. A row must state the whole behaviour of its models —
# nothing is inherited from a shorter prefix, so derive it from a family above.
MODEL_CAPS: dict[str, ModelCaps] = {
    "claude-haiku-4-5": replace(_CLAUDE_OLD, price=(1.0, 5.0)),
    "claude-sonnet-4-5": replace(_CLAUDE_OLD, price=(3.0, 15.0)),   # retired 2026-11-30; kept to price old logs
    "claude-sonnet-4-6": replace(_CLAUDE_4_6, price=(3.0, 15.0)),
    "claude-sonnet-5": replace(_CLAUDE_5, price=(2.0, 10.0)),
    "claude-sonnet-5-5": replace(_CLAUDE_5_5, price=(2.0, 10.0)),
    "claude-sonnet-5-6": replace(_CLAUDE_5_5, price=(2.0, 10.0)),
    "claude-opus-4-5": replace(_CLAUDE_OLD, price=(5.0, 25.0)),
    "claude-opus-4-6": replace(_CLAUDE_4_6, price=(5.0, 25.0)),
    "claude-opus-4-7": replace(_CLAUDE_4_6, price=(5.0, 25.0)),
    "claude-opus-4-8": replace(_CLAUDE_4_6, price=(5.0, 25.0)),
    "claude-opus-5": replace(_CLAUDE_5, price=(5.0, 25.0)),
    "claude-opus-5-5": replace(_CLAUDE_5_5, price=(4.0, 20.0)),
    "claude-opus-5-6": replace(_CLAUDE_5_5, price=(4.0, 20.0)),
    "claude-haiku-5-5": replace(_CLAUDE_5, price=(0.10, 0.50), long_prompt=(100_000, (0.50, 2.50))),
    "claude-fable-": _CLAUDE_ALWAYS_ON,
    "claude-mythos-": _CLAUDE_ALWAYS_ON,
    "claude-fable-5": replace(_CLAUDE_ALWAYS_ON, price=(10.0, 50.0)),
    "claude-fable-5-1": replace(_CLAUDE_ALWAYS_ON, price=(10.0, 50.0), cache_read=0.025),
    "claude-fable-5-2": replace(_CLAUDE_ALWAYS_ON, price=(8.0, 40.0), cache_read=0.025),
    # Open models via OpenRouter: the endpoint eval.openrouter_prices picks (the
    # cheapest healthy one with structured outputs that price sorting can land on,
    # at its default call mix), 2026-12-22. These move often; the bill is what
    # counts. `cache_read` is that endpoint's own ratio: change the two together.
    "z-ai/glm-": ModelCaps(reasoning="budget"),
    "z-ai/glm-5.3-flash": ModelCaps(reasoning="budget", price=(0.042, 0.184), cache_read=0.976),    # wafer/us
    "deepseek/deepseek-v4.1-flash": replace(_OPEN, price=(0.03, 0.30), cache_read=0.95),            # relace/prime
    "qwen/qwen3.8-flash": replace(_OPEN, price=(0.15, 0.47)),                                       # alibaba
    "moonshotai/kimi-k3": replace(_OPEN, price=(0.3064, 10.656), cache_read=0.471),                 # wafer/us
    "moonshotai/kimi-k3.1-pro": replace(_OPEN, price=(0.30, 8.00), cache_read=0.5),                 # kt/mxfp4
    # OpenAI via OpenRouter, at the flex rate (MODEL-3; standard is twice that).
    "openai/": _OPENAI,
    "openai/gpt-": _GPT,
    "gpt-": replace(_NO_REASONING, sampling=False),      # a bare id, without the vendor
    "openai/gpt-6.1-sol": replace(_GPT, price=(1.00, 5.00), long_prompt=(272_000, (2.00, 7.50)), cache_read=0.05),
    "openai/gpt-6.1-terra": replace(_GPT, price=(0.50, 2.50), long_prompt=(272_000, (1.00, 3.75)), cache_read=0.05),
    # GPT 6.2 Sol has no flex endpoint on OpenRouter (MODEL-5a, 2026-12-10: a flex
    # request is served at $2 / $10, billed 2.2× 6.1 per session), so its price is
    # the standard rate and a standard-tier call is never doubled.
    "openai/gpt-6.2-sol": replace(_GPT, price=(2.00, 10.00), long_prompt=(272_000, (4.00, 15.00)), cache_read=0.05,
                                  standard_tier=1.0),
    "google/gemini-": replace(_OPEN, reasoning="effort_low"),        # Gemini 3.8 Flash / 3.1 Pro: 400 on disabled
    # The older Mistrals only: mistral-5-*, large-4, medium-3-5 and small-2603 list
    # `reasoning` in OpenRouter's supported_parameters (2026-12-22, MODEL-12).
    "mistralai/ministral-": _NO_REASONING,
    "mistralai/mistral-large-2": _NO_REASONING,
    "mistralai/mistral-medium-3.1": _NO_REASONING,
    "mistralai/mistral-nemo": _NO_REASONING,
    "mistralai/mistral-small-24b": _NO_REASONING,
    "mistralai/mistral-small-3.": _NO_REASONING,
}

# Views of the table under the names the price checker and older callers use.
MODEL_PRICING_PER_MTOK: dict[str, tuple[float, float]] = {k: c.price for k, c in MODEL_CAPS.items() if c.price}
CACHE_READ_MULTIPLIER_BY_MODEL: dict[str, float] = {
    k: c.cache_read for k, c in MODEL_CAPS.items() if c.price and c.cache_read != CACHE_READ_MULTIPLIER}
# Unknown ids are priced here with a single warning — cost tracking must never crash a run.
DEFAULT_PRICING_PER_MTOK = MODEL_PRICING_PER_MTOK["claude-sonnet-4-6"]

OPEN_MODEL_THINKING_BUDGET_TOKENS = 1024
THINKING_MODES = ("", "adaptive", "disabled")
EFFORT_LEVELS = ("", "low", "medium", "high", "xhigh", "max")
_EFFORT_CAP = "low"
_warned_unknown_pricing: set[str] = set()


def caps_for(model: str | None) -> ModelCaps:
    """The MODEL_CAPS row for any provider's id (longest prefix). An id with no row
    gets the plain defaults: an open model has `thinking` passed through, an
    unknown first-party one is sent neither field."""
    if not model:
        return ModelCaps()
    is_open = "/" in model and not model.startswith(_OPENROUTER_VENDOR)     # reached via OpenRouter
    key = model.removeprefix("~")                                          # OpenRouter's `~vendor/…-latest` aliases
    if "/" not in key or key.startswith(_OPENROUTER_VENDOR):
        key = canonical_model(key)
    row = max((k for k in MODEL_CAPS if key.startswith(k)), key=len, default=None)
    if row is not None:
        return MODEL_CAPS[row]
    return _OPEN if is_open else _CLAUDE_OLD


def cache_read_multiplier(model: str | None) -> float:
    """A cached input token's price as a fraction of the model's input rate."""
    return caps_for(model).cache_read


def pricing_for(model: str | None, prompt_tokens: int = 0) -> tuple[float, float]:
    """(input, output) USD per million tokens for a model id. `prompt_tokens` (one
    request's whole prompt, cached part included) selects the long-prompt tier."""
    caps = caps_for(model)
    if caps.price:
        if caps.long_prompt and prompt_tokens >= caps.long_prompt[0]:
            return caps.long_prompt[1]
        return caps.price
    if model and model not in _warned_unknown_pricing:
        _warned_unknown_pricing.add(model)
        logger.warning(f"No pricing entry for model {model!r}; estimating at Sonnet 4.6 rates")
    return DEFAULT_PRICING_PER_MTOK


# ── Request kwargs ────────────────────────────────────────────────────────

def accepts_sampling_params(model: str | None) -> bool:
    """False for models that reject temperature/top_p/top_k: every Claude, and GPT."""
    return caps_for(model).sampling


def sampling_kwargs(model: str | None, temperature: float | None) -> dict:
    """`{"temperature": t}` where the model accepts it, `{}` otherwise.

    Claude models reject the parameter outright (API version 2026-10-21), so the
    setting is dropped, not clamped. Steer those models by prompt instead.
    `create_message_with_retries` sends it in the request body: the SDK's
    `messages.create` has no such argument since 1.0.
    """
    if temperature is None or not accepts_sampling_params(model):
        return {}
    return {"temperature": temperature}


def thinking_kwargs(model: str | None, mode: str = "", effort: str = "") -> dict:
    """Thinking / effort request kwargs for a model, from two settings strings.

    mode:   ""         → model default (off on 4.x, adaptive on Sonnet 5 / Opus 5 / Fable)
            "adaptive" → `thinking={"type": "adaptive"}` on 4.6+; ignored on older models
                         (they need the retired budget_tokens form)
            "disabled" → whatever comes nearest on this model: see `Reasoning`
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
    reasoning = caps_for(model).reasoning
    if reasoning == "unsupported":
        return {}
    kwargs: dict = {}
    if mode == "adaptive":
        kwargs["thinking"] = {"type": "adaptive"}
    elif mode == "disabled":
        if reasoning == "send":
            kwargs["thinking"] = {"type": "disabled"}
        elif reasoning == "budget":
            kwargs["thinking"] = {"type": "enabled", "budget_tokens": OPEN_MODEL_THINKING_BUDGET_TOKENS}
        elif reasoning == "effort_low":
            kwargs["thinking"] = {"type": "adaptive"}
            effort = effort or _EFFORT_CAP
    if effort:      # with mode "" too: the model's default thinking at this effort (BUG-37)
        kwargs["output_config"] = {"effort": effort}
    return kwargs


# ── What a call cost ──────────────────────────────────────────────────────

def billed_cost(usage) -> float | None:
    """The USD cost OpenRouter reports on a response's usage (`usage.cost`) —
    what was actually billed, at whichever provider served it — or None on the
    first-party API, where `estimate_cost` is all there is."""
    extra = getattr(usage, "model_extra", None)
    value = extra.get("cost") if isinstance(extra, dict) else None
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def served_tier(usage) -> str | None:
    """The service tier that served a call (`"flex"` / `"standard"` / …) as
    OpenRouter reports it on `usage.service_tier`, else None."""
    tier = getattr(usage, "service_tier", None)
    if tier is None:
        tier = (getattr(usage, "model_extra", None) or {}).get("service_tier")
    return tier if isinstance(tier, str) and tier else None


def served_provider(response) -> str | None:
    """The provider OpenRouter routed a call to (`"DeepInfra"`, …), or None on
    the first-party API. The cheapest endpoint can be a broken one (MODEL-3)."""
    extra = getattr(response, "model_extra", None)
    value = extra.get("provider") if isinstance(extra, dict) else None
    return value if isinstance(value, str) and value else None


def _count(obj, attr: str) -> int:
    value = getattr(obj, attr, 0)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def usage_tokens(usage) -> dict[str, int]:
    """input / output / cache_read / cache_creation token counts from a usage object.

    Missing or non-int fields (older SDKs, mocks) read as 0. With prompt caching,
    `input_tokens` counts only the *uncached* prefix — the cached part is billed
    separately, which is why cost needs all four numbers.
    """
    return {"input": _count(usage, "input_tokens"), "output": _count(usage, "output_tokens"),
            "cache_read": _count(usage, "cache_read_input_tokens"),
            "cache_creation": _count(usage, "cache_creation_input_tokens")}


def estimate_cost(
    input_tokens: int,
    output_tokens: int,
    model: str | None = None,
    *,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
    cache_creation_1h_tokens: int = 0,
    billed_usd: float | None = None,
    service_tier: str | None = None,
    one_call: bool = False,
) -> float:
    """Estimate USD cost at the model's list price. For a response in hand, use
    `response_cost`, which reads all of this from its usage.

    `model=None` prices at Sonnet 4.6 rates (the pre-2026-09 behaviour, when the
    rate was a module constant). Pass the cache token counts too when the call
    used prompt caching — `input_tokens` alone excludes the cached prefix;
    `cache_creation_1h_tokens` is the part of `cache_creation_tokens` written to
    the 1-hour cache.
    `billed_usd` (from `billed_cost`, OpenRouter's own figure) wins when given:
    with price routing the serving provider's rate isn't the table's — and it
    already reflects the tier. Without it, `service_tier` (`served_tier(usage)`)
    prices a flex-table model served at standard processing at
    FLEX_STANDARD_MULTIPLIER × the table rate; None assumes flex.
    `one_call=True` says the counts are a single request, so the long-prompt tier
    can apply; totals over many calls must leave it off.
    """
    if billed_usd is not None:
        return billed_usd
    prompt_tokens = input_tokens + cache_read_tokens + cache_creation_tokens
    in_rate, out_rate = pricing_for(model, prompt_tokens if one_call else 0)
    caps = caps_for(model)
    if service_tier and service_tier != "flex":
        in_rate, out_rate = in_rate * caps.standard_tier, out_rate * caps.standard_tier
    written_1h = min(cache_creation_1h_tokens, cache_creation_tokens)
    return (
        input_tokens * in_rate
        + cache_read_tokens * in_rate * caps.cache_read
        + (cache_creation_tokens - written_1h) * in_rate * CACHE_WRITE_MULTIPLIER
        + written_1h * in_rate * CACHE_WRITE_1H_MULTIPLIER
        + output_tokens * out_rate
    ) / 1_000_000


def response_cost(response, model: str | None, batch: bool = False) -> tuple[float, bool]:
    """(USD, billed) for one LLM response (UTIL-3): OpenRouter's bill when the
    reply carries one (`billed` True), else the table estimate with its cache
    tokens, service tier and long-prompt tier — halved for a Message Batches
    reply. A response without usage costs (0.0, False)."""
    usage = getattr(response, "usage", None)
    if usage is None:
        return 0.0, False
    billed = billed_cost(usage)
    if billed is not None:
        return billed, True
    tokens = usage_tokens(usage)
    usd = estimate_cost(tokens["input"], tokens["output"], model,
                        cache_read_tokens=tokens["cache_read"], cache_creation_tokens=tokens["cache_creation"],
                        cache_creation_1h_tokens=_count(getattr(usage, "cache_creation", None), "ephemeral_1h_input_tokens"),
                        service_tier=served_tier(usage), one_call=True)
    return usd * (BATCH_PRICE_MULTIPLIER if batch else 1.0), False
