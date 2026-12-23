#!/usr/bin/env python3
"""
Backfill the contextual prefix and section heading of stored chunks (RAGX-2, BUG-16).

`--contextualize` was opt-in, so whole sources were embedded without the
LLM-written context sentence (Everett's *Olympic Weightlifting*, the most-shown
source in session prompts, among them). It can't be fixed by re-ingesting:
the context call runs only for chunks the hash dedup would store, so a re-ingest
pays nothing and changes nothing. And every chunk lost its section heading
(BUG-16): the classifier moved it into metadata and the chunker never saw it.

This script works on the stored rows. Per source it rebuilds the document the
chunks came from, with its headings:

- EPUB: each document item, headings read from `h1`–`h4` tags and from the
  heading paragraph classes publishers use instead (`chapter-title`,
  `heading-a`, `head-1` …). The ingest extractor flattened both to plain text.
- TXT (the Europe PMC JATS renders): `#` heading lines.
- PDF: the text layer, joined as the ingest joins it. No OCR or OCR cache is
  read (no client is passed); a scan without a usable text layer falls back to
  its stored chunks. Headings are numbered single-line ones and the usual paper
  section names.
- Anything without a file (web articles): the source's own chunks in order, no
  headings.

Each chunk is located in that document by whitespace- and case-insensitive
probes (its middle, start, end). It takes the nearest heading above it as its
section, and the text around it (≤ WINDOW_CHARS, never crossing an EPUB item) as
the document the contextualizer reads. Then:

1. One light-model call per chunk writes the context sentence (the same prompt
   and cached document block as `--contextualize`). Resumable: each answer is
   appended to `sources/.backfill_context/contexts.partial.jsonl` as it lands
   (`--resume` skips them).
2. Each row gets `context_prefix`, `section` (and `chapter` where empty), a
   preamble with the `[Chapter | Section]` line, and a new embedding of the new
   `content`. `raw_content`, the hash and what the prompt shows are unchanged.

Usage (from oly-ingestion/):
    PYTHONUTF8=1 uv run python backfill_context.py --dry-run           # plan + cost estimate, no calls
    PYTHONUTF8=1 uv run python backfill_context.py --source-id 742 --limit 20
    PYTHONUTF8=1 uv run python backfill_context.py --resume            # everything, resuming
Then `eval.build_golden --extend` and `eval.run_eval` (docs/RETRIEVAL_EVAL.md).
"""

import argparse
import bisect
import logging
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from cli_mode import add_write_flags, print_mode
from config import Settings
from paths import INGESTION_DIR, SOURCES_DIR

from shared.constants import BACKFILL_CONTEXT_WINDOW_CHARS, EMBED_BATCH_SIZE

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

HERE = INGESTION_DIR
CHECKPOINT_OUT = SOURCES_DIR / ".backfill_context" / "contexts"
WINDOW_CHARS = BACKFILL_CONTEXT_WINDOW_CHARS
PROBE_CHARS = 80
SECTION_MAX = 300              # knowledge_chunks.section / chapter are VARCHAR(300)

# Paragraph classes publishers use for headings instead of <h*> tags (seen in the
# Everett and Israetel EPUBs); level 1 = chapter.
_CHAPTER_CLASS = re.compile(r"^chapter[-_]?title$", re.I)
_HEADING_CLASS = re.compile(r"^(heading|head)[-_]?(a|b|c|1|2|3)(\b|[-_])", re.I)
_PAPER_HEADINGS = {
    "abstract", "introduction", "background", "methods", "method", "materials and methods",
    "results", "discussion", "conclusion", "conclusions", "practical applications",
    "limitations", "summary", "recommendations", "future directions", "acknowledgments",
}
# "5.2 Methods", "2.2.1 The Effects …", "1. Introduction" — never a bare number,
# which is how table rows start ("61 NCAA Division …")
_NUMBERED_HEADING = re.compile(r"^\d{1,2}(?:(?:\.\d{1,2}){1,2}\.?|\.)\s+[A-Z][^\n]{2,100}$")


@dataclass
class Segment:
    """A stretch of a source under one heading."""
    unit: int                  # EPUB item / document index: windows never cross it
    chapter: str
    section: str
    text: str


