#!/usr/bin/env python3
"""
Program-quality judge (EVAL-4): an LLM grader for generated programs.

`model_baseline` measures first-try validity, cost and latency, and since
DOSE-1 code sets the numbers, so "valid" mostly means the names and structure
were right. `program_audit` checks rules. Neither says whether a program is
good coaching. This grades that, in two parts:

**Pairwise comparison** of two programs for the same athlete, on the coach's
rubric (`coach_rubric.COACH_RUBRIC`: progression, selection, dosing, variety,
feasibility, warm-ups / recovery — the same keys a coach grades in `/labels`,
so the judge can later be scored against `coach_labels`), plus `coach_brief`
(only when either program had one) and `rationale_fit` (does the EXPLAIN text
describe the program that was generated), then an overall preference. Pairwise,
not absolute, because judges agree with themselves far more on "which is
better" than on a 1–5 score. Each pair is judged twice with the programs in
both positions; a criterion goes to a program only when both orders pick it,
otherwise it is a tie (position bias), and the report gives the share of
criteria where the two orders agreed. Verdicts are stored in `coach_labels`
terms: `a` = the lower program id.

**Citation faithfulness**, per program and absolute: every (exercise, cited
`[Cn]` chunk) pair, with the exercise's rationale and the chunk excerpt the
session prompt showed (`focused_excerpt` on the session query; a fault chunk
was shown focused on its fault query, which the log does not keep), is judged
`supports` / `partial` / `none`. The lexical check in `program_audit` only
asks whether the chunk names the lift; this asks whether it backs the choice.

Only the eval athlete's programs are sent (`EVAL_ATHLETE_ID`; `--athlete-id`
to change it), and the athlete is described by training fields only — never
the name, email, notes or date of birth. Calls go through the spend ledger
(COST-2) and the run is resumable (`--resume`, RESUME-1). `--dry-run` builds
every prompt and prints their sizes without a call.

    cd oly-agent
    PYTHONUTF8=1 uv run python -m eval.program_judge 65 66 --dry-run
    PYTHONUTF8=1 uv run python -m eval.program_judge 65 66            # 1 pair (2 calls) + citations
    PYTHONUTF8=1 uv run python -m eval.program_judge 61 62 63 64 --no-citations
"""

import argparse
import itertools
import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal

_HERE = Path(__file__).resolve().parent

from coach_rubric import COACH_RUBRIC
from demographics import age_band, age_from_dob
from eval import runs
from explain import _exercise_label
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from weight_resolver import cited_context_labels

from shared import spend
from shared.constants import (
    CITATION_JUDGE_BATCH,
    CITATION_JUDGE_MAX_TOKENS,
    EVAL_ATHLETE_ID,
    PROGRAM_JUDGE_MAX_TOKENS,
    PROGRAM_JUDGE_RATIONALE_MAX_CHARS,
    SNIPPET_MAX_CHARS,
)
from shared.excerpt import focused_excerpt
from shared.exercise_mapping import is_warmup_set
from shared.llm import (
    create_message_with_retries,
    json_schema_kwargs,
    message_text,
    schema_from_model,
    thinking_kwargs,
)

logger = logging.getLogger(__name__)

JUDGE_PROMPT_VERSION = 1

EXTRA_CRITERIA: tuple[tuple[str, str, str], ...] = (
    ("coach_brief", "Coach brief followed",
     "The program does what the coach's brief asks: phase, intensity cap, avoid list, emphasis, the note."),
    ("rationale_fit", "Rationale matches the program",
     "The written rationale describes this program: no lifts, numbers or structure that are not in it."),
)

# Training fields only: never name, email, notes or date of birth (the age band stands in).
ATHLETE_FIELDS: tuple[str, ...] = (
    "level", "training_age_years", "olympic_lifting_experience", "competition_experience",
    "lift_emphasis", "technical_faults", "strength_limiters", "injuries", "biological_sex",
    "bodyweight_kg", "weight_class", "sessions_per_week", "session_duration_minutes",
)


