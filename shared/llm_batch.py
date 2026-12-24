# shared/llm_batch.py
"""The Message Batches path (COST-1, REFAC-11): half-price calls for work that
can wait. Call sites import these names from `shared.llm`.
"""

import logging
import re
import time
from typing import TYPE_CHECKING

from shared.constants import BATCH_MAX_REQUESTS, BATCH_POLL_INTERVAL_S, BATCH_TIMEOUT_S, LLM_MAX_TOKENS_CEILING
from shared.llm_schema import normalize_schema_reply, request_schema
from shared.spend import record_spend

if TYPE_CHECKING:
    from shared.config import Settings

logger = logging.getLogger(__name__)

# The API's constraint on a batch request's custom_id (a colon in "3:0" 400'd
# the first --batch principle run on 2026-09-20, after the OCR batch had run).
_BATCH_CUSTOM_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


def supports_batches(settings: "Settings") -> bool:
    """Message Batches exist on the first-party API only."""
    return settings.llm_provider in ("", "anthropic")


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
                    schema = request_schema(pending.get(item.custom_id, {}))
                    results[item.custom_id] = (normalize_schema_reply(result.message, schema)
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
