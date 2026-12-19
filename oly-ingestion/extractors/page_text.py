# extractors/page_text.py
"""
Page-level text cleanup for paginated sources (PDF text layer, vision OCR).

A PDF page is a rendering unit, not a logical one: sentences and paragraphs run
across page breaks, every page repeats a running head and a folio, and justified
text hyphenates words at line ends. Classifying and chunking page by page (the
pre-RAG-H1 behaviour) made chunk = page for every PyMuPDF source — 100% of their
chunks were single-paragraph, 33–72% of pages ended mid-sentence, and the running
heads were embedded as content.

Three pure helpers, applied by the pipeline in this order before classification:

    pages = strip_running_heads(pages)   # drop repeated heads/footers + page numbers
    doc   = join_pages(pages)            # one document; continuations re-joined
    # dehyphenate() is applied per block by the extractors, and again by join_pages
    # for words split across a page break.
"""

import math
import re
from collections import Counter

# Terminal punctuation: a page ending in one of these ends a sentence/paragraph.
_TERMINALS = (".", "!", "?", ":", ";", '"', "”", "’", ")", "]")

# A line that could be a page number: arabic, roman, or "Page N". Looking like
# one is not enough to be stripped — see `_folio_value` / `_sequenced_folios`.
_FOLIO_RE = re.compile(r"^\s*(?:(?P<arabic>\d{1,4})|(?P<roman>[ivxlcdm]{1,8})|page\s+(?P<page>\d{1,4}))\s*$",
                       re.IGNORECASE)
# A well-formed roman numeral ("mix" and "xii" are; "dim", "lid" and "civil" are not).
_ROMAN_RE = re.compile(r"^m{0,3}(cm|cd|d?c{0,3})(xc|xl|l?x{0,3})(ix|iv|v?i{0,3})$")
_ROMAN_DIGITS = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}

# A folio is believed when another page at most this many pages away carries the
# number the sequence predicts (pages between them may be unnumbered: chapter
# openers, plates, blank versos).
_FOLIO_SEQUENCE_WINDOW = 3

# Running heads are short; never treat a long recurring sentence as one.
_MAX_HEAD_CHARS = 80


def dehyphenate(text: str) -> str:
    """Re-join words hyphenated at a line break: ``hy-\\npertrophy`` → ``hypertrophy``.

    Only fires when the continuation starts with a lowercase letter, so a
    line-final hyphen before a capitalised word (``the Snatch-\\nBalance``) is kept.
    Compound words split at their own hyphen (``clean-\\nand-jerk``) are also
    joined, which is the accepted cost of the heuristic.
    """
    return re.sub(r"(\w)-\n(?=[a-z])", r"\1", text)


def _norm_edge(line: str) -> str:
    """Normalise an edge line for recurrence counting: collapse whitespace, lowercase."""
    return re.sub(r"\s+", " ", line.strip()).lower()


def _without_folio(line: str) -> str:
    """``83 Timing …`` / ``… Training 84`` → the head alone. Used only to match a
    combined head+folio line against a head that already recurs on its own —
    never for counting, or ``Week 3`` / ``Table 5`` edge lines would collapse to
    one recurring key and be stripped as running heads."""
    s = re.sub(r"^\d{1,4}\s+", "", line)
    return re.sub(r"\s+\d{1,4}$", "", s)


def _folio_value(line: str) -> tuple[str, int] | None:
    """(numbering, value) when the line could be a page number — ``("arabic", 83)``
    for ``83`` and ``Page 83``, ``("roman", 7)`` for ``vii`` — else None."""
    m = _FOLIO_RE.match(line)
    if not m:
        return None
    if m.group("roman"):
        roman = m.group("roman").lower()
        if not _ROMAN_RE.match(roman):
            return None
        digits = [_ROMAN_DIGITS[c] for c in roman]
        return "roman", sum(-d if d < nxt else d for d, nxt in zip(digits, [*digits[1:], 0], strict=True))
    return "arabic", int(m.group("arabic") or m.group("page"))


def _sequenced_folios(candidates: list[dict[str, tuple[str, int]]]) -> set[tuple[int, str]]:
    """The (page index, edge) folio candidates that fit a page sequence: a nearby
    page (within _FOLIO_SEQUENCE_WINDOW) has a candidate at the same edge, of
    the same numbering, whose value differs by exactly the distance between the pages — so any
    offset between the PDF index and the printed number works, and roman front
    matter and the arabic body are separate sequences. A lone number, or one
    that doesn't count up with its neighbours, is content (a table cell)."""
    accepted: set[tuple[int, str]] = set()
    for i, edges in enumerate(candidates):
        for edge, (kind, value) in edges.items():
            lo, hi = max(0, i - _FOLIO_SEQUENCE_WINDOW), min(len(candidates), i + _FOLIO_SEQUENCE_WINDOW + 1)
            if any(j != i and edge in candidates[j] and candidates[j][edge] == (kind, value + j - i)
                   for j in range(lo, hi)):
                accepted.add((i, edge))
    return accepted