def compare_criteria(has_brief: bool) -> tuple[tuple[str, str, str], ...]:
    extra = EXTRA_CRITERIA if has_brief else tuple(c for c in EXTRA_CRITERIA if c[0] != "coach_brief")
    return COACH_RUBRIC + extra


# ── Loading ──────────────────────────────────────────────────────────────────

@dataclass
class ProgramView:
    program_id: int
    athlete_id: int
    phase: str
    duration_weeks: int
    sessions_per_week: int
    athlete: dict
    coach: dict
    rationale: str
    sessions: list[dict]
    retrieval_sets: dict = field(default_factory=dict)
    chunk_texts: dict = field(default_factory=dict)


def athlete_profile(snapshot: dict, today: date | None = None) -> dict:
    """The allow-listed training fields of an athlete snapshot, plus the age band."""
    out = {k: snapshot[k] for k in ATHLETE_FIELDS if snapshot.get(k) not in (None, "", [])}
    dob = snapshot.get("date_of_birth")
    if isinstance(dob, str):                        # JSONB keeps it as an ISO string
        try:
            dob = date.fromisoformat(dob[:10])
        except ValueError:
            dob = None
    band = age_band(age_from_dob(dob, today or date.today()))
    if band:
        out["age_band"] = band
    return out


def load_program_view(conn, program_id: int, fetch=None) -> ProgramView:
    from program_audit import _fetch, load_citation_context, load_program_sessions

    fetch_all = _fetch(fetch)
    rows = fetch_all(conn, """
        SELECT id, athlete_id, phase, duration_weeks, sessions_per_week, athlete_snapshot,
               generation_params, rationale
        FROM generated_programs WHERE id = %s""", (program_id,))
    if not rows:
        raise SystemExit(f"program {program_id} not found")
    r = rows[0]
    retrieval_sets, chunk_texts = load_citation_context(conn, program_id, fetch=fetch)
    return ProgramView(
        program_id=r["id"], athlete_id=r["athlete_id"], phase=str(r["phase"]),
        duration_weeks=r["duration_weeks"], sessions_per_week=r["sessions_per_week"],
        athlete=athlete_profile(r["athlete_snapshot"] or {}),
        coach=(r["generation_params"] or {}).get("coach") or {},
        rationale=r["rationale"] or "",
        sessions=load_program_sessions(conn, program_id, fetch=fetch),
        retrieval_sets=retrieval_sets, chunk_texts=chunk_texts,
    )


# ── Rendering ────────────────────────────────────────────────────────────────

def _value(v) -> str:
    return ", ".join(str(x).replace("_", " ") for x in v) if isinstance(v, list) else str(v).replace("_", " ")


def render_athlete(profile: dict) -> str:
    return "\n".join(f"- {k.replace('_', ' ')}: {_value(v)}" for k, v in profile.items()) or "- (no profile fields)"


def render_brief(coach: dict) -> str:
    items = {k: v for k, v in coach.items() if v not in (None, "", [])}
    return "\n".join(f"  {k.replace('_', ' ')}: {_value(v)}" for k, v in items.items()) or "  (none)"


def render_session(session: dict) -> str:
    parts = []
    for ex in session.get("exercises") or []:
        label = _exercise_label(ex)
        if is_warmup_set(ex.get("intensity_reference"), ex.get("intensity_pct")):
            label += " (warm-up)"
        parts.append(label)
    head = f"W{session.get('week')} D{session.get('day')}" + (f" {session['label']}" if session.get("label") else "")
    return f"{head}: " + ("; ".join(parts) or "(no exercises)")


def render_program(view: ProgramView, name: str) -> str:
    sessions = sorted(view.sessions, key=lambda s: (s.get("week") or 0, s.get("day") or 0))
    rationale = view.rationale.strip()
    if len(rationale) > PROGRAM_JUDGE_RATIONALE_MAX_CHARS:
        rationale = rationale[:PROGRAM_JUDGE_RATIONALE_MAX_CHARS] + " […]"
    return (
        f"=== PROGRAM {name} ===\n"
        f"Phase: {view.phase.replace('_', ' ')}; {view.duration_weeks} weeks; "
        f"{view.sessions_per_week} sessions per week; {len(sessions)} sessions generated\n"
        f"Coach brief:\n{render_brief(view.coach)}\n"
        f"Sessions (sets x reps @ % of the lift's max):\n"
        + "\n".join(render_session(s) for s in sessions)
        + f"\nWritten rationale:\n{rationale or '(none)'}\n"
        f"=== END PROGRAM {name} ==="
    )


