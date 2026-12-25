# tests/test_llm_helpers.py
"""
No-key unit tests for the shared LLM JSON parser (I-L8) and the principle
extractor's windowing (I-M8).

Run: PYTHONUTF8=1 uv run pytest tests/test_llm_helpers.py
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from processors.principle_extractor import _PRINCIPLE_WINDOW, PrincipleExtractor

from shared.llm import parse_llm_json

# ── parse_llm_json (I-L8) ─────────────────────────────────────────────────────

def test_parse_plain_object():
    assert parse_llm_json('{"content_type": "table", "confidence": 0.9}') == {
        "content_type": "table", "confidence": 0.9
    }


def test_parse_json_fence():
    assert parse_llm_json('```json\n{"a": 1}\n```') == {"a": 1}


def test_parse_bare_fence():
    assert parse_llm_json('```\n[1, 2, 3]\n```') == [1, 2, 3]


def test_parse_list():
    assert parse_llm_json('[{"principle_name": "x"}]') == [{"principle_name": "x"}]


def test_parse_garbage_raises():
    try:
        parse_llm_json("not json at all")
        raise AssertionError("expected JSONDecodeError")
    except json.JSONDecodeError:
        pass


# ── PrincipleExtractor._windows (I-M8) ────────────────────────────────────────

def test_windows_short_text_single():
    text = "short section"
    assert PrincipleExtractor._windows(text) == [text]


def test_windows_long_text_covers_everything():
    text = "x" * (_PRINCIPLE_WINDOW * 3)  # 3+ windows
    windows = PrincipleExtractor._windows(text)
    assert len(windows) > 1
    # Every window is within the size cap; first starts at 0, last reaches the end.
    assert all(len(w) <= _PRINCIPLE_WINDOW for w in windows)
    assert windows[0] == text[:_PRINCIPLE_WINDOW]
    assert sum(len(w) for w in windows) >= len(text)  # overlap → total ≥ original

# ── light_model_for (model roles) ─────────────────────────────────────────────

def test_light_model_for_precedence():
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from shared.llm import light_model_for

    full = SimpleNamespace(llm_model="sonnet", light_model="haiku")
    assert light_model_for(full) == "haiku"
    assert light_model_for(full, "explicit") == "explicit"
    assert light_model_for(SimpleNamespace(llm_model="sonnet", light_model="")) == "sonnet"
    assert light_model_for(SimpleNamespace(llm_model="sonnet")) == "sonnet"
    mocked = MagicMock(llm_model="sonnet")           # a partial mock exposes a non-str light_model
    assert light_model_for(mocked) == "sonnet"


# ── Claude 5 request/response safety (shared/llm.py) ─────────────────────────

def test_message_text_skips_thinking_blocks_and_raises_on_refusal():
    from types import SimpleNamespace

    from shared.llm import LLMRefusal, message_text

    thinking = SimpleNamespace(type="thinking", thinking="…")
    text_a = SimpleNamespace(type="text", text='{"a": ')
    text_b = SimpleNamespace(type="text", text="1}")
    assert message_text(SimpleNamespace(content=[thinking, text_a, text_b], stop_reason="end_turn")) == '{"a": 1}'
    # MagicMock-style blocks (type is not a str) still count as text
    from unittest.mock import MagicMock
    assert message_text(MagicMock(content=[MagicMock(text="plain")])) == "plain"
    try:
        message_text(SimpleNamespace(content=[], stop_reason="refusal"))
        raise AssertionError("expected LLMRefusal")
    except LLMRefusal:
        pass
    assert message_text(SimpleNamespace(content=[], stop_reason="end_turn")) == ""


def test_sampling_kwargs_dropped_for_models_that_reject_temperature():
    from shared.llm import accepts_sampling_params, sampling_kwargs

    assert sampling_kwargs("deepseek/deepseek-v4.1-flash", 0.3) == {"temperature": 0.3}
    # API version 2026-10-21 rejects it on every Claude model, the older ones too
    for model in ("claude-sonnet-4-6", "claude-haiku-4-5-20251001", "claude-opus-4-6", "claude-new", "claude-sonnet-5", "claude-opus-5", "claude-opus-4-7", "claude-opus-4-8", "claude-fable-5-1"):
        assert not accepts_sampling_params(model), model
        assert sampling_kwargs(model, 0.3) == {}, model
    assert sampling_kwargs("deepseek/deepseek-v4.1-flash", None) == {}


def test_temperature_travels_in_the_request_body():
    """The SDK's create() has no `temperature` since 1.0; it must join the
    OpenRouter routing in extra_body, not replace it."""
    from unittest.mock import MagicMock

    from shared.llm import create_message_with_retries, openrouter_routing

    client = MagicMock(openrouter_routing=openrouter_routing("price"))
    create_message_with_retries(client, model="moonshotai/kimi-k3", max_tokens=10, messages=[], temperature=0.7)
    sent = client.messages.create.call_args.kwargs
    assert "temperature" not in sent
    assert sent["extra_body"]["temperature"] == 0.7 and sent["extra_body"]["provider"]["sort"] == "price"


def test_openrouter_ids_round_trip_through_the_family_and_pricing_tables():
    """OpenRouter ids ("anthropic/claude-sonnet-5", "anthropic/claude-haiku-4.5")
    must resolve to the same family rules and prices as the Anthropic ids —
    otherwise Sonnet 5 via OpenRouter would silently run adaptive thinking."""
    from shared.llm import canonical_model, openrouter_model_id, pricing_for, sampling_kwargs, thinking_kwargs

    assert openrouter_model_id("claude-sonnet-5") == "anthropic/claude-sonnet-5"
    assert openrouter_model_id("claude-haiku-4-5-20251001") == "anthropic/claude-haiku-4.5"
    assert openrouter_model_id("claude-sonnet-4-6") == "anthropic/claude-sonnet-4.6"
    assert openrouter_model_id("claude-opus-5") == "anthropic/claude-opus-5"
    assert openrouter_model_id("z-ai/glm-5.3-flash") == "z-ai/glm-5.3-flash"      # already vendor-prefixed
    assert canonical_model("anthropic/claude-sonnet-4.6") == "claude-sonnet-4-6"
    assert canonical_model("anthropic/claude-haiku-4.5") == "claude-haiku-4-5"
    assert canonical_model("claude-sonnet-5") == "claude-sonnet-5" and canonical_model(None) == ""
    assert thinking_kwargs("anthropic/claude-sonnet-5", "disabled") == {"thinking": {"type": "disabled"}}
    assert sampling_kwargs("anthropic/claude-sonnet-5", 0.3) == {}
    assert sampling_kwargs("anthropic/claude-sonnet-4.6", 0.3) == {}
    assert pricing_for("anthropic/claude-haiku-4.5") == (1.0, 5.0)
    assert pricing_for("anthropic/claude-sonnet-5") == (2.0, 10.0)


def test_open_models_via_openrouter_get_thinking_and_pricing():
    """Vendor-prefixed non-Claude ids pass `thinking` / effort through (OpenRouter
    translates them); GLM cannot disable reasoning, so "disabled" becomes a
    fixed budget_tokens; prices come from the OpenRouter rows."""
    from shared.llm import pricing_for, sampling_kwargs, thinking_kwargs

    assert thinking_kwargs("deepseek/deepseek-v4.1-flash", "disabled") == {"thinking": {"type": "disabled"}}
    assert thinking_kwargs("qwen/qwen3.8-flash", "adaptive", "low") == {
        "thinking": {"type": "adaptive"}, "output_config": {"effort": "low"}}
    assert thinking_kwargs("z-ai/glm-5.3-flash", "disabled") == {
        "thinking": {"type": "enabled", "budget_tokens": 1024}}
    assert thinking_kwargs("z-ai/glm-5.3-flash", "disabled", "medium") == {
        "thinking": {"type": "enabled", "budget_tokens": 1024}, "output_config": {"effort": "medium"}}
    assert thinking_kwargs("moonshotai/kimi-k3", "disabled") == {"thinking": {"type": "disabled"}}
    assert thinking_kwargs("z-ai/glm-5.3-flash") == {}                  # model default
    assert sampling_kwargs("z-ai/glm-5.3-flash", 0.3) == {"temperature": 0.3}
    assert pricing_for("z-ai/glm-5.3-flash") == (0.042, 0.184)
    assert pricing_for("deepseek/deepseek-v4.1-flash") == (0.03, 0.30)


def test_gpt_sol_caps_reasoning_drops_temperature_and_asks_for_flex():
    """GPT Sol 400s on thinking disabled and has no endpoint that takes
    `temperature` (MODEL-3): "disabled" → adaptive + effort low, temperature is
    dropped, and price routing adds the flex tier for OpenAI models only."""
    from unittest.mock import MagicMock

    from shared.llm import billed_cost, openrouter_routing, request_extras, sampling_kwargs, thinking_kwargs

    sol = "openai/gpt-6.1-sol"
    assert thinking_kwargs(sol, "disabled") == {"thinking": {"type": "adaptive"}, "output_config": {"effort": "low"}}
    assert thinking_kwargs(sol, "disabled", "medium")["output_config"] == {"effort": "medium"}
    assert thinking_kwargs(sol, "adaptive") == {"thinking": {"type": "adaptive"}}
    assert sampling_kwargs(sol, 0.7) == {}
    assert sampling_kwargs("moonshotai/kimi-k3", 0.7) == {"temperature": 0.7}

    client = MagicMock()
    client.openrouter_routing = openrouter_routing("price")
    assert request_extras(client, sol)["extra_body"]["service_tier"] == "flex"
    assert "service_tier" not in request_extras(client, "moonshotai/kimi-k3")["extra_body"]
    assert client.openrouter_routing == openrouter_routing("price")          # not mutated
    client.openrouter_routing = openrouter_routing("throughput")
    assert "service_tier" not in request_extras(client, sol)["extra_body"]  # flex only when price-routed

    usage = MagicMock(model_extra={"cost": 0.000714})
    assert billed_cost(usage) == 0.000714
    assert billed_cost(MagicMock(model_extra={})) is None
    assert billed_cost(None) is None


def test_estimate_prices_a_standard_tier_fallback_at_the_standard_rate():
    """The table holds Sol's flex rate; a call OpenRouter reports as served at
    standard processing (`usage.service_tier`) is estimated at 2x. The billed
    figure, when present, wins and already reflects the tier."""
    from types import SimpleNamespace

    from shared.llm import estimate_cost, served_tier

    sol = "openai/gpt-6.1-sol"
    flex = estimate_cost(1_000, 1_000, sol)
    assert estimate_cost(1_000, 1_000, sol, service_tier="flex") == flex
    assert estimate_cost(1_000, 1_000, sol, service_tier="standard") == 2 * flex
    assert estimate_cost(1_000, 1_000, sol, service_tier="standard", billed_usd=0.07) == 0.07
    kimi = "moonshotai/kimi-k3"
    assert estimate_cost(1_000, 1_000, kimi, service_tier="standard") == estimate_cost(1_000, 1_000, kimi)

    assert served_tier(SimpleNamespace(service_tier="standard")) == "standard"
    assert served_tier(SimpleNamespace(model_extra={"service_tier": "flex"})) == "flex"
    assert served_tier(SimpleNamespace(model_extra={})) is None
    assert served_tier(None) is None

def _flex_down():
    from types import SimpleNamespace
    return SimpleNamespace(type="error", content=None, error={
        "type": "api_error", "error_type": "provider_unavailable",
        "message": "Flex processing is temporarily unavailable. Please try again later or use standard processing."})


_FLEX_DOWN = _flex_down()


def _flex_client(policy):
    from unittest.mock import MagicMock

    from shared.llm import openrouter_routing
    client = MagicMock()
    client.openrouter_routing = openrouter_routing("price")
    client.flex_fallback = policy
    return client


def _reset_flex_decision():
    import shared.llm as llm
    llm._flex_decision.update(choice=None, waited_at=0.0)


def test_flex_outage_aborts_without_approval_and_is_not_swallowed():
    """FLEX_FALLBACK=fail, and "ask" with no terminal (web worker, background
    run): after the free flex retries the call raises FlexUnavailable — never
    a standard-price request. It is a BaseException so per-item
    `except Exception` handlers can't swallow it, and the decision holds for
    the rest of the process."""
    from unittest.mock import patch

    from shared.constants import FLEX_UNAVAILABLE_RETRIES
    from shared.llm import FlexUnavailable, create_message_with_retries

    for policy in ("fail", "ask"):
        _reset_flex_decision()
        client = _flex_client(policy)
        client.messages.create.side_effect = [_FLEX_DOWN] * 10
        with patch("time.sleep"), patch("shared.llm._stdin_is_interactive", return_value=False):
            try:
                try:
                    create_message_with_retries(client, model="openai/gpt-6.1-sol", max_tokens=10, messages=[])
                except Exception:                       # noqa: BLE001 — what a per-section handler does
                    raise AssertionError("FlexUnavailable must not be an Exception") from None
                raise AssertionError("expected FlexUnavailable")
            except FlexUnavailable as e:
                assert "FLEX_FALLBACK=standard" in str(e)
        tiers = [c.kwargs["extra_body"].get("service_tier") for c in client.messages.create.call_args_list]
        assert tiers == ["flex"] * (FLEX_UNAVAILABLE_RETRIES + 1), policy      # no standard request
        client.messages.create.reset_mock()
        client.messages.create.side_effect = [_FLEX_DOWN] * 10
        with patch("time.sleep"), patch("shared.llm._stdin_is_interactive", return_value=False):
            try:
                create_message_with_retries(client, model="openai/gpt-6.1-sol", max_tokens=10, messages=[])
            except FlexUnavailable:
                pass
    _reset_flex_decision()


def _status_error(code: int):
    import anthropic
    import httpx2
    response = httpx2.Response(code, request=httpx2.Request("POST", "https://openrouter.ai/api/v1/messages"))
    cls = {401: anthropic.AuthenticationError, 403: anthropic.PermissionDeniedError}.get(code, anthropic.APIStatusError)
    return cls("API key expired." if code == 401 else "refused", response=response, body=None)


def test_account_refusal_stops_the_run_after_one_call():
    """401 (expired key) and 402 (no credit) refuse the account, not the
    request: one call, then LLMAccountError, which per-attempt `except
    Exception` handlers can't swallow (2026-12-09: an expired OpenRouter key
    was retried four times per session and logged as "parse failure"). The same
    code in a 200 error body is treated alike. 403 is per request (an OpenRouter
    moderation flag) and stays an ordinary API error."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    import anthropic

    from shared.llm import LLMAccountError, LLMRunStop, create_message_with_retries

    assert not issubclass(LLMAccountError, Exception) and issubclass(LLMAccountError, LLMRunStop)
    body_402 = SimpleNamespace(type="error", content=None, error={"code": 402, "message": "Insufficient credits"})
    for failure in (_status_error(401), _status_error(402), body_402):
        client = MagicMock()
        client.messages.create.side_effect = [failure] * 5
        with patch("time.sleep"):
            try:
                try:
                    create_message_with_retries(client, model="moonshotai/kimi-k3", max_tokens=10, messages=[])
                except Exception:                       # noqa: BLE001 — what generate's attempt loop does
                    raise AssertionError("LLMAccountError must not be an Exception") from None
                raise AssertionError("expected LLMAccountError")
            except LLMAccountError as e:
                assert "40" in str(e)
        assert client.messages.create.call_count == 1

    client = MagicMock()
    client.messages.create.side_effect = [_status_error(403)] * 5
    try:
        create_message_with_retries(client, model="moonshotai/kimi-k3", max_tokens=10, messages=[])
        raise AssertionError("expected PermissionDeniedError")
    except anthropic.PermissionDeniedError:
        pass
    assert client.messages.create.call_count == 1


