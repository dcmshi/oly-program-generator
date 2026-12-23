# tests/test_parse_exercise.py
"""
Tests for pipeline._parse_exercise() heuristic extraction.

No DB or API keys needed — tests the pure heuristic logic only.
Run: PYTHONUTF8=1 uv run pytest tests/test_parse_exercise.py
"""

import sys
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).parent.parent))

from pipeline import IngestionPipeline, SourceDocument
from processors.classifier import ClassifiedSection, ContentType
from processors.ingest_stats import IngestStats

# ---------------------------------------------------------------------------
# Minimal stub so we can instantiate IngestionPipeline without real settings
# or DB connections.
# ---------------------------------------------------------------------------

class _FakeSettings:
    anthropic_api_key = ""
    embedding_model = "text-embedding-3-small"
    llm_model = "claude-sonnet-4-6"
    batch_size = 10
    validate_chunks = False
    database_url = ""

class _FakeLoader:
    conn = None

class _FakePrincipleExtractor:
    pass

def _make_pipeline():
    """Build a bare IngestionPipeline with all heavy deps stubbed out."""
    p = object.__new__(IngestionPipeline)
    p.settings = _FakeSettings()
    p.max_pages = 0
    p.pdf_extractor = None
    p.classifier = None
    p.principle_extractor = _FakePrincipleExtractor()
    p.vector_loader = _FakeLoader()
    p.structured_loader = _FakeLoader()
    return p


