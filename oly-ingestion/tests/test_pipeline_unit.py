# tests/test_pipeline_unit.py
"""
Unit tests for IngestionPipeline._parse_program_template.

Mocks the Anthropic client so no API key or DB is needed.

Run: PYTHONUTF8=1 uv run pytest tests/test_pipeline_unit.py
"""

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).parent.parent))

from pipeline import IngestionPipeline

# ── Helpers ───────────────────────────────────────────────────────────────────

def _make_section(content: str, metadata: dict | None = None):
    section = MagicMock()
    section.content = content
    section.metadata = metadata or {}
    return section


def _make_source(title: str = "Test Book"):
    source = MagicMock()
    source.title = title
    return source


def _make_llm_response(data: dict) -> MagicMock:
    """Build a mock Anthropic message response returning JSON text."""
    resp = MagicMock()
    resp.content = [MagicMock(text=json.dumps(data))]
    return resp


def _make_pipeline(mock_client) -> MagicMock:
    """Create a minimal mock pipeline self with a controlled Anthropic client.

    No spec= — IngestionPipeline sets principle_extractor in __init__ so spec
    would block attribute access before our assignment.
    """
    pipeline = MagicMock()
    pipeline.principle_extractor._get_client.return_value = mock_client
    pipeline.settings.llm_model = "claude-sonnet-4-6"
    pipeline.settings.template_model = ""          # blank → follows llm_model
    pipeline.settings.llm_max_tokens = 4096
    return pipeline


def _call(pipeline, section, source=None, source_id=1):
    return IngestionPipeline._parse_program_template(
        pipeline, section, source or _make_source(), source_id
    )


# ── Tests ─────────────────────────────────────────────────────────────────────

def test_continuation_week_without_week_number_no_crash():
    """audit2-L2: a continuation week missing "week_number" must be dropped, not
    KeyError the whole template section away."""
    good = {"week_number": 2, "sessions": [{"day": "Day 1", "exercises": []}]}
    malformed = {"sessions": [{"day": "Day 2", "exercises": []}]}  # no week_number
    first = {"week_number": 1, "sessions": [{"day": "Day 1", "exercises": []}] * 3}
    mock_client = MagicMock()
    mock_client.messages.create.side_effect = [
        _make_llm_response({"duration_weeks": 0, "sessions_per_week": 0, "weeks": [first]}),
        _make_llm_response({"weeks": [malformed, good]}),
        _make_llm_response({}),
        _make_llm_response({}),
    ]
    section = _make_section("x" * 20000)
    pipeline = _make_pipeline(mock_client)
    result = _call(pipeline, section)  # must not raise
    week_numbers = [w.get("week_number") for w in result["program_structure"]["weeks"] if isinstance(w, dict)]
    assert 2 in week_numbers, week_numbers


def test_explicit_null_weeks_no_crash():
    """audit4 (from the audit3-review pass): '"weeks": null' TypeError'd at
    len()/comprehension and lost the template — same input class as the dims."""
    # null dims force the inference path, which does len(parsed["weeks"])
    llm_data = {"athlete_level": "any", "goal": "general_strength",
                "duration_weeks": None, "sessions_per_week": None, "weeks": None}
    mock_client = MagicMock()
    mock_client.messages.create.return_value = _make_llm_response(llm_data)
    result = _call(_make_pipeline(mock_client), _make_section("short " * 10))  # must not raise
    assert result["duration_weeks"] == 0, result  # nothing to infer from — guard skips it downstream


def test_explicit_null_dims_rescued_by_inference():
    """audit3-L1 (ingestion): "duration_weeks": null (key present) bypassed the
    ==0 inference gate, so a valid template was skipped downstream."""
    llm_data = {
        "athlete_level": "any", "goal": "general_strength",
        "duration_weeks": None, "sessions_per_week": None,
        "weeks": [
            {"week_number": 1, "sessions": [{}] * 3},
            {"week_number": 2, "sessions": [{}] * 3},
        ],
    }
    mock_client = MagicMock()
    mock_client.messages.create.return_value = _make_llm_response(llm_data)
    result = _call(_make_pipeline(mock_client), _make_section("short " * 10))
    assert result["duration_weeks"] == 2, result["duration_weeks"]
    assert result["sessions_per_week"] == 3, result["sessions_per_week"]