def test_flex_outage_asks_on_a_terminal_and_remembers_the_answer():
    from types import SimpleNamespace
    from unittest.mock import patch

    from shared.constants import FLEX_UNAVAILABLE_RETRIES
    from shared.llm import create_message_with_retries

    _reset_flex_decision()
    ok = SimpleNamespace(type="message", content=[], stop_reason="end_turn")
    client = _flex_client("ask")
    n = FLEX_UNAVAILABLE_RETRIES + 1
    # first call: wait once (flex still down after the pause), then approve standard
    client.messages.create.side_effect = [_FLEX_DOWN] * (2 * n) + [ok, _FLEX_DOWN, ok]
    answers = iter(["x\n", "w\n", "s\n"])                     # an unknown key re-asks
    with patch("time.sleep"), patch("shared.llm._stdin_is_interactive", return_value=True), \
         patch("sys.stdin") as stdin, patch("sys.stderr"):
        stdin.readline.side_effect = lambda: next(answers)
        assert create_message_with_retries(client, model="openai/gpt-6.1-sol", max_tokens=10, messages=[]) is ok
        # second call: the run already approved standard — no retries, no prompt
        assert create_message_with_retries(client, model="openai/gpt-6.1-sol", max_tokens=10, messages=[]) is ok
    tiers = [c.kwargs["extra_body"].get("service_tier") for c in client.messages.create.call_args_list]
    assert tiers == ["flex"] * (2 * n) + [None, "flex", None]
    assert stdin.readline.call_count == 3
    _reset_flex_decision()

