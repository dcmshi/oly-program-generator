# shared/spend.py
"""What a run spent on paid APIs, by role and model (COST-2).

Program generation records its own spend (`generation_log`, the spend guard).
Ingestion and the maintenance scripts recorded none, so the only way to price
an ingest was the OpenRouter credit delta around it. That breaks when two runs
overlap and misses the OpenAI embedding bill.

A run opens a ledger with `track()`. While one is open, every LLM call that
goes through `shared.llm.create_message_with_retries` / `run_message_batch`
(the call site names its `spend_role`) and every embedding call adds a row:
calls, tokens and USD. The USD is OpenRouter's bill when the response carries
one, else `estimate_cost` at the table rate (`estimated_calls` counts those).
An embedding model missing from `EMBEDDING_PRICING_PER_MTOK` is counted in
`unpriced_calls` at $0. With no ledger open, nothing is recorded. The web
worker opens one per paid job and stores its rows in `llm_spend`
(`oly-agent/web/spend_store.py`, FEAT-40). Ledgers nest: a call is added to
every open one.

Recording is thread-safe (OCR and contextualize run calls on worker threads)
and never raises into the call that was billed.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager

from shared.llm_models import billed_cost, response_cost, usage_tokens

logger = logging.getLogger(__name__)

UNLABELLED_ROLE = "unlabelled"

# USD per million input tokens (embeddings bill input only). OpenAI list prices.
EMBEDDING_PRICING_PER_MTOK: dict[str, float] = {
    "text-embedding-3-large": 0.13,
    "text-embedding-3-small": 0.02,
    "text-embedding-ada-002": 0.10,
}

_FIELDS = ("calls", "input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens",
           "estimated_calls", "unpriced_calls")

_lock = threading.Lock()
_active: list[SpendLedger] = []


class SpendLedger:
    """Calls, tokens and USD keyed by (kind, role, model)."""

    def __init__(self) -> None:
        self._rows: dict[tuple[str, str, str], dict] = {}
        self._lock = threading.Lock()

    def add(self, *, kind: str, role: str | None, model: str | None, usd: float, calls: int = 1,
            input_tokens: int = 0, output_tokens: int = 0, cache_read_tokens: int = 0,
            cache_creation_tokens: int = 0, estimated: bool = False, unpriced: bool = False) -> None:
        key = (kind, role or UNLABELLED_ROLE, model or "?")
        with self._lock:
            row = self._rows.setdefault(key, {**dict.fromkeys(_FIELDS, 0), "usd": 0.0})
            row["calls"] += calls
            row["input_tokens"] += input_tokens
            row["output_tokens"] += output_tokens
            row["cache_read_tokens"] += cache_read_tokens
            row["cache_creation_tokens"] += cache_creation_tokens
            row["estimated_calls"] += calls if estimated else 0
            row["unpriced_calls"] += calls if unpriced else 0
            row["usd"] += usd

    def rows(self) -> list[dict]:
        with self._lock:
            return [{"kind": k, "role": r, "model": m, **v}
                    for (k, r, m), v in sorted(self._rows.items())]

    def totals(self) -> dict:
        """The JSON stored in `ingestion_runs.result.spend`: the total, then one
        entry per role and per model (USD rounded to 1/10,000 of a cent)."""
        rows = self.rows()

        def group(key: str) -> dict[str, dict]:
            out: dict[str, dict] = {}
            for row in rows:
                g = out.setdefault(row[key], {**dict.fromkeys(_FIELDS, 0), "usd": 0.0})
                for f in (*_FIELDS, "usd"):
                    g[f] += row[f]
            return {k: {**v, "usd": round(v["usd"], 6)} for k, v in out.items()}

        return {
            "usd": round(sum(r["usd"] for r in rows), 6),
            "calls": sum(r["calls"] for r in rows),
            "estimated_calls": sum(r["estimated_calls"] for r in rows),
            "unpriced_calls": sum(r["unpriced_calls"] for r in rows),
            "by_role": group("role"),
            "by_model": group("model"),
        }

    def summary(self) -> str:
        return summary(self.totals())


def summary(totals: dict) -> str:
    """A few lines for the end of a CLI run, from `SpendLedger.totals()`."""
    t = totals
    if not t.get("calls"):
        return "Spend: no paid calls recorded"
    lines = [f"Spend: ${t['usd']:.4f} over {t['calls']} call(s)"
             + (f" ({t['estimated_calls']} estimated from the rate table)" if t.get("estimated_calls") else "")
             + (f", {t['unpriced_calls']} unpriced" if t.get("unpriced_calls") else "")]
    for role, g in sorted(t.get("by_role", {}).items(), key=lambda kv: -kv[1]["usd"]):
        lines.append(f"  {role:<17} ${g['usd']:.4f}  {g['calls']:>5} call(s)  "
                     f"{g['input_tokens'] + g['cache_read_tokens'] + g['cache_creation_tokens']:,} in / "
                     f"{g['output_tokens']:,} out")
    return "\n".join(lines)


@contextmanager
def track() -> Iterator[SpendLedger]:
    """Open a ledger for the duration of a run."""
    ledger = SpendLedger()
    with _lock:
        _active.append(ledger)
    try:
        yield ledger
    finally:
        with _lock:
            _active.remove(ledger)


def track_cli() -> SpendLedger:
    """Open a ledger for the rest of the process and print its summary at
    exit: the one line a paid maintenance CLI needs in its main()."""
    import atexit

    ledger = SpendLedger()
    with _lock:
        _active.append(ledger)
    atexit.register(lambda: print(ledger.summary()))
    return ledger


def recording() -> bool:
    """True while any ledger is open."""
    return bool(_active)


def add(**entry) -> None:
    """Add one entry (SpendLedger.add's keywords) to every open ledger."""
    with _lock:
        ledgers = list(_active)
    for ledger in ledgers:
        try:
            ledger.add(**entry)
        except Exception as e:  # noqa: BLE001 — bookkeeping never fails a billed call
            logger.warning(f"spend ledger: could not record {entry.get('kind')} / {entry.get('role')}: {e}")


def record_spend(role: str | None, model: str | None, response, *, batch: bool = False) -> None:
    """One LLM response (COST-2): its tokens, and USD from `response_cost`.
    A no-op when no ledger is open; never raises."""
    if not recording() or getattr(response, "usage", None) is None:
        return
    try:
        tokens = usage_tokens(response.usage)
        usd, billed = response_cost(response, model, batch=batch)
        add(kind="llm", role=role, model=model, usd=usd,
            input_tokens=tokens["input"], output_tokens=tokens["output"],
            cache_read_tokens=tokens["cache_read"], cache_creation_tokens=tokens["cache_creation"],
            estimated=not billed)
    except Exception as e:  # noqa: BLE001 — bookkeeping never fails a billed call
        logger.warning(f"spend ledger: could not record a {role or 'unlabelled'} call: {e}")


def record_embedding(model: str | None, usage, *, role: str = "embed") -> None:
    """One embeddings response (`usage.prompt_tokens` / `total_tokens`, and
    `cost` when an OpenRouter-style endpoint bills it)."""
    if not _active:
        return
    tokens = 0
    for attr in ("prompt_tokens", "total_tokens"):
        value = getattr(usage, attr, None)
        if isinstance(value, int) and not isinstance(value, bool):
            tokens = value
            break
    billed = billed_cost(usage)
    if billed is not None:
        add(kind="embedding", role=role, model=model, usd=billed, input_tokens=tokens)
        return
    rate = EMBEDDING_PRICING_PER_MTOK.get(model or "")
    add(kind="embedding", role=role, model=model, usd=tokens * (rate or 0.0) / 1_000_000,
        input_tokens=tokens, estimated=rate is not None, unpriced=rate is None)
