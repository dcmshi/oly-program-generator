# processors/jev_judge.py
"""
Label / score decisions through Jev, TypeSafe AI's System One model.

Jev is not an LLM: it takes *state* (a passage) plus typed questions and returns
calibrated probabilities and a confidence in ~100-500 ms at $0.042 per million
input tokens with free output. That is exactly the shape of the corpus's
judgement calls — pick a chunk_type with a confidence — so those can run on it
instead of a Haiku-class model (~$0.08 for the whole corpus vs ~$3).

Only decisions live here; anything that generates text (principle extraction,
template parsing, OCR, contextualize, the agent) stays on the LLM roles.
Needs TYPESAFE_API_KEY (the SDK reads it from the environment; shared/config.py
loads .env). Import lazily — the SDK is an ingestion dependency only.
"""

import asyncio
import logging
from collections.abc import Callable, Hashable, Mapping
from typing import Any, TypeVar

from shared import spend
from shared.constants import JEV_CONCURRENCY, JEV_INPUT_USD_PER_MTOK
from shared.schema_enums import CHUNK_TYPES

logger = logging.getLogger(__name__)

K = TypeVar("K", bound=Hashable)

# One line per chunk_type, the same wording relabel_chunk_types.RELABEL_PROMPT
# gives the LLM judge, so the two judges answer the same question.
CHUNK_TYPE_CRITERIA: dict[str, str] = {
    "periodization": "how training is organised over time — phases, blocks, cycles, accumulation/intensification/realization, deloads, tapering, peaking, annual plans",
    "programming_rationale": "WHY a prescription is made — exercise selection reasoning, volume/intensity trade-offs, how a coach decides what goes in a session",
    "methodology": "a named training method or system described as a whole (e.g. Bulgarian, Soviet, conjugate) and how it is applied",
    "fault_correction": "diagnosing and fixing technical errors in the lifts — missed positions, bar path faults, drills to correct them",
    "biomechanics": "anatomy, physics and mechanics of the lifts — positions, forces, bar path analysis, muscle involvement",
    "recovery_adaptation": "fatigue, supercompensation, sleep, restoration, overtraining, how the body adapts to load",
    "competition_strategy": "meet day — attempt selection, openers, warm-up room timing, weigh-in tactics",
    "nutrition_bodyweight": "diet, making weight, weight classes, hydration, body composition",
    "case_study": "a specific athlete's or team's training history told as an example",
    "concept": "general explanation or history that fits none of the above",
}
assert set(CHUNK_TYPE_CRITERIA) == set(CHUNK_TYPES)

CHUNK_TYPE_INSTRUCTIONS = (
    "Label this passage from Olympic weightlifting coaching literature with exactly ONE content type."
)


def _record_spend(response, role: str, model: str | None) -> None:
    """File one Jev reply in the open spend ledgers. Jev returns token counts
    but no bill, so the USD is the list price; a reply without a token count is
    counted as unpriced."""
    if not spend.recording():
        return
    usage = getattr(response, "usage", None)
    tokens_in = getattr(usage, "input_tokens", None)
    tokens_out = getattr(usage, "output_tokens", None)
    priced = isinstance(tokens_in, int)
    spend.add(kind="jev", role=role, model=model or "jev",
              usd=tokens_in * JEV_INPUT_USD_PER_MTOK / 1_000_000 if isinstance(tokens_in, int) else 0.0,
              input_tokens=tokens_in if isinstance(tokens_in, int) else 0,
              output_tokens=tokens_out if isinstance(tokens_out, int) else 0,
              estimated=priced, unpriced=not priced)


async def _ask_many(
    states: Mapping[K, Any], questions: Mapping[str, Any], on_result: Callable[[K, Any], None] | None,
    concurrency: int, role: str, model: str | None,
) -> dict[K, Any]:
    from typesafe_sdk import AsyncTypeSafeClient

    out: dict[K, Any] = {}
    sem = asyncio.Semaphore(concurrency)
    async with AsyncTypeSafeClient(model=model) as client:
        async def one(key: K, state: Any) -> None:
            async with sem:
                try:
                    response = await client.system_one(state=state, questions=questions)
                except Exception as e:
                    logger.warning(f"Jev {role} failed for {key}: {type(e).__name__}: {e}")
                    return
            _record_spend(response, role, model)
            out[key] = response
            if on_result is not None:
                on_result(key, response)

        await asyncio.gather(*(one(k, s) for k, s in states.items()))
    return out


def ask_many(
    states: Mapping[K, Any], questions: Mapping[str, Any], on_result: Callable[[K, Any], None] | None = None,
    concurrency: int = JEV_CONCURRENCY, *, role: str = "jev", model: str | None = None,
) -> dict[K, Any]:
    """Ask Jev the same `questions` about every state, `concurrency` calls in
    flight: {key: state} → {key: response} (UTIL-5).

    A call that fails is logged and its key left out, so the caller decides what
    a missing answer means. `on_result(key, response)` runs as each reply lands,
    which is where a caller saves an answer it has paid for. `role` names the
    calls in the log and in the spend ledger."""
    return asyncio.run(_ask_many(states, questions, on_result, concurrency, role, model))


def label_chunk_types(passages: dict[int, str], *, concurrency: int = JEV_CONCURRENCY,
                      model: str | None = None) -> dict[int, tuple[str, float]]:
    """{index: passage} → {index: (chunk_type, confidence)}, one Jev call per
    passage. A passage whose call fails is left out, so the caller keeps its
    current label (as with a skipped LLM batch)."""
    from typesafe_sdk import Choice

    question = Choice(instructions=CHUNK_TYPE_INSTRUCTIONS, criteria=CHUNK_TYPE_CRITERIA)
    replies = ask_many({i: {"passage": text} for i, text in passages.items()}, {"chunk_type": question},
                       concurrency=concurrency, role="jev_chunk_type", model=model)
    answers = {i: r.choices["chunk_type"] for i, r in replies.items()}
    return {i: (str(a.choice), float(a.confidence)) for i, a in answers.items()}
