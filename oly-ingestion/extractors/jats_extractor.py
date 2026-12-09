# extractors/jats_extractor.py
"""
Europe PMC full-text XML (JATS) → plain text for the ingestion pipeline.

Open-access papers in PMC are served as JATS XML by
`https://www.ebi.ac.uk/europepmc/webservices/rest/<PMCID>/fullTextXML`, which
is cleaner than any PDF extraction (no columns, running heads or hyphenation)
and needs no publisher download. `jats_to_text` renders the body as markdown-
style headings (`#`, `##`, …) with `\\n\\n` between paragraphs — what the
classifier and chunker expect — keeps table cells tab-separated so numbers
stay attached to their row, and drops the reference list, author notes and
figures (their captions are kept).

    python -m extractors.jats_extractor PMC8582352 "sources/research/Travis 2021 - taper.txt"
"""

import re
import sys
from pathlib import Path
from xml.etree import ElementTree as ET

EUROPEPMC_FULLTEXT_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/{pmcid}/fullTextXML"
_DROP_TAGS = {"ref-list", "xref", "fn-group", "author-notes", "back", "graphic", "inline-graphic", "alternatives",
              "supplementary-material", "table-wrap-foot", "disp-formula", "inline-formula"}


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


def _text(el: ET.Element, skip_blocks: bool = False) -> str:
    """Inline text of an element, xrefs (citation markers) removed.
    skip_blocks leaves out nested tables / lists / figures (paragraphs and list
    items render those separately; a table cell keeps everything on its line)."""
    parts = [el.text or ""]
    for child in el:
        if child.tag not in _DROP_TAGS and not (skip_blocks and child.tag in _BLOCK_TAGS):
            parts.append(_text(child, skip_blocks))
        parts.append(child.tail or "")
    text = re.sub(r"[ \t\r\n]+", " ", "".join(parts))
    # citation markers were xrefs: "[1,2]" leaves "[,]" / "[]" / "[–]" behind
    text = re.sub(r"\s*[\[(][\s,;–-]*[\])]", "", text)
    text = re.sub(r"(\s*,)+(?=\s*[.;:)])", "", text)     # bare "1, 2." markers → " , ."
    text = re.sub(r"\s+([.,;:)])", r"\1", text)
    return text.strip()


def _table(tw: ET.Element) -> list[str]:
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
    return out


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
        elif tag in ("boxed-text", "disp-quote", "abstract", "body", "front", "article-meta"):
            _walk(child, depth, out)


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
    return "\n\n".join(out).strip() + "\n"


if __name__ == "__main__":
    from web_fetch import configure_web_fetching

    configure_web_fetching()
    pmcid, dest = sys.argv[1], Path(sys.argv[2])
    dest.write_text(jats_to_text(fetch_jats(pmcid)), encoding="utf-8")
    print(f"{pmcid} → {dest} ({dest.stat().st_size:,} bytes)")
