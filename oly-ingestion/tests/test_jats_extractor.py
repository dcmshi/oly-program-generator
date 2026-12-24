"""extractors/jats_extractor — Europe PMC JATS XML → pipeline text."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from extractors.jats_extractor import jats_to_text

_XML = """<?xml version="1.0"?>
<article xmlns:xlink="http://www.w3.org/1999/xlink">
 <front><article-meta>
   <title-group><article-title>Step and Exponential Taper in Strength Athletes</article-title></title-group>
   <abstract><p>A taper is often prescribed <xref ref-type="bibr" rid="B1">1</xref>, <xref rid="B2">2</xref>.</p></abstract>
 </article-meta></front>
 <body>
  <sec id="s1"><title>Introduction</title>
   <p>Tapers reduce volume by 41–60% [<xref rid="B3">3</xref>] while intensity is held.</p>
   <sec id="s1a"><title>Design</title><p>Sixteen powerlifters were matched.</p>
     <list><list-item><p>step taper</p></list-item><list-item><p>exponential taper</p></list-item></list>
   </sec>
  </sec>
  <sec id="s2"><title>Training Program</title>
   <table-wrap id="T1"><label>Table 1</label><caption><p>Weekly loading.</p></caption>
     <table><tr><th>Week</th><th>Sets x reps</th></tr><tr><td>1</td><td>3 x 5 @ 80%</td></tr></table>
     <table-wrap-foot><p>Footnote to drop</p></table-wrap-foot>
   </table-wrap>
   <fig id="F1"><caption><p>Figure 1. Study timeline.</p></caption><graphic xlink:href="f1.jpg"/></fig>
  </sec>
 </body>
 <back><ref-list><ref id="B1"><mixed-citation>Reference One</mixed-citation></ref></ref-list></back>
</article>"""


def test_jats_to_text_renders_headings_paragraphs_tables_and_drops_references():
    text = jats_to_text(_XML)
    assert text.startswith("# Step and Exponential Taper in Strength Athletes\n\n## Abstract\n\nA taper is often prescribed.\n\n")
    assert "## Introduction\n\nTapers reduce volume by 41–60% while intensity is held.\n\n### Design" in text
    assert "- step taper\n\n- exponential taper" in text
    assert "\n\nTable 1 Weekly loading.\nWeek\tSets x reps\n1\t3 x 5 @ 80%\n\n" in text
    assert "Figure 1. Study timeline." in text
    for dropped in ("Reference One", "Footnote to drop", "[]", "[,]", "f1.jpg"):
        assert dropped not in text, dropped
    assert text.endswith("\n") and "\n\n\n" not in text


def test_table_and_list_inside_a_paragraph_are_rendered_once_on_their_own_lines():
    """BUG-18: _text descended into a <p>'s table-wrap / list, so the sentence read
    "Loads were as follows.Table 1Snatch80% Clean85%" and the table was then
    rendered a second time; a list inside a <p> was only ever inlined."""
    xml = """<article><body><sec><title>Methods</title>
      <p>Loads were as follows.<table-wrap id="T1"><label>Table 1</label>
        <table><tr><td>Snatch</td><td>80%</td></tr><tr><td>Clean</td><td>85%</td></tr></table>
      </table-wrap> Sessions ran twice weekly.</p>
      <p>Lifts used:<list><list-item><p>power snatch<list><list-item><p>from blocks</p></list-item></list></p></list-item>
        <list-item><p>back squat</p></list-item></list></p>
      <p>See figure.<fig id="F1"><caption><p>Figure 1. Timeline.</p></caption></fig></p>
    </sec></body></article>"""
    text = jats_to_text(xml)
    assert "Loads were as follows. Sessions ran twice weekly.\n\nTable 1\nSnatch\t80%\nClean\t85%" in text
    assert text.count("Snatch\t80%") == 1 and "Snatch80%" not in text and "Table 1Snatch" not in text
    assert "Lifts used:\n\n- power snatch\n\n- from blocks\n\n- back squat" in text
    assert text.count("from blocks") == 1
    assert "See figure.\n\nFigure 1. Timeline." in text


def test_fetch_goes_through_the_polite_fetcher():
    """CLEAN-6: no private requests.get loop — web_fetch._get_with_retry, cached."""
    from unittest.mock import MagicMock, patch

    import pytest
    from extractors.jats_extractor import JatsFetchError, fetch_jats

    with patch("web_fetch._get_with_retry", return_value=(MagicMock(text="<article/>"), False)) as get:
        assert fetch_jats("PMC1") == "<article/>"
    assert get.call_args.kwargs["cache"] is True and "PMC1/fullTextXML" in get.call_args.args[0]
    with patch("web_fetch._get_with_retry", return_value=(None, True)), pytest.raises(JatsFetchError, match="not available"):
        fetch_jats("PMC2")


# ── BUG-57 ───────────────────────────────────────────────────────────

_TABLE_XML = """<article><body><sec><title>Program</title>
  <table-wrap id="T1"><label>Table 1</label><caption><p>Loads.</p></caption>
    <table><thead><tr><th>Wk</th><th>Sets</th><th>Load</th></tr></thead>
      <tbody><tr><td>1</td><td>5</td><td>80%</td></tr><tr><td>2</td><td>4</td><td>85%</td></tr>
             <tr><td>3</td><td>3</td><td>90%</td></tr></tbody></table>
  </table-wrap>
  <p>After the table.</p>
