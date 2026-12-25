"""Per-provider OpenRouter prices for the models we route to (MODEL-3).

OpenRouter serves one model id from many providers at very different prices —
Kimi K3 input runs $0.75–4.50 / Mtok across ~25 endpoints — and
`MODEL_PRICING_PER_MTOK` holds one number per model. This prints every
endpoint of each model with its quantization, structured-output support and
health, prices a typical call at a given token mix, and marks the endpoint
`OPENROUTER_PROVIDER_SORT=price` should land on: the cheapest healthy one that
supports structured outputs (`require_parameters` excludes the rest), whose
provider isn't in `OPENROUTER_PROVIDER_IGNORE`, and that isn't a flex endpoint of
a model we don't request flex for — the price sort never picks flex on its own.

    cd oly-agent
    PYTHONUTF8=1 uv run python -m eval.openrouter_prices                 # the configured roles
    PYTHONUTF8=1 uv run python -m eval.openrouter_prices --model openai/gpt-6.1-sol --model moonshotai/kimi-k3
    PYTHONUTF8=1 uv run python -m eval.openrouter_prices --mix 4250,800,750 --json prices.json
    PYTHONUTF8=1 uv run python -m eval.openrouter_prices --check          # is MODEL_PRICING_PER_MTOK still right?

`--check` (UTIL-17) compares every row of `MODEL_PRICING_PER_MTOK` with the
endpoint price sorting should land on and exits 1 when a rate is off by more
than `--tolerance` or OpenRouter no longer serves the model, 2 when a price
couldn't be read. The table holds one estimate per model, so a drifted row is a
prompt to look, not proof of a wrong bill.

Public endpoint, no API key, no cost. The default mix is one session-generation
call from `archive/model_baseline_20260920T190526Z.json` (Kimi K3: 38,245 input + 7,409
cache-read + 6,594 output tokens over 9 calls). List prices are not bills:
`price` sorting weighs OpenRouter's own blend, and a provider's cache discount
only applies when the request lands there again.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

import httpx2

from shared.config import Settings
from shared.llm import MODEL_PRICING_PER_MTOK, caps_for, openrouter_model_id, openrouter_routing

ENDPOINTS_URL = "https://openrouter.ai/api/v1/models/{model}/endpoints"
DEFAULT_MIX = (4250, 800, 750)    # uncached input, cache-read input, output tokens per call
REQUIRED_PARAMETER = "structured_outputs"
DEFAULT_TOLERANCE = 0.10          # relative difference on either rate that counts as drift


@dataclass
class Endpoint:
    model: str
    provider: str
    tag: str
    quantization: str
    input_per_mtok: float
    output_per_mtok: float
    cache_read_per_mtok: float | None
    structured_outputs: bool
    healthy: bool
    uptime_30m: float | None
    cost_per_call: float = 0.0
    routable: bool = True     # our requests can land here (not ignored, not an unrequested flex tier)
    pick: bool = False


def _per_mtok(value) -> float | None:
    try:
        return round(float(value) * 1e6, 4) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def ignored_providers(settings: Settings) -> list[str]:
    """The provider slugs every request excludes (OPENROUTER_PROVIDER_IGNORE)."""
    return openrouter_routing("none", settings.openrouter_provider_ignore).get("provider", {}).get("ignore", [])


def is_routable(model: str, tag: str, ignore: Sequence[str] = ()) -> bool:
    """Whether a request for `model` can be served at the endpoint `tag`
    (`provider[/variant…]`)."""
    provider, *variant = tag.split("/")
    return provider not in ignore and ("flex" not in variant or caps_for(model).flex)


def parse_endpoints(model: str, payload: dict, mix: tuple[int, int, int] = DEFAULT_MIX,
                    ignore: Sequence[str] = ()) -> list[Endpoint]:
    """Endpoint rows for one model's `/endpoints` payload, cheapest call first; the
    first healthy, routable row with structured outputs is marked `pick`."""
    uncached, cached, out = mix
    rows = []
    for e in (payload.get("data") or {}).get("endpoints") or []:
        p = e.get("pricing") or {}
        inp, outp, cache = _per_mtok(p.get("prompt")) or 0.0, _per_mtok(p.get("completion")) or 0.0, _per_mtok(p.get("input_cache_read"))
        cost = (uncached * inp + cached * (cache if cache is not None else inp) + out * outp) / 1e6
        rows.append(Endpoint(
            model=model, provider=e.get("provider_name", "?"), tag=e.get("tag") or "",
            quantization=e.get("quantization") or "unknown",
            input_per_mtok=inp, output_per_mtok=outp, cache_read_per_mtok=cache,
            structured_outputs=REQUIRED_PARAMETER in (e.get("supported_parameters") or []),
            healthy=e.get("status", 0) == 0, uptime_30m=e.get("uptime_last_30m"),
            cost_per_call=round(cost, 6), routable=is_routable(model, e.get("tag") or "", ignore),
        ))
    rows.sort(key=lambda r: (r.cost_per_call, r.provider))
    pick = next((r for r in rows if r.healthy and r.routable and r.structured_outputs), None)
    if pick:
        pick.pick = True
    return rows


def fetch(model: str, client: httpx2.Client) -> dict:
    r = client.get(ENDPOINTS_URL.format(model=model), timeout=30)
    r.raise_for_status()
    return r.json()


def configured_models(settings: Settings) -> list[str]:
    roles = (settings.generation_model, settings.explanation_model, settings.llm_model,
             settings.light_model, settings.judge_model)
    return list(dict.fromkeys(m for m in roles if m))


@dataclass
class PriceCheck:
    model: str                                   # the table's key
    status: str                                  # ok | drift | gone | error
    table: tuple[float, float]                   # input, output $/Mtok
    live: tuple[float, float] | None = None
    note: str = ""


def _off_by(table: float, live: float) -> float:
    if table == live:
        return 0.0
    return abs(live - table) / table if table else float("inf")


def compare_price(model: str, table: tuple[float, float], rows: list[Endpoint],
                  tolerance: float = DEFAULT_TOLERANCE) -> PriceCheck:
    """One table row against its endpoints: the `pick`, else the cheapest healthy routable one."""
    live = next((r for r in rows if r.pick), None) or next((r for r in rows if r.healthy and r.routable), None)
    if live is None:
        return PriceCheck(model, "gone", table, note="no healthy endpoint we would route to on OpenRouter")
    rates = (live.input_per_mtok, live.output_per_mtok)
    worst = max(_off_by(t, r) for t, r in zip(table, rates, strict=True))
    return PriceCheck(model, "drift" if worst > tolerance else "ok", table, rates, live.tag or live.provider)


def check_prices(client: httpx2.Client, table: dict[str, tuple[float, float]],
                 tolerance: float = DEFAULT_TOLERANCE,
                 mix: tuple[int, int, int] = DEFAULT_MIX, ignore: Sequence[str] = ()) -> list[PriceCheck]:
    checks = []
    for model, rates in table.items():
        slug = openrouter_model_id(model)
        try:
            checks.append(compare_price(model, rates, parse_endpoints(slug, fetch(slug, client), mix, ignore), tolerance))
        except httpx2.HTTPStatusError as e:
            gone = e.response.status_code == 404
            checks.append(PriceCheck(model, "gone" if gone else "error", rates,
                                     note=f"HTTP {e.response.status_code} for {slug}"))
        except (httpx2.HTTPError, ValueError) as e:
            checks.append(PriceCheck(model, "error", rates, note=f"{type(e).__name__}: {e}"))
    return checks


def render_checks(checks: list[PriceCheck], tolerance: float) -> str:
    lines = [f"MODEL_PRICING_PER_MTOK vs live, tolerance {tolerance:.0%}", "",
             f"  {'':5} {'model':<32} {'table in/out':>15} {'live in/out':>15}  endpoint"]
    for c in checks:
        live = f"{c.live[0]:.3f}/{c.live[1]:.3f}" if c.live else "-"
        lines.append(f"  {c.status:<5} {c.model:<32} {f'{c.table[0]:.3f}/{c.table[1]:.3f}':>15} {live:>15}  {c.note}")
    return "\n".join(lines)


def check_exit_code(checks: list[PriceCheck]) -> int:
    statuses = {c.status for c in checks}
    return 1 if statuses & {"drift", "gone"} else 2 if "error" in statuses else 0


def render(rows: list[Endpoint], mix: tuple[int, int, int]) -> str:
    lines = [f"Cost per call at {mix[0]:,} input + {mix[1]:,} cache-read + {mix[2]:,} output tokens. "
             "* = where sort=price + require_parameters should route, x = unhealthy, - = never routed to.", ""]
    for model in dict.fromkeys(r.model for r in rows):
        mrows = [r for r in rows if r.model == model]
        lines.append(f"{model}  ({len(mrows)} endpoints)")
        lines.append(f"  {'':1} {'provider':<16} {'tag':<26} {'quant':<8} {'in $/M':>7} {'out $/M':>8} "
                     f"{'cache $/M':>9} {'$/call':>9} {'schema':>6} {'up 30m':>7}")
        for r in mrows:
            cache = f"{r.cache_read_per_mtok:.3f}" if r.cache_read_per_mtok is not None else "-"
            up = f"{r.uptime_30m:.0f}%" if r.uptime_30m is not None else "-"
            flag = "*" if r.pick else "x" if not r.healthy else " " if r.routable else "-"
            lines.append(f"  {flag:1} {r.provider[:16]:<16} {r.tag[:26]:<26} {r.quantization[:8]:<8} "
                         f"{r.input_per_mtok:>7.3f} {r.output_per_mtok:>8.3f} {cache:>9} {r.cost_per_call:>9.5f} "
                         f"{'yes' if r.structured_outputs else 'no':>6} {up:>7}")
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", action="append", help="OpenRouter model id (repeatable; default: the configured roles)")
    ap.add_argument("--mix", default=",".join(map(str, DEFAULT_MIX)),
                    help="uncached,cache_read,output tokens per call (default: one session-generation call)")
    ap.add_argument("--json", type=Path, help="also write the rows as JSON")
    ap.add_argument("--check", action="store_true",
                    help="compare MODEL_PRICING_PER_MTOK with the live prices; exit 1 on drift (--model limits the rows)")
    ap.add_argument("--tolerance", type=float, default=DEFAULT_TOLERANCE,
                    help="with --check: relative difference that counts as drift (default %(default)s)")
    args = ap.parse_args(argv)
    mix = tuple(int(x) for x in args.mix.split(","))
    if len(mix) != 3:
        ap.error("--mix takes three integers: uncached,cache_read,output")
    settings = Settings(llm_provider="openrouter")
    ignore = ignored_providers(settings)
    if args.check:
        unknown = [m for m in args.model or [] if m not in MODEL_PRICING_PER_MTOK]
        if unknown:
            ap.error(f"not in MODEL_PRICING_PER_MTOK: {', '.join(unknown)}")
        table = {m: MODEL_PRICING_PER_MTOK[m] for m in args.model or MODEL_PRICING_PER_MTOK}
        with httpx2.Client() as client:
            checks = check_prices(client, table, args.tolerance, mix, ignore)
        print(render_checks(checks, args.tolerance))
        if args.json:
            args.json.write_text(json.dumps([asdict(c) for c in checks], indent=1), encoding="utf-8")
        return check_exit_code(checks)
    models = args.model or configured_models(settings)
    rows: list[Endpoint] = []
    with httpx2.Client() as client:
        for model in models:
            if not model.count("/"):
                print(f"skipping {model!r}: not an OpenRouter id", file=sys.stderr)
                continue
            try:
                rows += parse_endpoints(model, fetch(model, client), mix, ignore)
            except httpx2.HTTPError as e:
                print(f"{model}: {e}", file=sys.stderr)
    print(render(rows, mix))
    if args.json:
        args.json.write_text(json.dumps([asdict(r) for r in rows], indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