def test_first_window_null_week_number_no_crash():
    """audit3-L2 (ingestion): a first-window week with "week_number": null hit
    max({1, None}) outside the try → TypeError → template lost."""
    first = {"duration_weeks": 0, "sessions_per_week": 0, "weeks": [
        {"week_number": 1, "sessions": [{}] * 3},
        {"week_number": None, "sessions": [{}] * 3},
    ]}
    mock_client = MagicMock()
    mock_client.messages.create.side_effect = [
        _make_llm_response(first),
        _make_llm_response({}),
        _make_llm_response({}),
    ]
    result = _call(_make_pipeline(mock_client), _make_section("x" * 20000))  # must not raise
    assert result["duration_weeks"] >= 1, result


def test_first_window_empty_continuation_still_scans():
    """ING-L4: a 20k-char section opening with prose legitimately parses the
    first window to {} — the continuation loop must still scan the remaining
    content instead of silently dropping every later week."""
    week = {"week_number": 1, "sessions": [{"day": "Day 1", "exercises": []}] * 3}
    mock_client = MagicMock()
    mock_client.messages.create.side_effect = [
        _make_llm_response({}),                 # first window: prose only
        _make_llm_response({"weeks": [week]}),  # continuation finds the weeks
        _make_llm_response({}),                 # empty window
        _make_llm_response({}),                 # empty → MAX_EMPTY stop
    ]

    section = _make_section("x" * 20000)
    pipeline = _make_pipeline(mock_client)
    result = _call(pipeline, section)

    assert mock_client.messages.create.call_count >= 2, \
        "continuation never ran after an empty first window (ING-L4)"
    assert result["duration_weeks"] == 1, result

def test_short_section_single_llm_call():
    """Section < 5000 chars makes one LLM call and returns its metadata."""
    llm_data = {
        "athlete_level": "intermediate",
        "goal": "general_strength",
        "duration_weeks": 4,
        "sessions_per_week": 4,
        "weeks": [
            {"week_number": 1, "sessions": [{}] * 4},
            {"week_number": 2, "sessions": [{}] * 4},
            {"week_number": 3, "sessions": [{}] * 4},
            {"week_number": 4, "sessions": [{}] * 4},
        ],
    }
    mock_client = MagicMock()
    mock_client.messages.create.return_value = _make_llm_response(llm_data)

    section = _make_section("short content " * 10)  # well under 5000 chars
    pipeline = _make_pipeline(mock_client)
    result = _call(pipeline, section)

    assert mock_client.messages.create.call_count == 1
    assert result["duration_weeks"] == 4
    assert result["sessions_per_week"] == 4
    assert result["athlete_level"] == "intermediate"


def test_long_section_triggers_continuation():
    """Section > 5000 chars makes a second (continuation) LLM call."""
    first_response = {
        "athlete_level": "intermediate",
        "goal": "general_strength",
        "duration_weeks": 8,
        "sessions_per_week": 4,
        "weeks": [
            {"week_number": 1, "sessions": []},
            {"week_number": 2, "sessions": []},
            {"week_number": 3, "sessions": []},
            {"week_number": 4, "sessions": []},
        ],
    }
    continuation_response = {
        "weeks": [
            {"week_number": 5, "sessions": []},
            {"week_number": 6, "sessions": []},
            {"week_number": 7, "sessions": []},
            {"week_number": 8, "sessions": []},
        ]
    }
    mock_client = MagicMock()
    mock_client.messages.create.side_effect = [
        _make_llm_response(first_response),
        _make_llm_response(continuation_response),
    ]

    # Content > 5000 chars to trigger continuation
    section = _make_section("x " * 3000)
    pipeline = _make_pipeline(mock_client)
    result = _call(pipeline, section)

    assert mock_client.messages.create.call_count == 2
    # All 8 weeks should be merged into program_structure
    weeks = result["program_structure"].get("weeks", [])
    assert len(weeks) == 8
    week_numbers = {w["week_number"] for w in weeks}
    assert week_numbers == set(range(1, 9))


