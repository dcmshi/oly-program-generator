# extractors/jats_extractor.py
"""
Europe PMC full-text XML (JATS) → plain text for the ingestion pipeline.

Open-access papers in PMC are served as JATS XML by
`https://www.ebi.ac.uk/europepmc/webservices/rest/<PMCID>/fullTextXML`, which
is cleaner than any PDF extraction (no columns, running heads or hyphenation)
and needs no publisher download. `jats_to_text` renders the body as markdown-
style headings (`#`, `##`, …) with `\\n\\n` between paragraphs — what the
classifier and chunker expect — renders each table as one block (caption line,
then one tab-separated line per row, so the chunker sees a table and numbers
stay attached to their row), keeps the text of formulas, and drops the
reference list, author notes and figures (their captions are kept). Tables and
figure captions kept in an article-level <floats-group> follow the body under
"## Tables and Figures".

    python -m extractors.jats_extractor PMC8582352 "sources/research/Travis 2021 - taper.txt"
"""

import re
import sys
from pathlib import Path
from xml.etree import ElementTree as ET

EUROPEPMC_FULLTEXT_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/{pmcid}/fullTextXML"
_DROP_TAGS = {"ref-list", "xref", "fn-group", "author-notes", "back", "graphic", "inline-graphic", "alternatives",
              "supplementary-material", "table-wrap-foot"}
# Rendered as their text (BUG-57): MDPI-style JATS puts plain numbers in them
# ("Load was <inline-formula>80%</inline-formula> of 1RM"), and dropping them
# left "Load was of 1RM." — a number the principle audit then called invented.
_FORMULA_TAGS = {"inline-formula", "disp-formula"}


class JatsFetchError(RuntimeError):
    """Europe PMC didn't return the full text (permanent: no such PMCID / not
    open access; transient: still failing after the retries)."""


def fetch_jats(pmcid: str, timeout: int = 120, attempts: int = 4) -> str:
    """The article's JATS XML through the polite fetcher (WEB-POLITE, CLEAN-6):
    robots.txt, per-host spacing, Retry-After, backoff on Europe PMC's 503s
    under load, and the page cache once `configure_web_fetching()` is on."""
    from web_fetch import _get_with_retry

    url = EUROPEPMC_FULLTEXT_URL.format(pmcid=pmcid)
    resp, permanent = _get_with_retry(url, timeout=timeout, attempts=attempts, cache=True)
    if resp is None:
        kind = "not available" if permanent else "still failing after retries"
        raise JatsFetchError(f"Europe PMC full text for {pmcid}: {kind} ({url})")
    return resp.text


# Block elements JATS allows inside a <p> / <list-item>. They are rendered as
# their own lines after the paragraph's text; inlining them glued a table's
# label and cells onto the sentence and then printed the table again (BUG-18).
_BLOCK_TAGS = {"table-wrap", "list", "fig"}


def _mathml(el: ET.Element) -> str:
    """MathML as linear text: tokens concatenated ("80%", "RSI=0.85"), with a
    fraction as a/b and a power as a^b so their digits don't run together."""
    kids = [_mathml(c) for c in el]
    if el.tag == "mfrac" and len(kids) == 2:
        return f"{kids[0]}/{kids[1]}"
    if el.tag == "msup" and len(kids) == 2:
        return f"{kids[0]}^{kids[1]}"
    if el.tag == "msub" and len(kids) == 2:
        return f"{kids[0]}_{kids[1]}"
    if el.tag in ("annotation", "annotation-xml"):          # a second encoding of the same formula
        return ""
    return (el.text or "").strip() + "".join(kids)


def _tex(source: str) -> str:
    """The formula out of a JATS <tex-math> LaTeX document: the body between
    \\begin{document} and \\end{document}, math delimiters and escapes removed."""
    m = re.search(r"\\begin\{document\}(.*?)\\end\{document\}", source, re.DOTALL)
    body = m.group(1) if m else source
    body = re.sub(r"\$+|\\[()\[\]]", "", body)
    body = re.sub(r"\\([%&#_{}$])", r"\1", body)
    return re.sub(r"\s+", " ", body).strip()


def _formula(el: ET.Element) -> str:
    """Text of an inline-formula / disp-formula. One representation only — the
    MathML when there is any, else the TeX, else the plain text — because
    <alternatives> carries the same formula two or three times. The equation
    label ("(1)") is left out."""
    math = el.find(".//math")
    if math is not None:
        return _mathml(math)
    tex = el.find(".//tex-math")
    if tex is not None:
        return _tex("".join(tex.itertext()))
    parts = [el.text or ""]
    for child in el:
        if child.tag not in _DROP_TAGS and child.tag != "label":
            parts.append("".join(child.itertext()))
        parts.append(child.tail or "")
    return re.sub(r"\s+", " ", "".join(parts)).strip()


def _text(el: ET.Element, skip_blocks: bool = False) -> str:
    """Inline text of an element, xrefs (citation markers) removed.
    skip_blocks leaves out nested tables / lists / figures (paragraphs and list
    items render those separately; a table cell keeps everything on its line)."""
    parts = [el.text or ""]
    for child in el:
        if child.tag in _FORMULA_TAGS:
            parts.append(_formula(child))
        elif child.tag not in _DROP_TAGS and not (skip_blocks and child.tag in _BLOCK_TAGS):
            parts.append(_text(child, skip_blocks))
        parts.append(child.tail or "")
    text = re.sub(r"[ \t\r\n]+", " ", "".join(parts))
    # citation markers were xrefs: "[1,2]" leaves "[,]" / "[]" / "[–]" behind
    text = re.sub(r"\s*[\[(][\s,;–-]*[\])]", "", text)
    text = re.sub(r"(\s*,)+(?=\s*[.;:)])", "", text)     # bare "1, 2." markers → " , ."
    text = re.sub(r"\s+([.,;:)])", r"\1", text)
    return text.strip()