# ── Pairwise comparison ──────────────────────────────────────────────────────

Side = Literal["A", "B", "tie"]


class CriterionVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    criterion: str = Field(description="the criterion key, as listed")
    reason: str = Field(description="one or two sentences comparing the programs on this criterion")
    winner: Side


class CompareReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    criteria: list[CriterionVerdict]
    overall_reason: str
    overall: Side


COMPARE_SCHEMA: dict = schema_from_model(CompareReply)

COMPARE_PROMPT = """\
You are an experienced Olympic weightlifting coach reviewing two training programs written for the
same athlete. Compare them criterion by criterion and say which is better coaching.

ATHLETE:
{athlete}

{program_a}

{program_b}

CRITERIA (key — what it means):
{criteria}

For each criterion, in the order listed, write a short reason that compares the two programs, then the
winner: "A", "B", or "tie" when they are equally good or the difference does not matter for this athlete.
Judge the programs as written; length, formatting and the order they are shown in are not quality. Then
give an overall reason and the overall winner."""


def build_compare_prompt(first: ProgramView, second: ProgramView) -> str:
    criteria = compare_criteria(bool(first.coach or second.coach))
    return COMPARE_PROMPT.format(
        athlete=render_athlete(first.athlete),
        program_a=render_program(first, "A"), program_b=render_program(second, "B"),
        criteria="\n".join(f"- {key} — {title}: {desc}" for key, title, desc in criteria),
    )


def parse_compare(text: str, keys: list[str]) -> dict[str, str]:
    """{criterion key: "A" / "B" / "tie", ..., "overall": ...}. Raises ValueError
    (or ValidationError) when the reply misses a criterion."""
    reply = CompareReply.model_validate_json(text)
    got: dict[str, str] = {}
    for v in reply.criteria:
        if v.criterion in keys and v.criterion not in got:
            got[v.criterion] = v.winner
    missing = [k for k in keys if k not in got]
    if missing:
        raise ValueError(f"no verdict for {missing}")
    got["overall"] = reply.overall
    return got


def combine_orders(first_order: dict[str, str], second_order: dict[str, str]) -> tuple[dict[str, str], float]:
    """Merge the two orders into a / b / tie, where `first_order` showed program
    a as A and `second_order` showed program b as A. A side wins a criterion
    only when both orders pick it. Returns (verdicts, share of keys the two
    orders agreed on)."""
    flip = {"A": "b", "B": "a", "tie": "tie"}
    keep = {"A": "a", "B": "b", "tie": "tie"}
    out, agreed = {}, 0
    for key, first in first_order.items():
        one, two = keep[first], flip[second_order.get(key, "tie")]
        agreed += one == two
        out[key] = one if one == two else "tie"
    return out, (agreed / len(first_order) if first_order else 0.0)


def _call(client, model: str, prompt: str, schema: dict, max_tokens: int):
    return create_message_with_retries(
        client, spend_role="program_judge", model=model, max_tokens=max_tokens,
        messages=[{"role": "user", "content": prompt}],
        **json_schema_kwargs(schema, thinking_kwargs(model, "disabled")),
    )