@dataclass
class ChunkRow:
    id: int
    source_id: int
    content: str
    raw_content: str
    chapter: str
    section: str
    segment: int | None = None
    found_by: str = ""


@dataclass
class SourcePlan:
    source_id: int
    title: str
    author: str
    path: Path | None
    segments: list[Segment] = field(default_factory=list)
    chunks: list[ChunkRow] = field(default_factory=list)


# ── Document rebuilding ─────────────────────────────────────────────

def _clean(text: str) -> str:
    return " ".join(text.split())


def epub_segments(path: Path) -> list[Segment]:
    import warnings

    import ebooklib
    from bs4 import BeautifulSoup, NavigableString, XMLParsedAsHTMLWarning
    from ebooklib import epub

    warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)
    book = epub.read_epub(str(path))
    segments: list[Segment] = []
    unit = 0
    for item in book.get_items():
        if item.get_type() != ebooklib.ITEM_DOCUMENT:
            continue
        soup = BeautifulSoup(item.get_content(), "lxml")
        for tag in soup(["script", "style"]):
            tag.decompose()
        for tag in soup.find_all(["h1", "h2", "h3", "h4", "p"]):
            classes = tag.get("class") or []
            if tag.name in ("h1", "h2") or any(_CHAPTER_CLASS.match(c) for c in classes):
                level = 1
            elif tag.name in ("h3", "h4") or any(_HEADING_CLASS.match(c) for c in classes):
                level = 2
            else:
                continue
            title = _clean(tag.get_text(" "))
            if title and len(title) <= 150:
                tag.replace_with(NavigableString(f"\n\n\x00{level}{title}\n\n"))
        # the same block separators the ingest extractor inserts
        for tag in soup.find_all(["p", "li", "div", "blockquote", "table", "tr"]):
            tag.insert_after(NavigableString("\n\n"))
        for tag in soup.find_all(["br", "td", "th"]):
            tag.insert_after(NavigableString("\n"))
        text = soup.get_text(separator="")
        if not text.strip():
            continue
        chapter = section = ""
        # split on the heading markers; the text before the next marker is under this one
        for part in re.split(r"(\x00[12][^\n]*)", text):
            if part.startswith("\x00"):
                level, title = part[1], part[2:].strip()
                if level == "1":
                    chapter, section = title, ""
                else:
                    section = title
            elif part.strip():
                segments.append(Segment(unit, chapter, section, part))
        unit += 1
    return segments


def text_segments(text: str, *, markdown: bool) -> list[Segment]:
    segments: list[Segment] = []
    section = ""
    body: list[str] = []
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        is_heading = False
        if markdown and re.match(r"^#{1,3}\s+\S", stripped):
            title, is_heading = stripped.lstrip("#").strip(), True
        elif not markdown and stripped and (
                stripped.lower().rstrip(".:") in _PAPER_HEADINGS or _NUMBERED_HEADING.match(stripped)):
            title, is_heading = stripped, True
        if is_heading:
            if "".join(body).strip():
                segments.append(Segment(0, "", section, "".join(body)))
            body = [line]           # the heading stays in the text, as it did at ingest
            section = title
        else:
            body.append(line)
    if "".join(body).strip():
        segments.append(Segment(0, "", section, "".join(body)))
    return segments


def pdf_segments(path: Path, settings) -> list[Segment]:
    from extractors.pdf_extractor import PDFExtractor
    from pipeline import IngestionPipeline

    # no client: the text layer only — neither paid OCR nor the OCR cache
    pages = PDFExtractor(None, vision_model=settings.vision_model or settings.llm_model).extract(path)
    joined = IngestionPipeline._prepare_pdf_pages(pages)
    return text_segments(joined[0], markdown=False) if joined else []


def source_segments(path: Path | None, settings) -> list[Segment]:
    if path is None:
        return []
    if path.suffix == ".epub":
        return epub_segments(path)
    if path.suffix == ".pdf":
        return pdf_segments(path, settings)
    if path.suffix in (".txt", ".md"):
        return text_segments(path.read_text(encoding="utf-8"), markdown=True)
    return []