def test_continuation_deduplicates_seen_weeks():
    """Duplicate week numbers from continuation are filtered by seen_weeks set."""
    first_response = {
        "duration_weeks": 4,
        "sessions_per_week": 4,
        "weeks": [
            {"week_number": 1, "sessions": []},
            {"week_number": 2, "sessions": []},
        ],
    }
    # Continuation returns week 2 again (duplicate) plus new week 3
    continuation_response = {
        "weeks": [
            {"week_number": 2, "sessions": []},  # duplicate — should be skipped
            {"week_number": 3, "sessions": []},
        ]
    }
    mock_client = MagicMock()
    mock_client.messages.create.side_effect = [
        _make_llm_response(first_response),
        _make_llm_response(continuation_response),
        # Third call returns no new weeks → loop terminates
        _make_llm_response({"weeks": []}),
    ]

    section = _make_section("x " * 3000)
    pipeline = _make_pipeline(mock_client)
    result = _call(pipeline, section)

    weeks = result["program_structure"].get("weeks", [])
    week_numbers = [w["week_number"] for w in weeks]
    assert week_numbers.count(2) == 1, "Week 2 should not be duplicated"
    assert 3 in week_numbers


def test_week_split_across_windows_keeps_its_later_days():
    """ING-EVAL-1: the first window ended inside week 2 (Day 1 only); the
    continuation re-reads week 2 whole. Its missing days are merged into the
    parsed week instead of the whole week being dropped as already seen, and
    the continuation is asked from the week before the possibly partial one."""
    ex = [{"name": "Snatch", "sets": 3, "reps": 2}]
    whole = ex + [{"name": "Back Squat", "sets": 5, "reps": 3}]
    first = {"weeks": [
        {"week_number": 1, "sessions": [{"day": "Day 1", "exercises": ex}, {"day": "Day 2", "exercises": ex}]},
        {"week_number": 2, "sessions": [{"day": "Day 1", "exercises": ex}]},           # cut off mid-day
    ]}
    continuation = {"weeks": [
        {"week_number": 2, "sessions": [{"day": "Day 1", "exercises": whole}, {"day": "Day 2", "exercises": ex}]},
        {"week_number": 3, "sessions": [{"day": "Day 1", "exercises": ex}]},
    ]}
    mock_client = MagicMock()
    mock_client.messages.create.side_effect = [
        _make_llm_response(first), _make_llm_response(continuation),
        _make_llm_response({"weeks": []}), _make_llm_response({"weeks": []}),
    ]
    result = _call(_make_pipeline(mock_client), _make_section("x " * 3000))

    weeks = {w["week_number"]: w for w in result["program_structure"]["weeks"]}
    assert [s["day"] for s in weeks[2]["sessions"]] == ["Day 1", "Day 2"]
    assert len(weeks[2]["sessions"][0]["exercises"]) == 2, "the cut-off day is replaced by the whole re-read"
    assert 3 in weeks and list(weeks) == [1, 2, 3]
    second_prompt = mock_client.messages.create.call_args_list[1].kwargs["messages"][0]["content"]
    assert "weeks 1–1." in second_prompt


def test_duration_weeks_inferred_from_weeks_count():
    """When LLM returns duration_weeks=0, it is inferred from len(weeks)."""
    llm_data = {
        "duration_weeks": 0,  # LLM failed to fill this in
        "sessions_per_week": 4,
        "weeks": [
            {"week_number": 1, "sessions": []},
            {"week_number": 2, "sessions": []},
            {"week_number": 3, "sessions": []},
        ],
    }
    mock_client = MagicMock()
    mock_client.messages.create.return_value = _make_llm_response(llm_data)

    section = _make_section("short content")
    pipeline = _make_pipeline(mock_client)
    result = _call(pipeline, section)

    assert result["duration_weeks"] == 3, (
        f"Expected 3 (inferred from weeks), got {result['duration_weeks']}"
    )