def judge_pair(client, model: str, a: ProgramView, b: ProgramView, checkpoint=None) -> dict | None:
    """Both orders of one pair (a = the lower id). None when an order's reply
    stays invalid after a retry."""
    if a.program_id > b.program_id:
        a, b = b, a
    keys = [k for k, _, _ in compare_criteria(bool(a.coach or b.coach))]
    orders = {}
    for name, first, second in (("ab", a, b), ("ba", b, a)):
        ck = f"pair:{a.program_id}:{b.program_id}:{name}"
        if checkpoint is not None and ck in checkpoint:
            orders[name] = checkpoint.get(ck)
            continue
        for attempt in (1, 2):
            try:
                response = _call(client, model, build_compare_prompt(first, second), COMPARE_SCHEMA,
                                 PROGRAM_JUDGE_MAX_TOKENS)
                orders[name] = parse_compare(message_text(response), keys)
                break
            except (ValidationError, ValueError) as e:
                logger.warning(f"program judge: invalid verdict for {ck} (attempt {attempt}): {e}")
            except Exception as e:      # API error or refusal; LLMRunStop is a BaseException and propagates
                logger.warning(f"program judge: call failed for {ck} (attempt {attempt}): {e}")
        if name not in orders:
            if checkpoint is not None:
                checkpoint.failed(ck)          # the other order is kept for --resume
            return None
        if checkpoint is not None:
            checkpoint.put(ck, orders[name])
    verdicts, consistency = combine_orders({k: orders["ab"][k] for k in [*keys, "overall"]},
                                           {k: orders["ba"][k] for k in [*keys, "overall"]})
    return {"program_a_id": a.program_id, "program_b_id": b.program_id, "criteria": verdicts,
            "order_consistency": round(consistency, 3), "orders": orders}


# ── Citation faithfulness ────────────────────────────────────────────────────

Support = Literal["supports", "partial", "none"]


class CitationJudgment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pair: int = Field(description="the pair number, as given in [pair N]")
    reason: str = Field(description="one sentence")
    support: Support


class CitationReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    judgments: list[CitationJudgment]


CITATION_SCHEMA: dict = schema_from_model(CitationReply)

CITATION_PROMPT = """\
A program generator chose exercises for an Olympic weightlifting session and cited reference passages
for each choice. Judge whether each cited passage supports the choice it is cited for.

- supports: the passage gives a reason for this exercise or its prescription (sets, reps, intensity,
  placement), for this athlete or session — it need not name the exercise if it clearly covers it
  (e.g. "pulls at 90-100% of the snatch" for a snatch pull)
- partial: related background that makes the choice reasonable but does not back it specifically
- none: the passage is about something else, or contradicts the choice
A rationale may cite other passages too ([C2, C3]); judge only the passage the pair names.

PASSAGES:
{passages}

PAIRS:
{pairs}

Return one judgment per pair, using each pair's number."""


def citation_pairs(view: ProgramView) -> list[dict]:
    """Every (exercise, cited chunk) pair the program's sessions cite, with the
    excerpt the prompt showed. Labels the prompt didn't have are left to
    `program_audit` (an error there)."""
    out = []
    for s in sorted(view.sessions, key=lambda s: (s.get("week") or 0, s.get("day") or 0)):
        rset = {str(e.get("label")): e for e in view.retrieval_sets.get((s.get("week"), s.get("day"))) or []}
        for ex in s.get("exercises") or []:
            for n in cited_context_labels(ex.get("selection_rationale")):
                entry = rset.get(f"C{n}")
                if entry is None:
                    continue
                text = view.chunk_texts.get(entry.get("id"))
                if not text:
                    continue
                out.append({
                    "week": s.get("week"), "day": s.get("day"), "exercise": ex.get("exercise_name"),
                    "prescription": _exercise_label(ex), "rationale": ex.get("selection_rationale") or "",
                    "label": f"C{n}", "chunk_id": entry.get("id"), "population": entry.get("population"),
                    "excerpt": focused_excerpt(text, entry.get("session_query") or "", SNIPPET_MAX_CHARS),
                })
    return out


def build_citation_prompt(pairs: list[tuple[int, dict]]) -> str:
    chunks = {}
    for _, p in pairs:
        chunks.setdefault(p["chunk_id"], p["excerpt"])
    passages = "\n\n".join(f"[passage {cid}] {text}" for cid, text in chunks.items())
    lines = "\n".join(f"[pair {i}] W{p['week']} D{p['day']} {p['prescription']} — cites passage {p['chunk_id']}"
                      f" — rationale: {p['rationale']}" for i, p in pairs)
    return CITATION_PROMPT.format(passages=passages, pairs=lines)


