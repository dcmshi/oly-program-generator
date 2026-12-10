# oly-agent/eval/judge_v2.py
"""
Golden-set judge v2 (EVAL-3): pydantic-typed, rubric-scored relevance grades.

v1 (`build_golden.GRADING_PROMPT`) asks for one 0 / 1 / 2 per passage against a
three-line rubric, from a hand-written schema, with a regex salvage path. v2
asks, per passage, for a one-sentence rationale first and then four criterion
scores and the overall grade:

    topic        2 squarely on the query's subject · 1 related · 0 different subject
    actionable   2 concrete guidance (exercises, sets × reps, %, progressions, drills)
                 · 1 principles / background · 0 nothing to act on
    context_fit  2 fits the query's phase / intensity / level / population / fault
                 · 1 generic · 0 another sport, or contradicts the context
    standalone   1 a readable excerpt · 0 a fragment (bibliography, index, TOC,
                 header-less table cells, captions)
    grade        2 directly useful · 1 partially useful · 0 not useful (v1's scale)

The reply is defined by the pydantic models below; `shared.llm.schema_from_model`
turns them into the structured-output schema and `model_validate_json` parses
the reply, so there is no regex path. Two grades come out of one call: the
model's own `grade`, and `derived_grade`, computed in code from the criteria.
`eval.judge_holdout` scores both against a fresh Opus-graded hold-out (EVAL-6:
the model's grade won, 0.770 exact vs derived 0.755 and v1 0.663), and that is
what `build_golden` stores (JUDGE_V2_GRADE_SOURCE). Passages are the
query-focused excerpt the session prompt shows (`build_golden.passage_excerpt`).
"""

import logging
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from shared.constants import GOLDEN_GRADE_BATCH_V2, JUDGE_V2_MAX_TOKENS
from shared.llm import (
    billed_cost,
    create_message_with_retries,
    estimate_cost,
    json_schema_kwargs,
    message_text,
    schema_from_model,
    thinking_kwargs,
)

logger = logging.getLogger(__name__)

JUDGE_VERSION = "v2"
# Which v2 grade build_golden stores: "model" (the judge's own `grade`) or
# "derived" (derived_grade from the criteria). Set from eval.judge_v2_check.
JUDGE_V2_GRADE_SOURCE: Literal["model", "derived"] = "model"


class PassageJudgment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int = Field(description="the passage id, as given in [id N]")
    rationale: str = Field(description="one sentence: what the passage offers for this query, or why not")
    topic: Literal[0, 1, 2]
    actionable: Literal[0, 1, 2]
    context_fit: Literal[0, 1, 2]
    standalone: Literal[0, 1]
    grade: Literal[0, 1, 2]


class GradingReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    judgments: list[PassageJudgment]


GRADING_SCHEMA_V2: dict = schema_from_model(GradingReply)

JUDGE_V2_PROMPT = """\
You are grading search results for an Olympic weightlifting program generator.

The QUERY is what the generator searched for while building one training session, correcting a
technical fault, or addressing a strength limiter (a few are a coach's free-form question). Each
PASSAGE is the excerpt that would be shown to the model that writes the session, as reference
material; " … " marks where the excerpt skips part of the source passage.

For each passage write a one-sentence rationale, then score it:
- topic: 2 = squarely on the query's subject (its lift and its supporting work, or its fault, limiter
  or question); 1 = the same subject from another angle (e.g. the snatch session's lift discussed
  without programming, or general programming for the query's phase); 0 = a different subject.
  A different lift (clean and jerk work for a snatch session), a fault in another phase of the
  lift (receiving-position faults for a first-pull query) or a different limiter is a different
  subject: topic 0. A neighbouring fault in the same phase of the same lift, whose causes or
  corrections overlap (hips leading the bar for a "not finishing the pull" query), is topic 1.
- actionable: 2 = concrete guidance a coach could apply (exercise choices, sets x reps, % intensity,
  progressions, corrective drills or cues); 1 = principles or background without specifics;
  0 = nothing to act on.
- context_fit: 2 = speaks to the query's specific context (phase, intensity range, level, population
  such as female / youth / masters, deload week, fault); 1 = general guidance that applies to it
  without naming it (most good passages); 0 = written for another sport, or contradicts the context
  (e.g. maximal loading for a deload query).
- standalone: 1 = usable as an excerpt, even if it starts mid-sentence or has some OCR noise;
  0 = unusable on its own: a bibliography, index, table of contents, table cells without headers,
  captions only.
- grade, the overall usefulness as reference material for the query:
  2 = directly useful: concrete guidance on the query's subject that applies in its context. It
      does not have to name the exact phase or intensity; general prescriptions for the lift and its
      supporting work count, unless they contradict the context;
  1 = partially useful: related background, or the right subject without actionable guidance;
  0 = not useful: a different subject, generic filler, an unusable fragment, or another sport.

Anchors, for a query about a snatch session in the accumulation phase at 70-80%, intermediate athlete:
- grade 2: "In the preparatory period snatch pulls are done at 90-100% of the snatch for 3-4 sets
  of 3, power snatches at 70-75% for doubles ..."
- grade 2: "Muscle snatches: 3-5 sets of 3-5 reps, light, as a technique primer before snatching"
  (concrete, applies to the session, though it names no phase)
- grade 1: "The snatch demands speed under the bar; the athlete must ..." (right subject, no prescription)
- grade 1: "In the accumulation phase volume rises while intensity stays moderate ..." (the phase, no lift specifics)
- grade 0: a clean and jerk programming table, however concrete (a different lift)
- grade 0: a reference list; a tennis conditioning program; "Table 14-6: 0.6-0.75 reps/min" with no headers.
For a fault query, drills for a fault in another phase of the lift are grade 0; drills for a
neighbouring fault in the same phase are at most grade 1.

QUERY: {query}

PASSAGES:
{passages}

Return one judgment per passage, in passage order, using each passage's id."""