def _table(tw: ET.Element) -> list[str]:
    """The table as ONE block: the caption line, then a tab-separated line per
    row, joined with single newlines. Rows emitted as separate paragraphs
    (BUG-57) never looked like a table to SemanticChunker._is_table, so the
    header wasn't repeated and rows were cut from it across chunks."""
    out = []
    label = tw.find("label")
    caption = tw.find("caption")
    head = " ".join(x for x in (_text(label) if label is not None else "", _text(caption) if caption is not None else "") if x)
    if head:
        out.append(head)
    for row in tw.iter("tr"):
        cells = [_text(c) for c in row if c.tag in ("td", "th")]
        if any(cells):
            out.append("\t".join(cells))
    return ["\n".join(out)] if out else []


def _blocks(el: ET.Element):
    """The block elements inside `el`, in document order, not descending into
    a block (its own renderer handles what it contains)."""
    for child in el:
        if child.tag in _BLOCK_TAGS:
            yield child
        elif child.tag not in _DROP_TAGS:
            yield from _blocks(child)


def _list(lst: ET.Element, out: list[str]) -> None:
    for item in lst.findall("list-item"):
        t = _text(item, skip_blocks=True)
        if t:
            out.append(f"- {t}")
        for block in _blocks(item):                # a nested list, or a table in an item
            _render_block(block, out)


def _render_block(block: ET.Element, out: list[str]) -> None:
    if block.tag == "table-wrap":
        out.extend(_table(block))
    elif block.tag == "list":
        _list(block, out)
    elif block.tag == "fig":
        cap = block.find("caption")
        if cap is not None and _text(cap):
            out.append(_text(cap))


def _walk(el: ET.Element, depth: int, out: list[str]) -> None:
    for child in el:
        tag = child.tag
        if tag in _DROP_TAGS:
            continue
        if tag == "sec":
            title = child.find("title")
            if title is not None and _text(title):
                out.append(f"{'#' * min(depth, 4)} {_text(title)}")
            _walk(child, depth + 1, out)
        elif tag == "title" and depth == 1:
            continue
        elif tag == "p":
            # a paragraph may embed a table, list or figure; render those after the text
            txt = _text(child, skip_blocks=True)
            if txt:
                out.append(txt)
            for block in _blocks(child):
                _render_block(block, out)
        elif tag in _BLOCK_TAGS:
            _render_block(child, out)
        elif tag in _FORMULA_TAGS:                   # a display formula between paragraphs
            txt = _formula(child)
            if txt:
                out.append(txt)
        elif tag in ("boxed-text", "disp-quote", "abstract", "body", "front", "article-meta"):
            _walk(child, depth, out)


def _float_keys(block: ET.Element) -> set[tuple[str, str]]:
    """What identifies a table / figure within an article: its id and its label."""
    label = block.find("label")
    keys = {("id", block.get("id") or ""), ("label", _text(label).rstrip(".:").lower() if label is not None else "")}
    return {k for k in keys if k[1]}


def _floats(root: ET.Element, body: ET.Element | None, out: list[str]) -> None:
    """Append the tables and figure captions of the article-level
    <floats-group>, in document order, under their own heading. Some publishers'
    files keep every table there and only cross-reference it from the body, so
    walking the body alone lost them all (Hornsby 2017: 9 tables). One the body
    also carries (same id or label) is not repeated."""
    seen: set[tuple[str, str]] = set()
    for el in body.iter() if body is not None else ():
        if el.tag in ("table-wrap", "fig"):
            seen |= _float_keys(el)
    blocks: list[str] = []
    for group in root.iter("floats-group"):
        for block in _blocks(group):
            keys = _float_keys(block)
            if block.tag not in ("table-wrap", "fig") or keys & seen:
                continue
            seen |= keys
            _render_block(block, blocks)
    if blocks:
        out.append("## Tables and Figures")
        out.extend(blocks)


def jats_to_text(xml: str) -> str:
    root = ET.fromstring(xml)
    for el in root.iter():                       # strip namespaces
        el.tag = el.tag.split("}", 1)[-1]
    out: list[str] = []
    meta = root.find(".//article-meta")
    if meta is not None:
        title = meta.find(".//article-title")
        if title is not None:
            out.append(f"# {_text(title)}")
        for abstract in meta.findall("abstract"):
            out.append("## Abstract")
            _walk(abstract, 3, out)
    body = root.find(".//body")
    if body is not None:
        _walk(body, 2, out)
    _floats(root, body, out)
    return "\n\n".join(out).strip() + "\n"


if __name__ == "__main__":
    from web_fetch import configure_web_fetching

    configure_web_fetching()
    pmcid, dest = sys.argv[1], Path(sys.argv[2])
    dest.write_text(jats_to_text(fetch_jats(pmcid)), encoding="utf-8")
    print(f"{pmcid} → {dest} ({dest.stat().st_size:,} bytes)")