def citation_batches(pairs: list[dict], size: int = CITATION_JUDGE_BATCH) -> list[list[tuple[int, dict]]]:
    """Numbered pairs, grouped by chunk so a passage is shown once per call."""
    numbered = sorted(enumerate(pairs), key=lambda ip: (ip[1]["chunk_id"], ip[0]))
    return [numbered[i:i + size] for i in range(0, len(numbered), size)]


def summarize_citations(pairs: list[dict], judged: dict[int, dict]) -> dict:
    counts = {"supports": 0, "partial": 0, "none": 0}
    for j in judged.values():
        counts[j["support"]] += 1
    n = sum(counts.values())
    return {"pairs": len(pairs), "judged": n, **counts,
            "supported_share": round(counts["supports"] / n, 3) if n else None,
            "unsupported_share": round(counts["none"] / n, 3) if n else None}


def judge_citations(client, model: str, view: ProgramView, checkpoint=None) -> dict:
    pairs = citation_pairs(view)
    judged: dict[int, dict] = {}
    for bi, batch in enumerate(citation_batches(pairs)):
        ck = f"cite:{view.program_id}:{bi}"
        if checkpoint is not None and ck in checkpoint:
            judged.update({int(k): v for k, v in checkpoint.get(ck).items()})
            continue
        earlier: dict[int, dict] = {}
        if checkpoint is not None:             # BUG-81: the pairs an earlier leg did pay for
            earlier = {int(k): v for k, v in checkpoint.partial(ck, {}).items()}
            judged.update(earlier)
            batch = [(i, p) for i, p in batch if i not in earlier]
        ids = {i for i, _ in batch}
        got: dict[int, dict] = {}
        for attempt in (1, 2):
            try:
                response = _call(client, model, build_citation_prompt(batch), CITATION_SCHEMA,
                                 CITATION_JUDGE_MAX_TOKENS)
                reply = CitationReply.model_validate_json(message_text(response))
                got = {j.pair: {"support": j.support, "reason": j.reason} for j in reply.judgments if j.pair in ids}
                if set(got) == ids:
                    break
                logger.warning(f"program judge: {ck} answered {len(got)} of {len(ids)} pairs (attempt {attempt})")
            except (ValidationError, ValueError) as e:
                logger.warning(f"program judge: invalid citation reply for {ck} (attempt {attempt}): {e}")
            except Exception as e:      # API error or refusal; LLMRunStop propagates
                logger.warning(f"program judge: citation call failed for {ck} (attempt {attempt}): {e}")
        judged.update(got)
        if checkpoint is not None:
            save = checkpoint.put if set(got) == ids else checkpoint.failed      # failed: --resume asks for the rest
            save(ck, {str(k): v for k, v in {**earlier, **got}.items()})
    details = [{**{k: p[k] for k in ("week", "day", "exercise", "label", "chunk_id", "population")},
                **judged.get(i, {"support": None, "reason": "not judged"})} for i, p in enumerate(pairs)]
    by_population = summarize_citations([p for p in pairs if p["population"]],
                                        {i: j for i, j in judged.items() if pairs[i]["population"]})
    return {"program_id": view.program_id, **summarize_citations(pairs, judged),
            "population_chunks": by_population, "details": details}


# ── CLI ──────────────────────────────────────────────────────────────────────