def derived_grade(j: PassageJudgment) -> int:
    """The overall grade from the criteria: unusable, off-subject or off-sport is 0;
    on-subject with concrete guidance (and no contradiction) is 2; the rest 1."""
    if j.standalone == 0 or j.topic == 0 or j.context_fit == 0:
        return 0
    if j.topic == 2 and j.actionable == 2:
        return 2
    return 1


def chosen_grade(j: PassageJudgment, source: str = JUDGE_V2_GRADE_SOURCE) -> int:
    return derived_grade(j) if source == "derived" else int(j.grade)


def build_prompt(query: str, candidates: list[dict]) -> str:
    from eval.build_golden import passage_excerpt  # the same excerpt as v1 (EVAL-6)
    passages = "\n\n".join(f"[id {c['id']}] {passage_excerpt(c.get('raw_content'), query)}" for c in candidates)
    return JUDGE_V2_PROMPT.format(query=query, passages=passages)


def parse_reply(text: str, allowed_ids: set[int]) -> dict[int, PassageJudgment]:
    """Validate a reply against GradingReply; keep judgments for the batch's ids
    (first one wins). Raises ValidationError on a malformed reply."""
    reply = GradingReply.model_validate_json(text)
    out: dict[int, PassageJudgment] = {}
    for j in reply.judgments:
        if j.id in allowed_ids and j.id not in out:
            out[j.id] = j
    return out


class JudgeCost:
    """Running cost of the judge's calls: OpenRouter's bill when it reports one,
    else the estimate."""

    def __init__(self):
        self.usd = 0.0
        self.calls = 0

    def add(self, response, model: str) -> None:
        usage = getattr(response, "usage", None)
        self.calls += 1
        if usage is None:
            return
        billed = billed_cost(usage)
        self.usd += billed if billed is not None else estimate_cost(
            getattr(usage, "input_tokens", 0) or 0, getattr(usage, "output_tokens", 0) or 0, model)


def grade_candidates_v2(client, model: str, query: str, candidates: list[dict],
                        cost: JudgeCost | None = None, batch_size: int = GOLDEN_GRADE_BATCH_V2,
                        max_tokens: int = JUDGE_V2_MAX_TOKENS) -> dict[int, PassageJudgment]:
    """Judge a query's candidates in batches. A batch whose reply fails validation
    (or the call fails) is retried once, then the passages it missed are left
    ungraded with a warning; the other batches keep their judgments. A batch that
    comes back with some ids missing is retried once for just those ids."""
    out: dict[int, PassageJudgment] = {}
    for i in range(0, len(candidates), batch_size):
        pending = candidates[i:i + batch_size]
        for attempt in (1, 2):
            ids = {c["id"] for c in pending}
            try:
                response = create_message_with_retries(
                    client, spend_role="judge", model=model, max_tokens=max_tokens,
                    messages=[{"role": "user", "content": build_prompt(query, pending)}],
                    **json_schema_kwargs(GRADING_SCHEMA_V2, thinking_kwargs(model, "disabled")),
                )
                if cost is not None:
                    cost.add(response, model)
                got = parse_reply(message_text(response), ids)
            except (ValidationError, ValueError) as e:
                got = {}
                logger.warning(f"judge v2: invalid reply for {query[:50]!r} batch {i // batch_size} (attempt {attempt}): {e}")
            except Exception as e:     # API error or refusal; LLMRunStop (credit, flex abort) is a BaseException and propagates
                got = {}
                logger.warning(f"judge v2: call failed for {query[:50]!r} batch {i // batch_size} (attempt {attempt}): {e}")
            out.update(got)
            pending = [c for c in pending if c["id"] not in out]
            if not pending:
                break
        if pending:
            logger.warning(f"judge v2: {len(pending)} passage(s) of {query[:50]!r} left ungraded")
    return out


def judgment_record(j: PassageJudgment) -> dict:
    """What golden.json keeps per graded passage, next to the grade."""
    return {**j.model_dump(exclude={"id"}), "derived_grade": derived_grade(j)}