def resolve_path(recorded: str | None, title: str) -> Path | None:
    """The file the source was ingested from: the recorded path, else a file
    under sources/ whose name contains the title (several were renamed). A web
    source records its URL: it has no file, and its title must not match one."""
    if not recorded or recorded.startswith(("http://", "https://")):
        return None
    p = Path(recorded.replace("\\", "/"))
    p = p if p.is_absolute() else HERE / p
    if p.exists():
        return p
    key = _norm(title.split(":")[0])
    if len(key) < 12:
        return None
    for p in SOURCES_DIR.rglob("*"):
        if p.suffix in (".epub", ".pdf", ".txt") and key in _norm(p.stem):
            return p
    return None


# ── Locating chunks ─────────────────────────────────────────────────

def _norm(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


def locate_chunks(segments: list[Segment], chunks: list[ChunkRow]) -> None:
    """Set each chunk's segment from probes into the normalised document; an
    unmatched chunk inherits the previous chunk's segment (chunks are in order)."""
    if not segments:
        return
    parts, starts, pos = [], [], 0
    for seg in segments:
        n = _norm(seg.text)
        starts.append(pos)
        parts.append(n)
        pos += len(n) + 1
    doc = " ".join(parts)
    previous = None
    for chunk in chunks:
        raw = _norm(chunk.raw_content)
        mid = max(0, len(raw) // 2 - PROBE_CHARS // 2)
        for label, probe in (("middle", raw[mid:mid + PROBE_CHARS]), ("start", raw[:PROBE_CHARS]),
                             ("end", raw[-PROBE_CHARS:])):
            if len(probe) < 30:
                continue
            at = doc.find(probe)
            if at >= 0:
                chunk.segment = bisect.bisect_right(starts, at) - 1
                chunk.found_by = label
                break
        else:
            chunk.segment, chunk.found_by = previous, ("inherited" if previous is not None else "")
        previous = chunk.segment if chunk.segment is not None else previous


def window_for(segments: list[Segment], index: int) -> tuple[int, int]:
    """The segment range [lo, hi) around `index` within its unit, ≤ WINDOW_CHARS.
    Fixed per stretch (windows tile the unit), so the chunks of one window share
    one cached document block."""
    unit = segments[index].unit
    lo = index
    while lo > 0 and segments[lo - 1].unit == unit:
        lo -= 1
    start = lo
    while True:
        size, hi = 0, start
        while hi < len(segments) and segments[hi].unit == unit and (
                hi == start or size + len(segments[hi].text) <= WINDOW_CHARS):
            size += len(segments[hi].text)
            hi += 1
        if index < hi:
            return start, hi
        start = hi


def render_window(segments: list[Segment], lo: int, hi: int) -> str:
    out, chapter, section = [], None, None
    for seg in segments[lo:hi]:
        if seg.chapter and seg.chapter != chapter:
            out.append(f"# {seg.chapter}")
        if seg.section and seg.section != section:
            out.append(f"## {seg.section}")
        chapter, section = seg.chapter, seg.section
        out.append(seg.text.strip())
    return "\n\n".join(out)[: WINDOW_CHARS + 5_000]


def chunk_window(plan: SourcePlan, chunk: ChunkRow) -> tuple[str, str]:
    """(window key, document text) for one chunk."""
    if plan.segments and chunk.segment is not None:
        lo, hi = window_for(plan.segments, chunk.segment)
        return f"{plan.source_id}:{lo}-{hi}", render_window(plan.segments, lo, hi)
    # no file (web article) or not located: the source's own chunks, in order
    texts, size = [], 0
    for other in plan.chunks:
        if size + len(other.raw_content) > WINDOW_CHARS:
            break
        texts.append(other.raw_content)
        size += len(other.raw_content)
    return f"{plan.source_id}:chunks", "\n\n".join(texts)


# ── Rows ────────────────────────────────────────────────────────────

def new_content(chunk: ChunkRow, context: str, chapter: str, section: str) -> str:
    """Existing source line + `[Chapter | Section]` + context + body (the layout
    the chunker and `apply_context` produce)."""
    body = chunk.raw_content
    preamble = chunk.content[: len(chunk.content) - len(body)] if chunk.content.endswith(body) else ""
    source_line = next((ln for ln in preamble.splitlines() if ln.startswith("[Source")), "")
    parts = [f"Chapter: {chapter}"] if chapter else []
    if section and section.casefold() != chapter.casefold():
        parts.append(f"Section: {section}")
    lines = [ln for ln in (source_line, f"[{' | '.join(parts)}]" if parts else "") if ln]
    head = "\n".join(lines) + "\n\n" if lines else ""
    return f"{head}{context}\n\n{body}" if context else f"{head}{body}"


def load_plans(conn, source_id: int | None, limit: int, settings) -> list[SourcePlan]:
    cur = conn.cursor()
    sql = """
        SELECT k.id, k.source_id, k.content, k.raw_content, coalesce(k.chapter, ''), coalesce(k.section, ''),
               s.title, coalesce(s.author, ''),
               (SELECT r.file_path FROM ingestion_runs r WHERE r.source_id = s.id ORDER BY r.id DESC LIMIT 1)
          FROM knowledge_chunks k JOIN sources s ON s.id = k.source_id
         WHERE k.context_prefix IS NULL AND NOT k.quarantined
               {source}
         ORDER BY k.source_id, k.id
    """.format(source="AND k.source_id = %s" if source_id else "")
    cur.execute(sql, [source_id] if source_id else [])
    plans: dict[int, SourcePlan] = {}
    for cid, sid, content, raw, chapter, section, title, author, recorded in cur.fetchall():
        plan = plans.get(sid)
        if plan is None:
            plan = plans[sid] = SourcePlan(sid, title, author, resolve_path(recorded, title))
        plan.chunks.append(ChunkRow(cid, sid, content, raw, chapter, section))
    cur.close()
    out, taken = [], 0
    for plan in plans.values():
        if limit and taken >= limit:
            break
        if limit:
            plan.chunks = plan.chunks[: limit - taken]
        taken += len(plan.chunks)
        try:
            plan.segments = source_segments(plan.path, settings)
        except Exception as e:                       # noqa: BLE001 — fall back to the chunks themselves
            logger.warning(f"Source {plan.source_id}: could not read {plan.path} ({e}) — using its chunks")
            plan.segments = []
        locate_chunks(plan.segments, plan.chunks)
        out.append(plan)
    return out


def chunk_heading(plan: SourcePlan, chunk: ChunkRow) -> tuple[str, str]:
    """(chapter, section) for the row: what is stored wins over what was recovered."""
    seg = plan.segments[chunk.segment] if plan.segments and chunk.segment is not None else None
    chapter = chunk.chapter or (seg.chapter if seg else "")
    section = chunk.section or (seg.section if seg else "")
    return chapter[:SECTION_MAX], section[:SECTION_MAX]


def report(plans: list[SourcePlan], model: str) -> None:
    from processors.tokens import count_tokens

    from shared.llm import estimate_cost

    total_chunks = total_in = 0
    print(f"{'source':>6} {'chunks':>6} {'located':>7} {'headed':>6}  file / sample heading")
    for plan in plans:
        located = sum(1 for c in plan.chunks if c.segment is not None)
        headed = sum(1 for c in plan.chunks if any(chunk_heading(plan, c)))
        sample = next((" > ".join(h for h in chunk_heading(plan, c) if h) for c in plan.chunks
                       if any(chunk_heading(plan, c))), "")
        name = plan.path.name[:45] if plan.path else "(no file: its chunks)"
        print(f"{plan.source_id:>6} {len(plan.chunks):>6} {located:>7} {headed:>6}  {name} | {sample[:60]}")
        windows: dict[str, int] = {}
        for c in plan.chunks:
            key, doc = chunk_window(plan, c)
            if key not in windows:
                windows[key] = count_tokens(doc)
            total_in += windows[key] + count_tokens(c.raw_content) + 150
        total_chunks += len(plan.chunks)
    usd = estimate_cost(total_in, total_chunks * 60, model)
    print(f"\n{total_chunks} chunk(s) in {len(plans)} source(s); ≈{total_in / 1e6:.1f}M input tokens "
          f"uncached → ≈${usd:.2f} on {model} (the document block is cached across a window's chunks, "
          f"so the bill should be lower); plus the re-embed of these rows")


def run(args) -> None:
    from loaders.vector_loader import VectorLoader, cap_embedding_inputs
    from processors.chunker import Chunk
    from processors.contextualizer import contextualize

    from shared.checkpoint import Checkpoint
    from shared.llm import create_llm_client, light_model_for

    settings = Settings()
    model = light_model_for(settings, args.context_model)
    loader = VectorLoader(settings)
    plans = load_plans(loader.conn, args.source_id, args.limit, settings)
    loader.conn.rollback()
    if args.dry_run:
        report(plans, model)
        loader.close()
        return

    ckpt = Checkpoint(CHECKPOINT_OUT, resume=args.resume, signature={"model": model, "window": WINDOW_CHARS})
    client = create_llm_client(settings)
    for plan in plans:
        groups: dict[str, tuple[str, list[ChunkRow]]] = {}
        for c in plan.chunks:
            if str(c.id) in ckpt:
                continue
            key, doc = chunk_window(plan, c)
            groups.setdefault(key, (doc, []))[1].append(c)
        for doc, rows in groups.values():
            chunks = [Chunk(content=r.content, raw_content=r.raw_content, metadata={}, token_count=0)
                      for r in rows]
            contextualize(chunks, doc, plan.title, client, model)    # LLMRunStop propagates: resume later
            for r, ch in zip(rows, chunks, strict=True):
                if ch.metadata.get("context_prefix"):
                    ckpt.put(str(r.id), ch.metadata["context_prefix"])
        logger.info(f"Source {plan.source_id}: {sum(str(c.id) in ckpt for c in plan.chunks)}/"
                    f"{len(plan.chunks)} chunk(s) have a context")

    # write + re-embed every chunk that got a context
    todo = [(plan, c) for plan in plans for c in plan.chunks if str(c.id) in ckpt]
    cur = loader.conn.cursor()
    written = 0
    for i in range(0, len(todo), EMBED_BATCH_SIZE):
        batch = todo[i:i + EMBED_BATCH_SIZE]
        rows = []
        for plan, c in batch:
            chapter, section = chunk_heading(plan, c)
            context = str(ckpt.get(str(c.id)))
            rows.append((c, context, chapter, section, new_content(c, context, chapter, section)))
        vectors = loader._embed_batch(cap_embedding_inputs([r[4] for r in rows]))
        for (c, context, chapter, section, content), vec in zip(rows, vectors, strict=True):
            cur.execute(
                """UPDATE knowledge_chunks
                      SET content = %s, context_prefix = %s, chapter = NULLIF(%s, ''), section = NULLIF(%s, ''),
                          embedding = %s, embedding_model = %s, embedded_at = NOW()
                    WHERE id = %s AND context_prefix IS NULL""",
                (content, context, chapter, section, vec, settings.embedding_model, c.id),
            )
            written += cur.rowcount
        loader.conn.commit()
        logger.info(f"  {written}/{len(todo)} row(s) written and re-embedded")
    cur.close()
    loader.close()
    if written == len(todo) and not args.limit and not args.source_id:
        ckpt.finish()
    logger.info(f"Done: {written} row(s). Next: eval.build_golden --extend, then eval.run_eval")


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="Backfill context prefixes and section headings (RAGX-2, BUG-16)")
    parser.add_argument("--source-id", type=int, help="Only this source")
    parser.add_argument("--limit", type=int, default=0, help="Only the first N chunks (smoke test)")
    add_write_flags(parser, dry_run_help="Plan and cost estimate only — no calls, no writes")
    parser.add_argument("--resume", action="store_true", help="Keep the contexts a stopped run already paid for")
    parser.add_argument("--context-model", default=None, help="Override the light model")
    args = parser.parse_args(argv)
    print_mode(not args.dry_run, "knowledge_chunks content, context_prefix, headings and embeddings",
               how="--dry-run to preview")
    from shared import spend
    spend.track_cli()                    # COST-2: prints what the run paid at exit
    run(args)


if __name__ == "__main__":
    main()
