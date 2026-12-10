# tests/test_source_population.py
"""RAGX-7: a source's population comes from its title (no DB)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest
from processors.source_profiles import infer_source_population
from tag_source_population import changes


@pytest.mark.parametrize("title,expected", [
    ("Olympic Weightlifting for Masters: Training at 30, 40, 50 & Beyond", "masters"),
    ("How Do Master Weightlifters Train? A Transnational Study", "masters"),
    ("Health challenges and acute sports injuries restrict weightlifting training of older athletes", "masters"),
    ("How To Avoid Sucking When You Get Older", "masters"),
    ("A Weightlifting Lesson From Miley Cyrus: Aging in the Sport", "masters"),
    ("Weightlifting for Children and Adolescents: A Narrative Review", "youth"),
    ("Performance Development From Youth to Senior and Age of Peak Performance", "youth"),
    ("10 Things New WOMEN Weightlifters Should Know", "female"),
    ("Current evidence shows no influence of women's menstrual cycle phase on acute strength", "female"),
    ("Shouldn’t Female Weightlifters Be Injury Prone?", "female"),
    # not written for one population
    ("Chinese Weightlifting: Technical Mastery and Training", None),
    ("Managing the Training of Weightlifters", None),
    ("Comparison of Warm Up Protocols of High Class Male and Female Weightlifters", None),
    ("The 2013 World Weightlifting Championships: The Women", None),
    ("2012 Asian Weightlifting Chamnpionships: The women", None),   # the stored title's typo
    ("Upper Extremity Injury Surveillance: The High Risk in Youth and Adults With an Underutilization in Older Adults",
     None),
    ("Olympic Weightlifting: A Complete Guide for Athletes and Coaches", None),
    ("", None),
    (None, None),
])
def test_population_is_inferred_from_the_title(title, expected):
    assert infer_source_population(title) == expected


def test_backfill_lists_only_rows_whose_tag_changes():
    rows = [(1, "Olympic Weightlifting for Masters", None), (2, "Olympic Weightlifting for Masters", "masters"),
            (3, "The Training of the Weightlifter", "youth"), (4, "The Training of the Weightlifter", None)]
    assert changes(rows) == [(1, "Olympic Weightlifting for Masters", None, "masters"),
                             (3, "The Training of the Weightlifter", "youth", None)]