</sec></body></article>"""


def test_a_table_is_one_block_the_chunker_recognises():
    """Rows used to be separate \\n\\n paragraphs ('Table 1 Loads.\\n\\nWk\\tSets\\n\\n1\\t5…'),
    so SemanticChunker._is_table never fired, the header was never repeated and
    rows were split from their header across chunks."""
    from processors.chunker import SemanticChunker

    text = jats_to_text(_TABLE_XML)
    block = "Table 1 Loads.\nWk\tSets\tLoad\n1\t5\t80%\n2\t4\t85%\n3\t3\t90%"
    assert f"## Program\n\n{block}\n\nAfter the table." in text
    paragraphs = text.split("\n\n")
    assert block in paragraphs and SemanticChunker._is_table(block)


def test_floats_group_tables_follow_the_body_once():
    """Hornsby 2017 / Stavropoulos 2025 keep every table in <floats-group>, which
    was never read; other articles carry a body copy as well."""
    def table(tid, label, cell):
        return (f'<table-wrap id="{tid}"><label>{label}</label><caption><p>Loads.</p></caption><table>'
                f"<tr><th>Wk</th><th>Load</th></tr><tr><td>1</td><td>{cell}</td></tr></table></table-wrap>")

    def article(in_body, floats):
        return (f'<article><body><sec><title>Methods</title><p>See <xref ref-type="table" rid="t1">Table 1</xref>.</p>{in_body}'
                f"</sec></body><back><ref-list><ref><p>Ref.</p></ref></ref-list></back><floats-group>{floats}</floats-group></article>")

    fig = '<fig id="f1"><label>Figure 1</label><caption><p>Weekly volume.</p></caption><graphic href="g.jpg"/></fig>'
    text = jats_to_text(article("", fig + table("t1", "Table 1", "80%") + table("t2", "Table 2", "85%")))
    assert text.endswith("## Tables and Figures\n\nWeekly volume.\n\nTable 1 Loads.\nWk\tLoad\n1\t80%\n\n"
                         "Table 2 Loads.\nWk\tLoad\n1\t85%\n")
    assert "Ref." not in text

    # a table the body already has — same id, or the same label under another id — is not repeated
    text = jats_to_text(article(table("t1", "Table 1", "80%") + table("t2-body", "Table 2", "85%"),
                                table("t1", "Table 1", "80%") + table("t2", "Table 2.", "85%")))
    assert text.count("Table 1 Loads.") == 1 and text.count("Loads.") == 2 and "Tables and Figures" not in text


def test_formula_text_is_kept():
    """inline-formula / disp-formula were dropped whole: "Load was of 1RM."."""
    xml = """<article xmlns:mml="http://www.w3.org/1998/Math/MathML"><body><sec><title>Methods</title>
      <p>Load was <inline-formula>80%</inline-formula> of 1RM.</p>
      <p>Volume fell by <inline-formula><mml:math><mml:mrow><mml:mn>41</mml:mn><mml:mo>%</mml:mo></mml:mrow></mml:math></inline-formula> in the taper.</p>
      <p>Intensity was <inline-formula><alternatives>
          <mml:math><mml:mn>92.5</mml:mn><mml:mo>%</mml:mo></mml:math>
          <tex-math>\\documentclass[12pt]{minimal}\\begin{document}$$92.5\\%$$\\end{document}</tex-math>
          <inline-graphic href="eq1.gif"/></alternatives></inline-formula> of the best lift.</p>
      <p>Only TeX: <inline-formula><tex-math>\\documentclass[12pt]{minimal}\\usepackage{amsmath}\\begin{document}$$70\\%$$\\end{document}</tex-math></inline-formula> here.</p>
      <p>Ratio <inline-formula><mml:math><mml:mfrac><mml:mn>1</mml:mn><mml:mn>2</mml:mn></mml:mfrac></mml:math></inline-formula> of the total.</p>
      <disp-formula id="e1"><label>(7)</label><mml:math><mml:mi>RSI</mml:mi><mml:mo>=</mml:mo><mml:mn>0.85</mml:mn></mml:math></disp-formula>
    </sec></body></article>"""
    text = jats_to_text(xml)
    assert "Load was 80% of 1RM." in text
    assert "Volume fell by 41% in the taper." in text
    assert "Intensity was 92.5% of the best lift." in text and text.count("92.5") == 1      # one representation
    assert "Only TeX: 70% here." in text
    assert "Ratio 1/2 of the total." in text and "12" not in text                        # a fraction is not "12"
    assert "RSI=0.85" in text and "(7)" not in text
    for junk in ("documentclass", "minimal", "eq1.gif", "$$"):
        assert junk not in text, junk
