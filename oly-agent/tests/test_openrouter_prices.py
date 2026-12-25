"""eval.openrouter_prices — per-provider price rows and the sort=price pick (no network)."""
import httpx2
from eval.openrouter_prices import (
    PriceCheck,
    check_exit_code,
    check_prices,
    compare_price,
    configured_models,
    ignored_providers,
    parse_endpoints,
    render,
    render_checks,
)

from shared.config import Settings


def _ep(provider, inp, out, cache=None, schema=True, status=0, quant="fp4"):
    params = ["max_tokens"] + (["structured_outputs"] if schema else [])
    pricing = {"prompt": str(inp / 1e6), "completion": str(out / 1e6)}
    if cache is not None:
        pricing["input_cache_read"] = str(cache / 1e6)
    return {"provider_name": provider, "tag": provider.lower(), "quantization": quant, "pricing": pricing,
            "supported_parameters": params, "status": status, "uptime_last_30m": 100}


def test_rows_sorted_by_call_cost_and_pick_skips_unhealthy_and_schemaless():
    payload = {"data": {"endpoints": [
        _ep("Pricey", 3.0, 15.0, 0.3),
        _ep("NoSchema", 0.1, 0.1, schema=False),
        _ep("Down", 0.2, 0.2, status=-5),
        _ep("Cheap", 0.8, 13.5, 0.55),
    ]}}
    rows = parse_endpoints("moonshotai/kimi-k3", payload, mix=(1_000_000, 0, 0))
    assert [r.provider for r in rows] == ["NoSchema", "Down", "Cheap", "Pricey"]
    assert [r.provider for r in rows if r.pick] == ["Cheap"]
    assert rows[2].cost_per_call == 0.8


def test_cache_read_priced_at_input_rate_when_endpoint_has_none():
    payload = {"data": {"endpoints": [_ep("A", 2.0, 10.0), _ep("B", 2.0, 10.0, cache=0.1)]}}
    by = {r.provider: r for r in parse_endpoints("m/x", payload, mix=(0, 1_000_000, 0))}
    assert by["A"].cost_per_call == 2.0 and by["B"].cost_per_call == 0.1
    assert by["A"].cache_read_per_mtok is None
    assert "m/x" in render(list(by.values()), (0, 1_000_000, 0))


def test_configured_models_are_the_openrouter_roles_deduped():
    models = configured_models(Settings(llm_provider="openrouter", openrouter_api_key="k"))
    assert models == ["openai/gpt-6.1-sol", "moonshotai/kimi-k3", "deepseek/deepseek-v4.1-flash", "z-ai/glm-5.3-flash"]


# ── --check (UTIL-17) ────────────────────────────────────────────

def _client(replies):
    def handler(request):
        for slug, reply in replies.items():
            if f"/models/{slug}/endpoints" in str(request.url):
                return reply if isinstance(reply, httpx2.Response) else httpx2.Response(200, json=reply)
        return httpx2.Response(404)
    return httpx2.Client(transport=httpx2.MockTransport(handler))


def test_check_flags_drift_and_retired_models():
    client = _client({
        "a/ok": {"data": {"endpoints": [_ep("P", 1.05, 5.0)]}},
        "a/moved": {"data": {"endpoints": [_ep("P", 1.0, 9.0)]}},
        "anthropic/claude-haiku-4.5": {"data": {"endpoints": [_ep("Anthropic", 1.0, 5.0)]}},
        "a/broken": httpx2.Response(500),
        "a/empty": {"data": {"endpoints": []}},
    })
    table = {m: (1.0, 5.0) for m in ("a/ok", "a/moved", "claude-haiku-4-5", "a/broken", "a/empty", "a/retired")}
    checks = check_prices(client, table, tolerance=0.10)
    assert {c.model: c.status for c in checks} == {
        "a/ok": "ok", "a/moved": "drift", "claude-haiku-4-5": "ok",
        "a/broken": "error", "a/empty": "gone", "a/retired": "gone"}
    assert "1.000/9.000" in render_checks(checks, 0.10)


def test_check_exit_codes():
    row = {s: PriceCheck("m", s, (1.0, 1.0)) for s in ("ok", "drift", "gone", "error")}
    assert check_exit_code([row["ok"]]) == 0
    assert check_exit_code([row["ok"], row["error"]]) == 2
    assert check_exit_code([row["error"], row["drift"]]) == check_exit_code([row["gone"]]) == 1


def test_check_compares_with_the_endpoint_price_sorting_picks():
    rows = parse_endpoints("m/x", {"data": {"endpoints": [
        _ep("NoSchema", 0.1, 0.1, schema=False), _ep("Pick", 2.0, 10.0)]}})
    assert compare_price("m/x", (2.0, 10.0), rows).status == "ok"
    assert compare_price("m/x", (0.0, 10.0), rows).status == "drift"


def test_pick_skips_unrequested_flex_and_ignored_providers():
    """Flex is only asked for on OpenAI models, and OPENROUTER_PROVIDER_IGNORE rides on every request."""
    def ep(tag, inp, out):
        return {**_ep(tag, inp, out), "tag": tag}

    glm = {"data": {"endpoints": [ep("fireworks/spot/flex", 0.0375, 0.125), ep("inference-net/fp4", 0.04, 0.1),
                                  ep("wafer/us", 0.042, 0.184), ep("fireworks", 0.15, 0.5)]}}
    rows = parse_endpoints("z-ai/glm-5.3-flash", glm, ignore=["inference-net"])
    assert [r.tag for r in rows if r.pick] == ["wafer/us"]
    assert {r.tag for r in rows if not r.routable} == {"fireworks/spot/flex", "inference-net/fp4"}
    assert "  - fireworks/spot/f" in render(rows, (1, 1, 1))
    sol = {"data": {"endpoints": [ep("openai", 2.0, 10.0), ep("openai/flex", 1.0, 5.0)]}}
    assert [r.tag for r in parse_endpoints("openai/gpt-6.1-sol", sol) if r.pick] == ["openai/flex"]

    client = _client({"z-ai/glm-5.3-flash": glm, "a/only": {"data": {"endpoints": [ep("inference-net/us", 1.0, 5.0)]}}})
    checks = check_prices(client, {"z-ai/glm-5.3-flash": (0.042, 0.184), "a/only": (1.0, 5.0)}, ignore=["inference-net"])
    assert [(c.status, c.note.split()[0]) for c in checks] == [("ok", "wafer/us"), ("gone", "no")]

    settings = Settings(llm_provider="openrouter", openrouter_provider_ignore="a, b")
    assert ignored_providers(settings) == ["a", "b"]
    assert ignored_providers(Settings(llm_provider="openrouter", openrouter_provider_ignore="none")) == []