def test_sessions_per_week_inferred_from_first_week():
    """When LLM returns sessions_per_week=0, infer from first week's session count."""
    llm_data = {
        "duration_weeks": 4,
        "sessions_per_week": 0,  # LLM failed to fill this in
        "weeks": [
            {"week_number": 1, "sessions": [{}, {}, {}, {}]},  # 4 sessions
        ],
    }
    mock_client = MagicMock()
    mock_client.messages.create.return_value = _make_llm_response(llm_data)

    section = _make_section("short content")
    pipeline = _make_pipeline(mock_client)
    result = _call(pipeline, section)

    assert result["sessions_per_week"] == 4, (
        f"Expected 4 (inferred from first week), got {result['sessions_per_week']}"
    )


def test_llm_failure_raises_so_the_section_is_retried():
    """BUG-54: a failed template call used to return {} — load_program skipped
    it, the section counted as done and the template was lost for good. The
    ingest path raises, so _route_sections records the section as failed."""
    import pytest
    from pipeline import TemplateParseError
    mock_client = MagicMock()
    mock_client.messages.create.side_effect = RuntimeError("API timeout")

    section = _make_section("content", metadata={"program_name": "My Program"})
    pipeline = _make_pipeline(mock_client)
    with pytest.raises(TemplateParseError, match="API timeout"):
        _call(pipeline, section, source_id=1)


def test_failed_continuation_raises_instead_of_storing_a_truncated_template():
    """BUG-54: a continuation window that failed used to end the scan and store
    the weeks parsed so far as the whole program."""
    import pytest
    from pipeline import TemplateParseError
    first = {"duration_weeks": 8, "sessions_per_week": 3,
             "weeks": [{"week_number": 1, "sessions": [{"day": "Day 1", "exercises": []}]}]}
    mock_client = MagicMock()
    mock_client.messages.create.side_effect = [_make_llm_response(first), RuntimeError("503")]
    pipeline = _make_pipeline(mock_client)
    with pytest.raises(TemplateParseError, match="continuation"):
        _call(pipeline, _make_section("x" * 9000))


def test_template_errors_list_keeps_the_tolerant_parse_for_the_model_comparison():
    """template_model_compare passes `errors=`: failures are collected and the
    partial parse comes back, so the comparison can score it. An explicit {}
    ("not a parseable program") is a result either way."""
    from pipeline import parse_program_template_text
    first = {"duration_weeks": 8, "weeks": [{"week_number": 1, "sessions": []}]}
    client = MagicMock()
    client.messages.create.side_effect = [_make_llm_response(first), RuntimeError("503")]
    errors: list[str] = []
    parsed = parse_program_template_text(client, "claude-sonnet-4-6", 4096, "x" * 9000, "label", errors=errors)
    assert [w["week_number"] for w in parsed["weeks"]] == [1]
    assert len(errors) == 1 and errors[0].startswith("continuation: ")

    client = MagicMock()
    client.messages.create.return_value = _make_llm_response({})
    assert parse_program_template_text(client, "claude-sonnet-4-6", 4096, "prose", "label") == {}


# ── Runner ────────────────────────────────────────────────────────────────────


def test_template_parse_disables_thinking_and_grows_on_truncation():
    """MODEL-1: a Sonnet 5 llm_model must not run adaptive thinking on the JSON
    parse, and a max_tokens stop is retried with a doubled budget rather than
    parsed as broken JSON (the 2026-09-16 re-ingest lost Takano templates to
    "Expecting property name enclosed in double quotes")."""
    data = {"duration_weeks": 1, "sessions_per_week": 1,
            "weeks": [{"week_number": 1, "sessions": [{"day": "Day 1", "exercises": []}]}]}
    truncated = _make_llm_response(data)
    truncated.content = [MagicMock(text="[{")]
    truncated.stop_reason = "max_tokens"
    good = _make_llm_response(data)
    good.stop_reason = "end_turn"
    mock_client = MagicMock()
    mock_client.messages.create.side_effect = [truncated, good]
    pipeline = _make_pipeline(mock_client)
    pipeline.settings.llm_model = "claude-sonnet-5"
    result = _call(pipeline, _make_section("x" * 1000))
    assert result["program_structure"]["weeks"][0]["week_number"] == 1
    calls = mock_client.messages.create.call_args_list
    assert [c.kwargs["max_tokens"] for c in calls] == [4096, 8192]
    assert all(c.kwargs["thinking"] == {"type": "disabled"} for c in calls)