def test_error_in_a_200_body_is_retried_and_flex_falls_back_to_standard():
    """OpenRouter delivers a provider failure as a 200 `{"type": "error"}` body,
    which the SDK parses as a Message with content None (read as an empty
    reply: 20 of 30 Kono OCR groups, 2026-10-12). It is retried; "flex
    unavailable" is retried on flex, then (FLEX_FALLBACK=standard) re-sent at
    standard processing — none of it spends an attempt."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from shared.constants import FLEX_UNAVAILABLE_RETRIES
    from shared.llm import LLMErrorResponse, create_message_with_retries, openrouter_routing

    _reset_flex_decision()
    ok = SimpleNamespace(type="message", content=[], stop_reason="end_turn")
    client = _flex_client("standard")
    client.messages.create.side_effect = [_FLEX_DOWN] * (FLEX_UNAVAILABLE_RETRIES + 1) + [ok]
    with patch("time.sleep") as slept:
        assert create_message_with_retries(client, model="openai/gpt-6.1-sol", max_tokens=10, messages=[]) is ok
    tiers = [c.kwargs["extra_body"].get("service_tier") for c in client.messages.create.call_args_list]
    assert tiers == ["flex"] * (FLEX_UNAVAILABLE_RETRIES + 1) + [None]
    assert slept.call_count == FLEX_UNAVAILABLE_RETRIES
    client = MagicMock()
    client.openrouter_routing = openrouter_routing("price")

    other = SimpleNamespace(type="error", content=None, model_extra={"error": {"message": "upstream exploded"}})
    client.messages.create.side_effect = [other, other, ok]
    with patch("time.sleep"):
        assert create_message_with_retries(client, model="moonshotai/kimi-k3", max_tokens=10, messages=[]) is ok
    client.messages.create.side_effect = [other] * 3
    with patch("time.sleep"):
        try:
            create_message_with_retries(client, model="moonshotai/kimi-k3", max_tokens=10, messages=[])
            raise AssertionError("expected LLMErrorResponse")
        except LLMErrorResponse as e:
            assert "upstream exploded" in str(e)


class _FakeClock:
    """time.monotonic / time.sleep for the deadline tests: a sleep moves the
    clock and nothing waits."""

    def __init__(self, start: float = 1000.0):
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _rate_limited(retry_after: str | None = None):
    import anthropic
    import httpx2
    response = httpx2.Response(429, headers={"retry-after": retry_after} if retry_after else None,
                              request=httpx2.Request("POST", "https://openrouter.ai/api/v1/messages"))
    return anthropic.RateLimitError("rate limited", response=response, body=None)


def test_a_429_storm_stops_at_the_deadline_and_each_resend_gets_the_time_left():
    """BUG-29: the 429 path spends no attempt, so `max_attempts=1` did not bound
    it (20 waits of >= 15 s), and every re-send reused the first timeout. Under
    a deadline each send is timed to what is left and the wait that would reach
    the deadline raises instead of sleeping."""
    from unittest.mock import MagicMock, patch

    from shared.constants import RATE_LIMIT_RETRY_S
    from shared.llm import LLMDeadlineExceeded, LLMRunStop, create_message_with_retries

    assert issubclass(LLMDeadlineExceeded, Exception) and not issubclass(LLMDeadlineExceeded, LLMRunStop)
    clock = _FakeClock()
    deadline = clock.now + 40
    client = MagicMock()
    client.messages.create.side_effect = lambda **_: (_ for _ in ()).throw(_rate_limited())
    with patch("time.sleep", clock.sleep), patch("time.monotonic", clock.monotonic):
        try:
            create_message_with_retries(client, model="moonshotai/kimi-k3", max_tokens=10, messages=[],
                                        max_attempts=1, timeout=40.0, deadline=deadline)
            raise AssertionError("expected LLMDeadlineExceeded")
        except LLMDeadlineExceeded as e:
            assert isinstance(e.__cause__, type(_rate_limited()))
    assert clock.now <= deadline and clock.sleeps == [RATE_LIMIT_RETRY_S] * 2
    assert [c.kwargs["timeout"] for c in client.messages.create.call_args_list] == [40.0, 25.0, 10.0]
    assert all("deadline" not in c.kwargs for c in client.messages.create.call_args_list)

    # a Retry-After longer than the time left: no sleep at all, one request
    clock = _FakeClock()
    client = MagicMock()
    client.messages.create.side_effect = lambda **_: (_ for _ in ()).throw(_rate_limited("120"))
    with patch("time.sleep", clock.sleep), patch("time.monotonic", clock.monotonic):
        try:
            create_message_with_retries(client, model="moonshotai/kimi-k3", max_tokens=10, messages=[],
                                        deadline=clock.now + 40)
            raise AssertionError("expected LLMDeadlineExceeded")
        except LLMDeadlineExceeded:
            pass
    assert clock.sleeps == [] and client.messages.create.call_count == 1
    assert client.messages.create.call_args.kwargs["timeout"] == 40.0   # no timeout given: the client's 300 s, cut

    # past the deadline nothing is sent
    client = MagicMock()
    with patch("time.sleep", clock.sleep), patch("time.monotonic", clock.monotonic):
        try:
            create_message_with_retries(client, model="moonshotai/kimi-k3", max_tokens=10, messages=[],
                                        deadline=clock.now - 1)
            raise AssertionError("expected LLMDeadlineExceeded")
        except LLMDeadlineExceeded:
            pass
    client.messages.create.assert_not_called()


def test_a_flex_outage_stops_at_the_deadline_without_deciding_the_fallback():
    """BUG-29: the free flex retries (2 x 30 s) ignored the deadline. Near it
    the call raises LLMDeadlineExceeded — not FlexUnavailable: the run's flex
    decision is left alone and nothing goes out at standard processing."""
    from unittest.mock import patch

    import shared.llm as llm
    from shared.constants import FLEX_UNAVAILABLE_RETRY_S
    from shared.llm import LLMDeadlineExceeded, create_message_with_retries

    _reset_flex_decision()
    clock = _FakeClock()
    deadline = clock.now + FLEX_UNAVAILABLE_RETRY_S + 15
    client = _flex_client("fail")
    client.messages.create.side_effect = [_FLEX_DOWN] * 10
    with patch("time.sleep", clock.sleep), patch("time.monotonic", clock.monotonic), \
         patch("shared.llm._stdin_is_interactive", return_value=False):
        try:
            create_message_with_retries(client, model="openai/gpt-6.1-sol", max_tokens=10, messages=[],
                                        max_attempts=1, deadline=deadline)
            raise AssertionError("expected LLMDeadlineExceeded")
        except LLMDeadlineExceeded:
            pass
    assert clock.now <= deadline and clock.sleeps == [FLEX_UNAVAILABLE_RETRY_S]
    calls = client.messages.create.call_args_list
    assert [c.kwargs["extra_body"].get("service_tier") for c in calls] == ["flex", "flex"]
    assert [c.kwargs["timeout"] for c in calls] == [FLEX_UNAVAILABLE_RETRY_S + 15, 15.0]
    assert llm._flex_decision["choice"] is None
    _reset_flex_decision()


def test_a_far_deadline_leaves_the_request_alone_and_a_shorter_own_timeout_wins():
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from shared.constants import LLM_REQUEST_TIMEOUT_S
    from shared.llm import create_message_with_retries

    ok = SimpleNamespace(type="message", content=[], stop_reason="end_turn")
    clock = _FakeClock()
    client = MagicMock()
    client.messages.create.return_value = ok
    with patch("time.sleep", clock.sleep), patch("time.monotonic", clock.monotonic):
        far = clock.now + LLM_REQUEST_TIMEOUT_S + 60
        assert create_message_with_retries(client, model="moonshotai/kimi-k3", max_tokens=10, messages=[],
                                           deadline=far) is ok
        assert "timeout" not in client.messages.create.call_args.kwargs
        assert create_message_with_retries(client, model="moonshotai/kimi-k3", max_tokens=10, messages=[],
                                           timeout=20.0, deadline=clock.now + 40) is ok
        assert client.messages.create.call_args.kwargs["timeout"] == 20.0
    assert clock.sleeps == []


def test_without_a_deadline_the_retry_waits_are_what_they_were():
    """No deadline (ingestion, evals): the full 429 budget and then the
    attempt backoff, uncapped, no timeout added, the clock never read."""
    from unittest.mock import MagicMock, patch

    import anthropic

    from shared.constants import RATE_LIMIT_MAX_WAITS, RATE_LIMIT_RETRY_S
    from shared.llm import create_message_with_retries

    client = MagicMock()
    client.messages.create.side_effect = lambda **_: (_ for _ in ()).throw(_rate_limited())
    with patch("time.sleep") as slept, patch("time.monotonic", side_effect=AssertionError("clock read")):
        try:
            create_message_with_retries(client, model="moonshotai/kimi-k3", max_tokens=10, messages=[])
            raise AssertionError("expected RateLimitError")
        except anthropic.RateLimitError:
            pass
    assert [c.args[0] for c in slept.call_args_list] == [RATE_LIMIT_RETRY_S] * RATE_LIMIT_MAX_WAITS + [2.0, 4.0]
    assert client.messages.create.call_count == RATE_LIMIT_MAX_WAITS + 3
    assert all("timeout" not in c.kwargs for c in client.messages.create.call_args_list)


def test_openai_models_get_the_all_required_schema_dialect_and_nulls_stripped():
    """OpenAI's strict structured outputs 400 on an optional property; the retry
    wrapper sends every key required (optional ones nullable) and strips the
    forced nulls from the reply, so parsers see the Anthropic-dialect shape."""
    import json
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from processors.principle_extractor import PRINCIPLE_SCHEMA

    from shared.llm import all_required_schema, create_message_with_retries, json_schema_kwargs

    def walk(s):
        if isinstance(s, dict):
            if isinstance(s.get("properties"), dict):
                assert set(s["required"]) == set(s["properties"])
            for v in s.values():
                walk(v)
        elif isinstance(s, list):
            for v in s:
                walk(v)
    walk(all_required_schema(PRINCIPLE_SCHEMA))

    schema = {"type": "object", "additionalProperties": False, "required": ["items"],
              "properties": {"note": {"type": "string"}, "items": {"type": "array", "items": {
                  "type": "object", "additionalProperties": False, "required": ["name"],
                  "properties": {"name": {"type": "string"}, "reps": {"type": "integer"}}}}}}
    reply = {"note": None, "items": [{"name": "Snatch", "reps": None}, {"name": "Clean", "reps": 3}]}
    client = MagicMock(spec=["messages"])
    client.messages.create.return_value = SimpleNamespace(
        content=[SimpleNamespace(type="text", text=json.dumps(reply))], stop_reason="end_turn")

    r = create_message_with_retries(client, model="openai/gpt-6.1-sol", max_tokens=10, messages=[],
                                    **json_schema_kwargs(schema))
    sent = client.messages.create.call_args.kwargs["output_config"]["format"]["schema"]
    assert sent["required"] == ["note", "items"] and sent["properties"]["note"]["anyOf"][1] == {"type": "null"}
    assert json.loads(r.content[0].text) == {"items": [{"name": "Snatch"}, {"name": "Clean", "reps": 3}]}

    create_message_with_retries(client, model="moonshotai/kimi-k3", max_tokens=10, messages=[],
                                **json_schema_kwargs(schema))
    assert client.messages.create.call_args.kwargs["output_config"]["format"]["schema"] is schema   # untouched


def test_thinking_kwargs_per_model_family():
    from shared.llm import thinking_kwargs

    assert thinking_kwargs("claude-sonnet-4-6") == {}
    assert thinking_kwargs("claude-sonnet-5") == {}                       # model default (adaptive)
    assert thinking_kwargs("claude-haiku-4-5-20251001", "adaptive", "low") == {}   # no adaptive/effort on 4.5
    assert thinking_kwargs("claude-sonnet-4-6", "adaptive", "medium") == {
        "thinking": {"type": "adaptive"}, "output_config": {"effort": "medium"}}
    assert thinking_kwargs("claude-sonnet-4-6", "disabled") == {}         # already off when omitted
    assert thinking_kwargs("claude-sonnet-5", "disabled", "low") == {
        "thinking": {"type": "disabled"}, "output_config": {"effort": "low"}}
    assert thinking_kwargs("claude-opus-5", "DISABLED") == {"thinking": {"type": "disabled"}}
    assert thinking_kwargs("claude-fable-5-1", "disabled") == {}          # cannot be turned off
    # Sonnet 5.5 400s on disabled → adaptive + effort low, under either provider's id
    for sonnet55 in ("claude-sonnet-5-5", "anthropic/claude-sonnet-5.5"):
        assert thinking_kwargs(sonnet55, "disabled") == {
            "thinking": {"type": "adaptive"}, "output_config": {"effort": "low"}}
    assert thinking_kwargs("google/gemini-3.8-flash", "disabled") == {
        "thinking": {"type": "adaptive"}, "output_config": {"effort": "low"}}          # reasoning mandatory
    assert thinking_kwargs("mistralai/mistral-medium-3.1", "disabled") == {}           # no reasoning param
    assert thinking_kwargs("mistralai/ministral-8b-2512", "adaptive", "high") == {}
    for mistral in ("mistralai/mistral-5-flash", "mistralai/mistral-large-4-0"):       # these list `reasoning` (MODEL-12)
        assert thinking_kwargs(mistral, "adaptive", "low") == {
            "thinking": {"type": "adaptive"}, "output_config": {"effort": "low"}}
    assert thinking_kwargs("mistralai/mistral-large-2512", "adaptive", "low") == {}
    assert thinking_kwargs("claude-sonnet-5-5", "adaptive", "medium") == {
        "thinking": {"type": "adaptive"}, "output_config": {"effort": "medium"}}
    for bad in (("claude-sonnet-5", "budget", ""), ("claude-sonnet-5", "", "ultra"),
                ("claude-opus-5", "disabled", "max")):
        try:
            thinking_kwargs(*bad)
            raise AssertionError(f"expected ValueError for {bad}")
        except ValueError:
            pass


def test_estimate_cost_is_per_model_and_counts_cache_tokens():
    from shared.llm import DEFAULT_PRICING_PER_MTOK, estimate_cost, pricing_for

    assert pricing_for("claude-haiku-4-5-20251001") == (1.0, 5.0)     # dated snapshot → prefix
    assert pricing_for("claude-fable-5-1") == (10.0, 50.0)             # longest prefix wins over claude-fable-5
    assert pricing_for("claude-sonnet-5") == (2.0, 10.0)
    assert pricing_for("some-unknown-model") == DEFAULT_PRICING_PER_MTOK
    assert pricing_for(None) == DEFAULT_PRICING_PER_MTOK
    # 1M in / 1M out at Sonnet 4.6 = $18 (the old constant behaviour)
    assert abs(estimate_cost(1_000_000, 1_000_000) - 18.0) < 1e-9
    assert abs(estimate_cost(1_000_000, 1_000_000, "claude-sonnet-5") - 12.0) < 1e-9
    # cache read 0.1x, cache write 1.25x of the input rate
    assert abs(estimate_cost(0, 0, "claude-sonnet-4-6", cache_read_tokens=1_000_000) - 0.3) < 1e-9
    assert abs(estimate_cost(0, 0, "claude-sonnet-4-6", cache_creation_tokens=1_000_000) - 3.75) < 1e-9


def test_current_claude_and_openrouter_ids_have_prices_and_family_rules():
    """BUG-5: the 2026-12 ids were priced by the wrong prefix (Opus 5.5 at Opus 5's
    rate, Fable 5.2 at Fable 5's) or by the Sonnet 4.6 fallback, Opus 5.5 was sent
    `thinking: disabled` (a 400 at every effort) and Haiku 5.5 kept `temperature`
    (a 400) and its default thinking (which eats a small label budget)."""
    from shared.llm import estimate_cost, pricing_for, sampling_kwargs, thinking_kwargs

    for model, price in (
        ("claude-haiku-5-5", (0.10, 0.50)), ("anthropic/claude-haiku-5.5", (0.10, 0.50)),
        ("claude-opus-5-5", (4.0, 20.0)), ("anthropic/claude-opus-5.5", (4.0, 20.0)),
        ("claude-opus-5", (5.0, 25.0)),
        ("claude-fable-5-2", (8.0, 40.0)), ("claude-fable-5-1", (10.0, 50.0)),
        ("openai/gpt-6.2-sol", (2.00, 10.00)), ("openai/gpt-6.1-terra", (0.50, 2.50)),
        ("moonshotai/kimi-k3", (0.3064, 10.656)), ("moonshotai/kimi-k3.1-pro", (0.30, 8.00)),
    ):
        assert pricing_for(model) == price, model
    # Sol 6.2's entry is its standard rate (no flex endpoint): a standard-tier call
    # is not doubled; Terra's and Sol 6.1's flex entries are.
    assert abs(estimate_cost(1_000_000, 0, "openai/gpt-6.2-sol", service_tier="standard") - 2.0) < 1e-9
    assert abs(estimate_cost(1_000_000, 0, "openai/gpt-6.1-terra", service_tier="standard") - 1.0) < 1e-9
    assert abs(estimate_cost(1_000_000, 0, "openai/gpt-6.1-sol", service_tier="standard") - 2.0) < 1e-9

    for haiku in ("claude-haiku-5-5", "anthropic/claude-haiku-5.5"):
        assert sampling_kwargs(haiku, 0.2) == {}
        assert thinking_kwargs(haiku, "disabled") == {"thinking": {"type": "disabled"}}
        assert thinking_kwargs(haiku, "adaptive", "low") == {
            "thinking": {"type": "adaptive"}, "output_config": {"effort": "low"}}
    assert thinking_kwargs("claude-haiku-4-5-20251001", "disabled") == {}      # 4.5 unchanged
    assert sampling_kwargs("claude-haiku-4-5", 0.2) == {}
    for opus55 in ("claude-opus-5-5", "anthropic/claude-opus-5.5"):
        assert thinking_kwargs(opus55, "disabled") == {
            "thinking": {"type": "adaptive"}, "output_config": {"effort": "low"}}
        assert sampling_kwargs(opus55, 0.2) == {}
    assert thinking_kwargs("claude-opus-5", "disabled") == {"thinking": {"type": "disabled"}}   # Opus 5 unchanged
    assert thinking_kwargs("claude-fable-5-2", "disabled") == {}                 # always on
    assert sampling_kwargs("claude-fable-5-2", 0.2) == {}
    for gpt in ("openai/gpt-6.2-sol", "openai/gpt-6.1-terra"):
        assert sampling_kwargs(gpt, 0.2) == {}
        assert thinking_kwargs(gpt, "disabled") == {
            "thinking": {"type": "adaptive"}, "output_config": {"effort": "low"}}


def test_usage_tokens_tolerates_missing_and_mocked_fields():
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from shared.llm import usage_tokens

    full = SimpleNamespace(input_tokens=10, output_tokens=5, cache_read_input_tokens=100, cache_creation_input_tokens=7)
    assert usage_tokens(full) == {"input": 10, "output": 5, "cache_read": 100, "cache_creation": 7}
    assert usage_tokens(SimpleNamespace(input_tokens=10, output_tokens=5)) == {
        "input": 10, "output": 5, "cache_read": 0, "cache_creation": 0}
    mocked = MagicMock()   # attributes not set below stay MagicMocks, not ints
    mocked.input_tokens = 3
    mocked.output_tokens = 4
    assert usage_tokens(mocked) == {"input": 3, "output": 4, "cache_read": 0, "cache_creation": 0}


def test_create_message_growing_doubles_the_budget_on_truncation():
    """A response that stops on max_tokens is re-sent with double the budget,
    up to the ceiling; anything else is returned as-is."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from shared.llm import create_message_growing

    truncated = SimpleNamespace(stop_reason="max_tokens", content=[])
    ok = SimpleNamespace(stop_reason="end_turn", content=[])
    client = MagicMock()
    client.messages.create.side_effect = [truncated, truncated, ok]
    out = create_message_growing(client, max_tokens=1000, ceiling=3000, model="m", messages=[])
    assert out is ok
    assert [c.kwargs["max_tokens"] for c in client.messages.create.call_args_list] == [1000, 2000, 3000]

    client = MagicMock()
    client.messages.create.side_effect = [truncated, truncated]
    out = create_message_growing(client, max_tokens=2000, ceiling=4000, model="m", messages=[])
    assert out is truncated and client.messages.create.call_count == 2      # stops at the ceiling

    client = MagicMock()
    client.messages.create.return_value = ok
    create_message_growing(client, max_tokens=50, model="m", messages=[], thinking={"type": "disabled"})
    assert client.messages.create.call_args.kwargs["thinking"] == {"type": "disabled"}
    assert client.messages.create.call_count == 1


def _fake_batch_client(*rounds):
    """A client whose `messages.batches` returns one ended batch per call.

    `rounds` are dicts {custom_id: result}; a result is a message-like object
    (returned as `succeeded`) or a string naming a failure type.
    """
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    client = MagicMock()
    submitted = []

    def _create(requests):
        submitted.append({r["custom_id"]: r["params"] for r in requests})
        n = len(submitted)
        return SimpleNamespace(id=f"batch_{n}", processing_status="ended", request_counts=None)

    def _results(batch_id):
        payload = rounds[int(batch_id.split("_")[1]) - 1]
        for cid, res in payload.items():
            if isinstance(res, str):
                result = SimpleNamespace(type=res, error=SimpleNamespace(error=SimpleNamespace(message="boom")))
            else:
                result = SimpleNamespace(type="succeeded", message=res)
            yield SimpleNamespace(custom_id=cid, result=result)

    client.messages.batches.create.side_effect = _create
    client.messages.batches.results.side_effect = _results
    client.submitted = submitted
    return client


def test_run_message_batch_collects_results_and_regrows_truncated():
    """Succeeded results map back by custom_id; a reply that stopped on
    max_tokens is re-sent alone with a doubled budget, up to the ceiling."""
    from types import SimpleNamespace

    from shared.llm import run_message_batch

    ok_a = SimpleNamespace(stop_reason="end_turn", content=[])
    cut_b = SimpleNamespace(stop_reason="max_tokens", content=[])
    ok_b = SimpleNamespace(stop_reason="end_turn", content=[])
    client = _fake_batch_client({"a": ok_a, "b": cut_b}, {"b": ok_b})
    out = run_message_batch(
        client,
        {"a": {"max_tokens": 100, "model": "m"}, "b": {"max_tokens": 100, "model": "m"}},
        poll_interval=0, ceiling=400,
    )
    assert out == {"a": ok_a, "b": ok_b}
    assert list(client.submitted[0]) == ["a", "b"]
    assert client.submitted[1] == {"b": {"max_tokens": 200, "model": "m"}}

    # at the ceiling the truncated reply is returned as-is
    client = _fake_batch_client({"b": cut_b})
    out = run_message_batch(client, {"b": {"max_tokens": 400}}, poll_interval=0, ceiling=400)
    assert out == {"b": cut_b} and len(client.submitted) == 1

    # grow=False never re-sends
    client = _fake_batch_client({"b": cut_b})
    out = run_message_batch(client, {"b": {"max_tokens": 100}}, poll_interval=0, ceiling=400, grow=False)
    assert out == {"b": cut_b} and len(client.submitted) == 1


def test_run_message_batch_rejects_bad_custom_ids_before_submitting():
    """The API only accepts [A-Za-z0-9_-]{1,64}; a colon in "3:0" 400'd the first
    --batch principle run after the OCR batch had already been paid for."""
    from unittest.mock import MagicMock

    from shared.llm import run_message_batch

    client = MagicMock()
    for bad in ("3:0", "", "x" * 65, "a b"):
        try:
            run_message_batch(client, {bad: {}, "ok-1": {}}, poll_interval=0)
            raise AssertionError(f"expected ValueError for {bad!r}")
        except ValueError as e:
            assert "custom_id" in str(e)
    client.messages.batches.create.assert_not_called()


def test_run_message_batch_reports_failed_and_missing_requests():
    """Errored / expired results and ids the API never returned come back as
    BatchRequestFailed instead of raising, so callers decide per item."""
    from types import SimpleNamespace

    from shared.llm import BatchRequestFailed, run_message_batch

    ok = SimpleNamespace(stop_reason="end_turn", content=[])
    client = _fake_batch_client({"a": ok, "b": "errored"})
    out = run_message_batch(client, {"a": {}, "b": {}, "c": {}}, poll_interval=0)
    assert out["a"] is ok
    assert isinstance(out["b"], BatchRequestFailed) and out["b"].result_type == "errored"
    assert "boom" in str(out["b"])
    assert isinstance(out["c"], BatchRequestFailed) and out["c"].result_type == "missing"


def test_run_message_batch_polls_until_ended_and_times_out():
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from shared.llm import run_message_batch

    client = MagicMock()
    client.messages.batches.create.return_value = SimpleNamespace(id="b1", processing_status="in_progress")
    client.messages.batches.retrieve.side_effect = [
        SimpleNamespace(id="b1", processing_status="in_progress", request_counts=None),
        SimpleNamespace(id="b1", processing_status="ended", request_counts=None),
    ]
    client.messages.batches.results.return_value = iter([])
    with patch("shared.llm.time.sleep") as sleep:
        out = run_message_batch(client, {"x": {}}, poll_interval=7, grow=False)
    assert sleep.call_count == 2 and client.messages.batches.retrieve.call_count == 2
    assert out["x"].result_type == "missing"

    client.messages.batches.retrieve.side_effect = None
    client.messages.batches.retrieve.return_value = SimpleNamespace(
        id="b1", processing_status="in_progress", request_counts=None
    )
    with patch("shared.llm.time.sleep"), patch("shared.llm.time.monotonic", side_effect=[0, 0, 10, 10, 100]):
        try:
            run_message_batch(client, {"x": {}}, poll_interval=1, timeout=50, grow=False)
            raise AssertionError("expected TimeoutError")
        except TimeoutError:
            pass


def test_json_schema_kwargs_merges_with_effort_under_output_config():
    """`output_config` carries both `effort` and `format`; the helper must add
    the format without dropping an effort already present (STRUCT-1)."""
    from shared.llm import json_schema_kwargs, thinking_kwargs

    schema = {"type": "object", "properties": {}, "additionalProperties": False}
    assert json_schema_kwargs(schema) == {
        "output_config": {"format": {"type": "json_schema", "schema": schema}}}
    base = thinking_kwargs("claude-sonnet-5", "adaptive", "low")
    merged = json_schema_kwargs(schema, base)
    assert merged["thinking"] == {"type": "adaptive"}
    assert merged["output_config"] == {"effort": "low", "format": {"type": "json_schema", "schema": schema}}
    assert base["output_config"] == {"effort": "low"}          # base not mutated


def test_extract_window_sends_the_schema_and_accepts_the_wrapper():
    """The request carries `output_config.format` = PRINCIPLE_SCHEMA and the
    parser reads the schema's {"principles": [...]} as well as a bare array."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from processors.principle_extractor import PRINCIPLE_SCHEMA, PrincipleExtractor

    settings = SimpleNamespace(llm_model="claude-sonnet-5", llm_max_tokens=4096, anthropic_api_key="k")
    ex = PrincipleExtractor(settings)
    principle = {"principle_name": "P", "category": "deload", "rule_type": "guideline",
                 "condition": {"phase": "deload"}, "recommendation": {"volume_modifier": 0.6},
                 "rationale": "r", "priority": 5}
    client = MagicMock()
    client.messages.create.return_value = SimpleNamespace(
        stop_reason="end_turn",
        content=[SimpleNamespace(type="text", text=json.dumps({"principles": [principle]}))])
    ex._client = client
    out = ex._extract_window("text", "Book")
    assert [p.principle_name for p in out] == ["P"]
    kwargs = client.messages.create.call_args.kwargs
    assert kwargs["output_config"]["format"] == {"type": "json_schema", "schema": PRINCIPLE_SCHEMA}
    assert kwargs["thinking"] == {"type": "disabled"}
    assert '{"principles": [...]}' in kwargs["messages"][0]["content"]
    bare = SimpleNamespace(content=[SimpleNamespace(type="text", text=json.dumps([principle]))])
    assert len(PrincipleExtractor._parse_response(bare, "Book")) == 1


def test_extract_batch_windows_per_key_and_reports_a_failed_window():
    """One request per window across all sections; results are grouped back by
    key and de-duplicated by principle_name. A failed window makes its text a
    failure the caller can see (BUG-54) — it used to read as "no principles"."""
    from types import SimpleNamespace
    from unittest.mock import patch

    from processors.principle_extractor import PrincipleExtractor

    settings = SimpleNamespace(llm_model="claude-sonnet-5", llm_max_tokens=4096, anthropic_api_key="k")
    ex = PrincipleExtractor(settings)
    ex._client = object()
    long_text = "x" * (_PRINCIPLE_WINDOW + 100)   # two windows

    def _msg(items):
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=json.dumps(items))])

    principle = {"principle_name": "Deload every 4th week", "category": "deload", "rule_type": "guideline",
                 "condition": {"phase": "accumulation"}, "recommendation": {"volume_modifier": 0.6},
                 "rationale": "r", "priority": 5}
    captured = {}

    def fake_batch(client, requests, **kw):
        captured.update(requests)
        from shared.llm import BatchRequestFailed
        return {
            "s1-w0": _msg([principle]),
            "s1-w1": _msg([principle, {**principle, "principle_name": "Other"}]),
            "s2-w0": BatchRequestFailed("s2-w0", "errored"),
            "s3-w0": _msg([principle]),
            # s3-w1 never came back; s4's reply is not JSON
            "s4-w0": SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text="not json")]),
            "s5-w0": _msg([]),
        }

    items = [("s1", long_text, "Book"), ("s2", "short", "Book"), ("s3", long_text, "Book"),
             ("s4", "short", "Book"), ("s5", "short", "Book")]
    failures: dict[str, str] = {}
    with patch("processors.principle_extractor.run_message_batch", side_effect=fake_batch):
        out = ex.extract_batch(items, failures)
        # a caller that passes no failures dict must not read [] as "no rules"
        import pytest
        from processors.principle_extractor import PrincipleExtractionError
        with pytest.raises(PrincipleExtractionError, match="s2-w0"):
            ex.extract_batch(items)

    assert set(failures) == {"s2", "s3", "s4"}
    assert "s2-w0" in failures["s2"] and "no result" in failures["s3"]
    assert out["s3"] == [] and out["s4"] == []
    assert out["s5"] == [] and "s5" not in failures          # an empty reply is a result, not a failure
    captured = {k: v for k, v in captured.items() if k.startswith(("s1", "s2"))}

    assert set(captured) == {"s1-w0", "s1-w1", "s2-w0"}
    assert captured["s1-w0"]["model"] == "claude-sonnet-5"
    assert captured["s1-w0"]["thinking"] == {"type": "disabled"}
    assert [p.principle_name for p in out["s1"]] == ["Deload every 4th week", "Other"]
    assert out["s2"] == []


def test_account_error_in_a_200_body_stops_the_run_whatever_the_code_type():
    """BUG-35: the code can be the string "402"; a non-numeric code is an ordinary retryable error."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import pytest

    from shared.llm import LLMAccountError, LLMErrorResponse, create_message_with_retries

    for code, expected, calls in (("402", LLMAccountError, 1), (401, LLMAccountError, 1),
                                  ("server_error", LLMErrorResponse, 2), (None, LLMErrorResponse, 2)):
        client = MagicMock(spec=["messages"])
        client.messages.create.return_value = SimpleNamespace(type="error", content=None,
                                                              error={"code": code, "message": "no"})
        with pytest.raises(expected):
            create_message_with_retries(client, model="m", max_tokens=1, messages=[], max_attempts=2, base_delay=0)
        assert client.messages.create.call_count == calls, code


def test_effort_is_kept_for_an_open_model_at_its_default_thinking():
    """BUG-37: mode "" dropped a configured effort on every non-Claude model."""
    from shared.llm import thinking_kwargs

    for model in ("moonshotai/kimi-k3", "z-ai/glm-5.3-flash", "openai/gpt-6.1-sol"):
        assert thinking_kwargs(model, "", "high") == {"output_config": {"effort": "high"}}
        assert thinking_kwargs(model) == {}


def test_all_required_schema_handles_properties_named_like_keywords():
    """BUG-67: a property called `properties` / `required` was read as a schema keyword."""
    from shared.llm import all_required_schema

    schema = {"type": "object", "additionalProperties": False, "required": ["required"], "properties": {
        "properties": {"type": "object", "additionalProperties": False, "properties": {"kg": {"type": "number"}}},
        "required": {"type": "boolean"}}}
    out = all_required_schema(schema)
    assert out["required"] == ["properties", "required"]
    assert set(out["properties"]) == {"properties", "required"}
    assert out["properties"]["required"] == {"type": "boolean"}
    nested = out["properties"]["properties"]["anyOf"][0]
    assert nested["required"] == ["kg"] and nested["properties"]["kg"]["anyOf"][0] == {"type": "number"}


def test_enum_casing_in_a_structured_reply_is_restored():
    """MODEL-17: enum casing isn't guaranteed; the parsers compare exactly."""
    import json
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from shared.llm import create_message_with_retries, json_schema_kwargs, restore_enum_case

    phase = {"type": "string", "enum": ["accumulation", "general_prep"]}
    row = {"type": "object", "additionalProperties": False, "required": ["phase"], "properties": {
        "phase": phase, "name": {"type": "string"}, "alt": {"anyOf": [phase, {"type": "null"}]}}}
    schema = {"type": "object", "additionalProperties": False, "required": ["rows"],
              "properties": {"rows": {"type": "array", "items": row}}}

    def send(text, model):
        client = MagicMock(spec=["messages"])
        client.messages.create.return_value = SimpleNamespace(
            content=[SimpleNamespace(type="text", text=text)], stop_reason="end_turn")
        return create_message_with_retries(client, model=model, max_tokens=1, messages=[],
                                           **json_schema_kwargs(schema)).content[0].text

    reply = json.dumps({"rows": [{"phase": "Accumulation", "name": "Accumulation", "alt": "GENERAL_PREP"}]})
    for model in ("claude-sonnet-5", "openai/gpt-6.1-sol"):
        assert json.loads(send(reply, model)) == {
            "rows": [{"phase": "accumulation", "name": "Accumulation", "alt": "general_prep"}]}
    conforming = '{"rows":[{"phase":"accumulation"}]}'
    assert send(conforming, "claude-sonnet-5") == conforming          # untouched, spacing included
    assert send('{"rows": [', "claude-sonnet-5") == '{"rows": ['      # truncated: left for the parser
    assert restore_enum_case("peaking", phase) == "peaking"           # not in the enum: left for the parser


def test_batch_replies_get_the_enum_spelling_too():
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from shared.llm import json_schema_kwargs, run_message_batch

    schema = {"type": "object", "additionalProperties": False, "required": ["t"],
              "properties": {"t": {"type": "string", "enum": ["prose"]}}}
    message = SimpleNamespace(content=[SimpleNamespace(type="text", text='{"t": "Prose"}')], stop_reason="end_turn")
    client = MagicMock()
    client.messages.batches.create.return_value = SimpleNamespace(id="b", processing_status="ended")
    client.messages.batches.results.return_value = [
        SimpleNamespace(custom_id="a", result=SimpleNamespace(type="succeeded", message=message))]
    out = run_message_batch(client, {"a": {"model": "claude-sonnet-5", "max_tokens": 5, **json_schema_kwargs(schema)}})
    assert out["a"].content[0].text == '{"t": "prose"}'


def test_cache_reads_are_priced_per_model():
    """MODEL-7."""
    import pytest

    from shared.llm import estimate_cost

    for model, usd in (("claude-sonnet-5", 0.20), ("claude-sonnet-5-5", 0.10), ("anthropic/claude-opus-5.5", 0.20),
                       ("claude-opus-5", 0.50), ("claude-fable-5", 1.00), ("claude-fable-5-1", 0.25),
                       ("claude-fable-5-2", 0.20), ("openai/gpt-6.1-sol", 0.05), ("openai/gpt-6.2-sol", 0.10),
                       ("deepseek/deepseek-v4.1-flash", 0.0285), (None, 0.30)):
        assert estimate_cost(0, 0, model, cache_read_tokens=1_000_000) == pytest.approx(usd), model


def test_opus_and_sonnet_5_6_follow_the_5_5_rules():
    """Both fell back to the plain 5 row: Opus 5.6 at Opus 5's price, and both
    were sent `thinking: disabled`, which they reject."""
    import pytest

    from shared.llm import estimate_cost, pricing_for, sampling_kwargs, thinking_kwargs

    for model, price in (("claude-opus-5-6", (4.0, 20.0)), ("anthropic/claude-opus-5.6", (4.0, 20.0)),
                         ("claude-sonnet-5-6", (2.0, 10.0)), ("anthropic/claude-sonnet-5.6", (2.0, 10.0))):
        assert pricing_for(model) == price, model
        assert estimate_cost(0, 0, model, cache_read_tokens=1_000_000) == pytest.approx(price[0] * 0.05)
        assert thinking_kwargs(model, "disabled") == {
            "thinking": {"type": "adaptive"}, "output_config": {"effort": "low"}}
        assert sampling_kwargs(model, 0.3) == {}


def test_long_prompt_and_one_hour_cache_rates():
    """MODEL-7: a tier applies to one request's whole prompt, cached part included,
    never to a total over many calls."""
    import pytest

    from shared.llm import estimate_cost, pricing_for

    haiku = "claude-haiku-5-5"
    assert pricing_for(haiku, 99_999) == (0.10, 0.50) and pricing_for(haiku, 100_000) == (0.50, 2.50)
    assert pricing_for("claude-sonnet-5", 900_000) == (2.0, 10.0)
    assert estimate_cost(200_000, 0, haiku) == pytest.approx(0.02)                       # a total
    assert estimate_cost(200_000, 0, haiku, one_call=True) == pytest.approx(0.10)
    assert estimate_cost(10_000, 0, haiku, cache_read_tokens=90_000, one_call=True) == pytest.approx(0.005 + 0.0045)
    assert estimate_cost(0, 0, "claude-sonnet-5", cache_creation_tokens=1_000_000,
                         cache_creation_1h_tokens=400_000) == pytest.approx(0.6 * 2.5 + 0.4 * 4.0)


def test_every_caps_row_is_reached_by_its_own_prefix_and_views_match():
    """REFAC-11: one table; the public price dicts are views of it."""
    from shared.llm import CACHE_READ_MULTIPLIER_BY_MODEL, MODEL_CAPS, MODEL_PRICING_PER_MTOK, caps_for

    for key, caps in MODEL_CAPS.items():
        assert caps_for(key) is caps, key
        assert MODEL_PRICING_PER_MTOK.get(key) == caps.price
    assert set(CACHE_READ_MULTIPLIER_BY_MODEL) <= set(MODEL_PRICING_PER_MTOK)
    assert caps_for("openai/gpt-7-new").flex and not caps_for("openai/gpt-7-new").sampling      # family rows
    assert caps_for("~openai/gpt-sol-latest") == caps_for("openai/gpt-sol-latest")
    assert caps_for("newvendor/model").reasoning == "send" and caps_for("claude-new").reasoning == "unsupported"


def test_schema_from_model_keeps_fields_named_like_dropped_keywords():
    """BUG-78: a property called `title` or `default` was dropped with the keywords."""
    from pydantic import BaseModel, ConfigDict

    from shared.llm import schema_from_model

    class Inner(BaseModel):
        model_config = ConfigDict(extra="forbid")
        default: int

    class Outer(BaseModel):
        model_config = ConfigDict(extra="forbid")
        title: str
        properties: list[Inner]
        note: str = "x"

    assert schema_from_model(Outer) == {
        "type": "object", "additionalProperties": False, "required": ["title", "properties"],
        "properties": {
            "title": {"type": "string"}, "note": {"type": "string"},
            "properties": {"type": "array", "items": {
                "type": "object", "additionalProperties": False, "required": ["default"],
                "properties": {"default": {"type": "integer"}}}}}}


# ── shared/retry.py (UTIL-14) ────────────────────────────────────────────────

def test_parse_retry_after_reads_seconds_and_dates():
    from datetime import UTC, datetime, timedelta
    from email.utils import format_datetime
    from unittest.mock import MagicMock

    import httpx2

    from shared.retry import parse_retry_after

    assert parse_retry_after(httpx2.Headers({"Retry-After": "12"})) == 12.0
    assert parse_retry_after({"Retry-After": "1.5"}) == parse_retry_after({"retry-after": "1.5"}) == 1.5
    later = format_datetime(datetime.now(UTC) + timedelta(seconds=90), usegmt=True)
    assert 80 < parse_retry_after({"Retry-After": later}) <= 90
    past = format_datetime(datetime.now(UTC) - timedelta(hours=1), usegmt=True)
    for headers in (None, {}, MagicMock(), {"Retry-After": "soon"}, {"Retry-After": "0"}, {"Retry-After": "-3"},
                    {"Retry-After": "nan"}, {"Retry-After": "inf"}, {"Retry-After": past}):
        assert parse_retry_after(headers) is None, headers


def test_backoff_delay_doubles_and_never_undercuts_the_server():
    from shared.retry import backoff_delay

    assert [backoff_delay(n) for n in (1, 2, 3)] == [2.0, 4.0, 8.0]
    assert [backoff_delay(n, base=1.0) for n in (1, 2)] == [1.0, 2.0]
    assert backoff_delay(6, cap=30.0) == 30.0
    assert backoff_delay(1, 45.0, cap=30.0) == 45.0 and backoff_delay(3, 1.0) == 8.0


def test_a_rate_limit_waits_for_the_servers_retry_after():
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    import anthropic
    import httpx2

    from shared.llm import create_message_with_retries

    reply = httpx2.Response(429, headers={"Retry-After": "40"}, request=httpx2.Request("POST", "https://x"))
    ok = SimpleNamespace(content=[], stop_reason="end_turn")
    client = MagicMock(spec=["messages"])
    client.messages.create.side_effect = [anthropic.RateLimitError("slow", response=reply, body=None), ok]
    with patch("time.sleep") as sleep:
        assert create_message_with_retries(client, model="m", max_tokens=1, messages=[], max_attempts=1) is ok
    sleep.assert_called_once_with(40.0)


def test_is_refusal_needs_a_decline_about_copying():
    from types import SimpleNamespace

    from shared.llm import is_refusal

    assert is_refusal(SimpleNamespace(stop_reason="refusal"), "")
    assert is_refusal(None, "I can't transcribe all ten pages word for word.")
    assert is_refusal(None, "Sorry — reproducing this text verbatim isn't something I can do.")
    assert not is_refusal(None, "I can't stress enough: squat before you snatch.")          # no copying topic
    assert not is_refusal(None, "Table 4 reproduces the monthly volume by zone.")            # no decline opener
    assert not is_refusal(SimpleNamespace(stop_reason="end_turn"), None)