def strip_running_heads(pages: list[str], min_share: float = 0.3, min_pages: int = 3) -> list[str]:
    """Remove running heads/footers and page numbers from the edges of each page.

    A line is a running head when its normalised form is the first or last
    non-blank line on at least ``max(min_pages, ceil(min_share * n_pages))`` pages
    (Zatsiorsky alternates the book title and the chapter title at the top of
    every page; Dan John puts ``Intervention`` there). Chapter titles that
    appear on only their own chapter's pages stay put.

    A folio (bare numeral / roman numeral / ``Page N``) is removed only when it
    is plausibly a page number: it is the outermost line of its edge (or sits
    right inside a running head) and counts up with the folio of a nearby page
    (`_sequenced_folios`), or it recurs like a running head. At most one folio
    goes per edge. PyMuPDF puts table cells on lines of their own, and the old
    rule — any two bare numbers at either edge of every page — deleted the reps
    and sets of a table that reached the page edge (BUG-60).
    """
    if not pages:
        return pages

    counts: Counter[str] = Counter()
    for page in pages:
        lines = [ln for ln in page.splitlines() if ln.strip()]
        if not lines:
            continue
        for edge in {_norm_edge(lines[0]), _norm_edge(lines[-1])}:
            if edge and len(edge) <= _MAX_HEAD_CHARS:
                counts[edge] += 1

    threshold = max(min_pages, math.ceil(min_share * len(pages)))
    recurring = {line for line, n in counts.items() if n >= threshold}

    def _is_head(line: str) -> bool:
        norm = _norm_edge(line)
        return norm in recurring or _without_folio(norm) in recurring

    def _edge_folio(lines: list[str]) -> tuple[str, int] | None:
        """The folio candidate of an edge (`lines` runs from the edge inward):
        the outermost line, or the one right inside a running head."""
        for depth, line in enumerate(lines[:2]):
            value = _folio_value(line)
            if value is not None and not _is_head(line):
                return value
            if depth == 0 and not _is_head(line):
                break
        return None

    candidates: list[dict[str, tuple[str, int]]] = []
    for page in pages:
        lines = [ln for ln in page.splitlines() if ln.strip()]
        found = {"top": _edge_folio(lines), "bottom": _edge_folio(lines[::-1])}
        candidates.append({edge: value for edge, value in found.items() if value is not None})
    sequenced = _sequenced_folios(candidates)

    def _strip_edge(lines: list[str], page_idx: int, edge: str) -> None:
        """Drop up to two lines from one edge: a running head, and one folio."""
        folio_taken = False
        for _ in range(2):
            order = range(len(lines)) if edge == "top" else range(len(lines) - 1, -1, -1)
            idx = next((i for i in order if lines[i].strip()), None)
            if idx is None:
                return
            if _is_head(lines[idx]):
                del lines[idx]
            elif not folio_taken and (page_idx, edge) in sequenced and _folio_value(lines[idx]) is not None:
                folio_taken = True
                del lines[idx]
            else:
                return

    cleaned: list[str] = []
    for page_idx, page in enumerate(pages):
        lines = page.splitlines()
        _strip_edge(lines, page_idx, "top")
        _strip_edge(lines, page_idx, "bottom")
        cleaned.append("\n".join(lines).strip())
    return cleaned


def join_pages(pages: list[str]) -> str:
    """Join page texts into one document, re-attaching text that runs across a break.

    - previous page ends with a hyphen and the next starts lowercase → the word
      is re-joined (``accumu-`` | ``lation``);
    - previous page ends without terminal punctuation and the next starts
      lowercase, or the previous ends with a comma → the sentence continues,
      joined with a space;
    - otherwise the pages are separated by a paragraph break (``\\n\\n``).

    The result is what the classifier and chunker see for a PDF: paragraphs are
    real, chunk boundaries fall on paragraph edges, and no chunk is a page.
    """
    out: list[str] = []
    for page in pages:
        page = page.strip()
        if not page:
            continue
        if not out:
            out.append(page)
            continue
        prev = out[-1]
        starts_lower = page[:1].islower()
        if prev.endswith("-") and starts_lower:
            out[-1] = prev[:-1] + page
        elif not prev.endswith(_TERMINALS) and (starts_lower or prev.endswith(",")):
            out[-1] = prev + " " + page
        else:
            out.append(page)
    return "\n\n".join(out)