def test_flush_principle_batch_loads_per_section_and_counts():
    """Queued sections go to extract_batch as (key, text, title); each section's
    principles are loaded separately and one failed load doesn't lose the rest."""
    pipeline = MagicMock()
    pipeline.principle_extractor.extract_batch.return_value = {"3": ["p1", "p2"], "7": ["p3"], "9": []}
    pipeline.structured_loader.load_principles.side_effect = [None, RuntimeError("bad row"), None]

    total = IngestionPipeline._flush_principle_batch(
        pipeline, [(3, "text a"), (7, "text b"), (9, "text c")], _make_source("Book"), 42, run_id=5, resume_from=0
    )

    assert pipeline.principle_extractor.extract_batch.call_args.args[0] == [
        ("3", "text a", "Book"), ("7", "text b", "Book"), ("9", "text c", "Book"),
    ]
    assert total == 2                                   # section 7's load failed → not counted
    assert pipeline._rollback_connections.call_count == 1
    assert pipeline.structured_loader.update_run_progress.call_count == 0


def test_flush_principle_batch_reports_failed_sections():
    """BUG-54: a queued section whose load fails, or whose batch window failed,
    is handed back in `failed` (the caller holds the checkpoint before it) and
    left out of `loaded`; its principles are never loaded."""
    pipeline = MagicMock()

    def extract_batch(items, failures):
        failures["9"] = "window 9-w0: errored"
        return {"3": ["p1", "p2"], "7": ["p3"], "9": []}
    pipeline.principle_extractor.extract_batch.side_effect = extract_batch
    pipeline.structured_loader.load_principles.side_effect = [None, RuntimeError("bad row")]
    failed: list[dict] = []
    loaded: dict[int, int] = {}

    total = IngestionPipeline._flush_principle_batch(
        pipeline, [(3, "a"), (7, "b"), (9, "c")], _make_source("Book"), 42, run_id=5, resume_from=0,
        failed=failed, loaded=loaded,
    )

    assert total == 2 and loaded == {3: 2}
    assert [f["index"] for f in failed] == [7, 9]
    assert failed[0]["error"] == "RuntimeError: bad row" and "9-w0" in failed[1]["error"]
    assert pipeline.structured_loader.load_principles.call_count == 2      # section 9 never loaded


def test_flush_principle_batch_failure_rewinds_checkpoint_and_raises():
    """A failed batch rewinds the checkpoint to the first queued section (not
    to resume_from — section 2 finished in this run, RESUME-1) so a resumed run
    re-queues them instead of skipping them."""
    pipeline = MagicMock()
    pipeline.principle_extractor.extract_batch.side_effect = TimeoutError("batch never ended")
    try:
        IngestionPipeline._flush_principle_batch(
            pipeline, [(3, "a")], _make_source(), 1, run_id=5, resume_from=2
        )
        raise AssertionError("expected the batch error to propagate")
    except TimeoutError:
        pass
    pipeline.structured_loader.update_run_progress.assert_called_once_with(
        5, pages_processed=3, last_processed_page=3
    )
    pipeline.structured_loader.load_principles.assert_not_called()


def test_prepare_pdf_pages_joins_pages_and_strips_running_heads():
    """RAG-H1: PDF pages become one document — running heads and folios removed,
    a sentence split by the page break re-joined, paragraph breaks kept."""
    pages = [
        "Intervention\nThe lifter must keep the bar\n12",
        "Intervention\nclose to the body. Next sentence.\n13",
        "Intervention\nA new paragraph.\n14",
    ]
    out = IngestionPipeline._prepare_pdf_pages(pages)
    assert out == ["The lifter must keep the bar close to the body. Next sentence.\n\nA new paragraph."]