def _summary_table(pairs: list[dict], citations: list[dict]) -> str:
    lines = []
    for p in pairs:
        wins = {"a": 0, "b": 0, "tie": 0}
        for key, v in p["criteria"].items():
            if key != "overall":
                wins[v] += 1
        lines.append(f"#{p['program_a_id']} vs #{p['program_b_id']}: overall {p['criteria']['overall']} · "
                     f"criteria a {wins['a']} / tie {wins['tie']} / b {wins['b']} · "
                     f"order agreement {p['order_consistency']:.0%}")
    for c in citations:
        share = "—" if c["supported_share"] is None else f"{c['supported_share']:.0%}"
        lines.append(f"#{c['program_id']} citations: {c['judged']}/{c['pairs']} judged · supports {share} "
                     f"({c['supports']}) · partial {c['partial']} · none {c['none']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("programs", type=int, nargs="+", help="program ids (every pair is compared)")
    ap.add_argument("--model", default=None, help="judge model (default: settings.judge_model)")
    ap.add_argument("--athlete-id", type=int, default=EVAL_ATHLETE_ID,
                    help=f"refuse programs of any other athlete (default {EVAL_ATHLETE_ID}, the eval athlete)")
    ap.add_argument("--no-compare", action="store_true", help="citations only")
    ap.add_argument("--no-citations", action="store_true", help="pairwise only")
    ap.add_argument("--dry-run", action="store_true", help="build every prompt and print sizes; no calls")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    from shared.checkpoint import Checkpoint
    from shared.config import Settings
    from shared.db import get_connection
    from shared.llm import create_llm_client, light_model_for

    settings = Settings()
    conn = get_connection(settings.database_url)
    try:
        views = [load_program_view(conn, pid) for pid in args.programs]
    finally:
        conn.close()
    foreign = [v.program_id for v in views if v.athlete_id != args.athlete_id]
    if foreign:
        raise SystemExit(f"programs {foreign} are not athlete {args.athlete_id}'s — only the eval athlete's "
                         "programs are sent to the judge (--athlete-id to choose another)")
    pairs = [] if args.no_compare else list(itertools.combinations(sorted(views, key=lambda v: v.program_id), 2))
    for a, b in pairs:
        if (a.phase, a.duration_weeks, a.sessions_per_week) != (b.phase, b.duration_weeks, b.sessions_per_week):
            logger.warning(f"#{a.program_id} and #{b.program_id} differ in plan shape — the comparison "
                           "judges the plans as well as the sessions")

    if args.dry_run:
        for a, b in pairs:
            n = len(build_compare_prompt(a, b))
            print(f"pair #{a.program_id} vs #{b.program_id}: 2 calls × {n:,} chars (~{n // 4:,} tokens)")
        for v in ([] if args.no_citations else views):
            batches = citation_batches(citation_pairs(v))
            chars = sum(len(build_citation_prompt(b)) for b in batches)
            print(f"citations #{v.program_id}: {sum(len(b) for b in batches)} pairs, {len(batches)} calls, "
                  f"{chars:,} chars (~{chars // 4:,} tokens)")
        return 0

    model = args.model or settings.judge_model or light_model_for(settings, None)
    out = args.out or _HERE / f"program_judge_{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.json"
    checkpoint = Checkpoint(out, resume=args.resume, signature={
        "model": model, "programs": sorted(args.programs), "prompt_version": JUDGE_PROMPT_VERSION})
    client = create_llm_client(settings)
    started = runs.now()
    pair_results, citation_results = [], []
    with spend.track() as ledger:
        for a, b in pairs:
            result = judge_pair(client, model, a, b, checkpoint)
            if result is None:
                logger.error(f"#{a.program_id} vs #{b.program_id}: no valid verdict — left out")
            else:
                pair_results.append(result)
        for v in ([] if args.no_citations else views):
            citation_results.append(judge_citations(client, model, v, checkpoint))
    report = {
        "meta": {"model": model, "programs": args.programs, "prompt_version": JUDGE_PROMPT_VERSION,
                 "created": datetime.now(UTC).isoformat(timespec="seconds"), "spend": ledger.totals()},
        "pairs": pair_results, "citations": citation_results,
    }
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    finished = checkpoint.finish()
    if finished:
        runs.record_run(
            runs.PROGRAM_JUDGE,
            {"model": model, "programs": args.programs, "prompt_version": JUDGE_PROMPT_VERSION, "resumed": args.resume},
            {"pairs": [{k: v for k, v in p.items() if k != "orders"} for p in pair_results],
             "citations": [{k: v for k, v in c.items() if k != "details"} for c in citation_results]},
            ledger.totals()["usd"], models=[model], started_at=started)
    print(_summary_table(pair_results, citation_results))
    print(ledger.summary())
    print(f"Report: {out}")
    return 0 if finished else 1


if __name__ == "__main__":
    raise SystemExit(main())