def _section(title: str, content: str) -> ClassifiedSection:
    return ClassifiedSection(
        content=content,
        content_type=ContentType.EXERCISE_DESCRIPTION,
        metadata={"title": title, "chapter": ""},
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


pipeline = _make_pipeline()


def test_name_from_title():
    section = _section("Power Snatch", "The power snatch is performed with a high pull. The bar is caught above parallel.")
    result = pipeline._parse_exercise(section, source_id=1)
    assert result["name"] == "Power Snatch", result
    assert result["movement_family"] == "snatch", result
    assert result["category"] == "variation", result

def test_name_from_content_when_no_title():
    section = _section("", "Hang Clean\n\nThe hang clean develops rate of force development from the hang position.")
    result = pipeline._parse_exercise(section, source_id=1)
    assert result["name"] == "Hang Clean", result
    assert result["movement_family"] == "clean", result
    assert result["category"] == "variation", result

def test_competition_lift_category():
    section = _section("Snatch", "The snatch is the first competition lift.")
    result = pipeline._parse_exercise(section, source_id=1)
    assert result["category"] == "competition_variant", result
    assert result["movement_family"] == "snatch", result

def test_clean_and_jerk():
    section = _section("Clean & Jerk", "The clean and jerk is the second competition lift.")
    result = pipeline._parse_exercise(section, source_id=1)
    # clean takes priority over jerk in name scan
    assert result["movement_family"] == "clean", result

def test_jerk_only():
    section = _section("Split Jerk", "The split jerk is caught with a split stance.")
    result = pipeline._parse_exercise(section, source_id=1)
    assert result["movement_family"] == "jerk", result
    assert result["category"] == "competition_variant", result

def test_squat_family():
    section = _section("Front Squat", "The front squat builds the receiving position for the clean.")
    result = pipeline._parse_exercise(section, source_id=1)
    assert result["movement_family"] == "squat", result
    assert result["category"] == "strength", result

def test_pull_family():
    # "Snatch Pull" is snatch-family (snatch checked before pull in name scan)
    section = _section("Snatch Pull", "The snatch pull develops pulling strength.")
    result = pipeline._parse_exercise(section, source_id=1)
    assert result["movement_family"] == "snatch", result
    # Pure pull (no competition lift prefix) → pull family + strength category
    section2 = _section("Deadlift", "The deadlift builds pulling strength.")
    result2 = pipeline._parse_exercise(section2, source_id=1)
    assert result2["movement_family"] == "pull", result2
    assert result2["category"] == "strength", result2

def test_press_family():
    section = _section("Push Press", "The push press is used to develop overhead strength.")
    result = pipeline._parse_exercise(section, source_id=1)
    assert result["movement_family"] == "press", result
    assert result["category"] == "strength", result

def test_primary_purpose_extracted():
    section = _section("Block Snatch", "The block snatch develops positional strength from a specific height. It is used in accumulation phases.")
    result = pipeline._parse_exercise(section, source_id=1)
    assert "block snatch" in result["primary_purpose"].lower(), result

def test_source_id_passed_through():
    section = _section("Muscle Snatch", "The muscle snatch builds upper body pulling strength.")
    result = pipeline._parse_exercise(section, source_id=99)
    assert result["source_id"] == 99, result

def test_empty_when_no_name():
    section = _section("", "This section has no recognisable exercise name in it at all.")
    result = pipeline._parse_exercise(section, source_id=1)
    assert result == {}, f"Expected empty dict, got {result}"

def test_the_prefix_stripped():
    section = _section("The Snatch Balance", "The snatch balance is a classic overhead stability exercise.")
    result = pipeline._parse_exercise(section, source_id=1)
    assert result["name"] == "Snatch Balance", result

def test_faults_addressed_default_empty():
    section = _section("Deficit Snatch", "A snatch pulled from a deficit plate.")
    result = pipeline._parse_exercise(section, source_id=1)
    assert result["faults_addressed"] == [], result

def test_accessories_are_catalogued():
    """DOG-2g: rows, planks, good mornings, carries and jumps named no lift
    keyword and were dropped ("no movement keyword")."""
    cases = {
        "Romanian Deadlift": "hinge", "Snatch Grip RDL": "hinge", "Good Morning": "hinge",
        "Back Extension": "hinge", "Glute-Ham Raise": "hinge",
        "Pendlay Row": "row", "Pull-Up": "row", "Chin-ups": "row",
        "Plank": "core", "Hanging Leg Raise": "core", "Sit-Up": "core",
        "Farmer's Carry": "carry", "Box Jump": "plyometric", "Jumping Squat": "plyometric",
        "Walking Lunge": "squat", "Shrug": "pull", "Dips": "press",
    }
    for title, family in cases.items():
        result = pipeline._parse_exercise(_section(title, f"The {title.lower()} builds strength."), 1)
        assert result.get("movement_family") == family, (title, result)
        expected = "accessory" if family in ("hinge", "row", "core", "carry", "plyometric") else "strength"
        assert result["category"] == expected, (title, result)
    # lift families still win where no accessory word appears
    assert pipeline._parse_exercise(_section("Snatch Pull", "x."), 1)["movement_family"] == "snatch"
    assert pipeline._parse_exercise(_section("Clean Deadlift", "x."), 1)["movement_family"] == "clean"
    # "rowing" is not a row, and bare family words are headings
    assert pipeline._parse_exercise(_section("Rowing Machine Intervals", "x."), 1) == {}
    for title in ("Rows", "Carries", "Jumps", "Core", "Accessories"):
        assert pipeline._parse_exercise(_section(title, "This chapter covers several things."), 1) == {}, title


def test_heading_marks_and_section_numbers_are_not_part_of_the_name():
    """Run 1313 catalogued '### 2.5. Isometric Mid-Thigh Pull'."""
    for title, name in {
        "### 2.5. Power Snatch": "Power Snatch", "## 3. The Hang Clean": "Hang Clean", "2.5 Snatch Pull": "Snatch Pull",
        "# Push Press": "Push Press", "2 Position Snatch": "2 Position Snatch", "3-Position Clean": "3-Position Clean",
    }.items():
        assert pipeline._parse_exercise(_section(title, "How to do it."), 1).get("name") == name, title
    for title in ("### 2.5.", "### 4. PULL", "## 2. The Squat",
                  "2.4. Maximum Strength in the Snatch and the Clean and Jerk Before and After Training"):
        assert pipeline._parse_exercise(_section(title, "Some text."), 1) == {}, title


def test_an_article_never_loads_an_exercise():
    """A paper's 'exercise' section is a test procedure: declined, so
    SectionProcessor stores it as prose. A book's still loads."""
    p = _make_pipeline()
    p.structured_loader = MagicMock()
    section = _section("### 2.5. Isometric Mid-Thigh Pull", "Testing was performed on dual force plates.")
    stats = IngestStats(1)
    article = SourceDocument(path=Path("a.txt"), title="Paper", author="A", doc_type="article")
    assert p._process_structured(section, article, 1, stats) is False
    p.structured_loader.load_exercise.assert_not_called()
    assert stats.exercises == 0

    book = SourceDocument(path=Path("b.epub"), title="Book", author="A", doc_type="book")
    assert p._process_structured(section, book, 1, stats) is True
    assert p.structured_loader.load_exercise.call_args.args[0]["name"] == "Isometric Mid-Thigh Pull"
    assert stats.exercises == 1


def test_chapter_headings_are_not_exercises():
    # DOG-1: "The Pull" / "PULL" / "Squat" chapter titles reached the catalogue
    for title in ("The Pull", "Pull", "PULL", "The Squat", "Squat", "SNATCH", "Chapter	15", "Part Two", "Course Corrections"):
        section = _section(title, "This chapter covers the movement in general terms. It has several parts.")
        assert pipeline._parse_exercise(section, source_id=1) == {}, title
    # a real lift named in a heading still parses, with the article stripped either way
    assert pipeline._parse_exercise(_section("The Snatch", "The snatch is the first lift."), 1)["name"] == "Snatch"
    assert pipeline._parse_exercise(_section("", "The Clean\n\nThe clean is the first half of the second lift."), 1)["name"] == "Clean"
    assert pipeline._parse_exercise(_section("Deadlift", "The deadlift builds the pull."), 1)["name"] == "Deadlift"