def test_prepare_pdf_pages_empty_input_returns_empty_list():
    assert IngestionPipeline._prepare_pdf_pages(["", "   "]) == []


# ── RAG-H2: chunk_type inference ─────────────────────────────────────────────

def _section(content, title="", content_type="prose"):
    s = MagicMock()
    s.content = content
    s.metadata = {"title": title}
    s.content_type = MagicMock(value=content_type)
    return s


def test_infer_chunk_type_scans_title_and_content():
    """A titled section whose title matches nothing must still be scanned by
    content — `title or content` skipped the body whenever a title existed, and
    after RAG-H1 nearly every section has one."""
    s = _section("Plan the mesocycle so that volume peaks before intensity.", title="Chapter 7")
    assert IngestionPipeline._infer_chunk_type(s) == "periodization"


def test_infer_chunk_type_uses_word_boundaries():
    """`miss` must not fire on `permission`/`mission`; `error` not on `terror`."""
    assert IngestionPipeline._infer_chunk_type(_section("With the coach's permission, the mission continued.")) == "concept"
    assert IngestionPipeline._infer_chunk_type(_section("Athletes who miss the jerk forward need this drill.")) == "fault_correction"


def test_infer_chunk_type_periodization_before_recovery():
    """77/97 chunks mentioning 'accumulation' were labelled recovery_adaptation
    because 'adaptation' was tested first; periodisation vocabulary now wins."""
    s = _section("During accumulation, training adaptation is driven by volume and recovery between sessions.")
    assert IngestionPipeline._infer_chunk_type(s) == "periodization"
    assert IngestionPipeline._infer_chunk_type(_section("A deload week every fourth week.")) == "periodization"
    assert IngestionPipeline._infer_chunk_type(_section("Begin the taper two weeks out.")) == "periodization"


def test_infer_chunk_type_recovery_still_reachable():
    s = _section("Sleep and restoration between sessions determine how quickly fatigue clears.")
    assert IngestionPipeline._infer_chunk_type(s) == "recovery_adaptation"


def test_select_chunker_mapped_title_wins_over_article_sizing():
    """Papers are ingested with --type article; a SOURCE_PROFILE_MAP title must
    still get its mapped profile (research), not web dynamic sizing."""
    from types import SimpleNamespace

    from processors.chunker import SourceProfile

    long_pages = ["word " * 5000]
    paper = SimpleNamespace(title="Tapering and Peaking in the Weight Lifting Sports: A Systematic Review",
                            doc_type="article")
    assert IngestionPipeline._select_chunker(paper, long_pages).source_profile is SourceProfile.RESEARCH
    web = SimpleNamespace(title="Some Unmapped Article", doc_type="article")
    assert IngestionPipeline._select_chunker(web, long_pages).source_profile is SourceProfile.THEORY_HEAVY
    book = SimpleNamespace(title="Some Unmapped Book", doc_type="book")
    assert IngestionPipeline._select_chunker(book, long_pages).source_profile is SourceProfile.PROGRAMMING_FOCUSED


def test_no_template_window_for_text_the_last_one_already_held():
    """REFAC-8: 9,001 chars paid a third call for one character inside window 2."""
    from pipeline import parse_program_template_text

    from shared.constants import TEMPLATE_WINDOW_CHARS, TEMPLATE_WINDOW_OVERLAP_CHARS
    step = TEMPLATE_WINDOW_CHARS - TEMPLATE_WINDOW_OVERLAP_CHARS
    for n_chars, calls in ((TEMPLATE_WINDOW_CHARS, 1), (2 * step + 1, 2), (step + TEMPLATE_WINDOW_CHARS, 2),
                           (step + TEMPLATE_WINDOW_CHARS + 1, 3)):
        client = MagicMock()
        client.messages.create.side_effect = lambda **kw: _make_llm_response({"weeks": []})
        parse_program_template_text(client, "claude-sonnet-4-6", 4096, "x" * n_chars, "label")
        assert client.messages.create.call_count == calls, n_chars
