# ingest_web.py
"""
Ingest web articles into the pipeline.

Three sources are supported via --site:
  * catalyst (default) — Catalyst Athletics; crawls live category pages.
  * urls                — a curated list of article URLs on any site
                          (sources/url_lists/<name>.json, see load_url_list);
                          used for Stronger by Science, JTS / Max Aita and the
                          archived Pendlay beginner program (CORPUS.md rows 2,
                          5, 6). Generic WordPress-style extraction.
  * charniga            — Andrew "Bud" Charniga's Sportivny Press essays.
                          sportivnypress.com is defunct (domain no longer
                          resolves after his death in Jan 2025), so articles
                          are recovered from the Internet Archive Wayback
                          Machine. The essays were freely, publicly published
                          ("viewable without password"); this is HTML, so no
                          OCR is involved.

Both fetch each article, extract clean text, and ingest through the same
chunker/classifier/vector_loader stack as PDF/EPUB sources. Each article gets
its own source record (type='website').

Progress is tracked per-site in sources/{catalyst,charniga}_progress.json —
re-running skips already-ingested URLs. Chunk-level dedup (content_hash) also
prevents re-embedding identical content.

Usage:
    python ingest_web.py                        # all Catalyst priority categories
    python ingest_web.py --categories technique program_design
    python ingest_web.py --limit 20             # cap for testing
    python ingest_web.py --new-only             # only articles newer than the newest ingested
    python ingest_web.py --dry-run              # collect URLs, no ingestion
    python ingest_web.py --site charniga --dry-run   # enumerate Wayback URLs
    python ingest_web.py --site charniga             # ingest Charniga essays
    python ingest_web.py --site urls --url-file sources/url_lists/sbs.json
"""

import argparse
import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from bs4 import BeautifulSoup, Tag
from config import Settings
from extractors.html_extractor import block_text
from loaders.structured_loader import StructuredLoader
from loaders.vector_loader import VectorLoader
from paths import SOURCES_DIR
from processors.chunker import SemanticChunker
from processors.classifier import ContentClassifier
from processors.principle_extractor import PrincipleExtractor
from processors.progress import Progress
from processors.section_processor import (
    SectionProcessor,
    SectionTarget,
    mark_run_failed,
    new_section_stats,
    rollback_loaders,
    run_quarantine_pass,
)
from web_fetch import (  # noqa: F401 — re-exported: CLIs and tests use ingest_web.<name>
    BOT_UA_TOKEN,
    RETRY_AFTER_MAX_S,
    SESSION,
    WEB_CACHE_DIR,
    WEB_MIN_REQUEST_INTERVAL_S,
    _get_with_retry,
    configure_web_fetching,
    hold_requests,
)

from shared import spend
from shared.constants import (
    WEB_ALTERNATE_CAPTURES,
    WEB_ARTICLE_PAUSE_S,
    WEB_GENERIC_MIN_WORDS,
    WEB_LISTING_PAUSE_S,
    WEB_NEW_ONLY_MAX_INDEX_PAGES,
    WEB_PROGRESS_FLUSH_EVERY,
)
from shared.hashing import text_sha256
from shared.llm import LLMRunStop, light_model_for

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

BASE_URL = "https://www.catalystathletics.com"
PROGRESS_FILE = SOURCES_DIR / "catalyst_progress.json"
# --new-only: articles found but not ingested yet (BUG-61), same format
CATALYST_PENDING_FILE = SOURCES_DIR / "catalyst_pending.json"
_CATALYST_PAGE_SIZE = 10  # Catalyst article listings paginate by 10 (?start=)

# Categories selected for relevance — skipping Editorial, Mental/Emotional,
# Equipment, Interviews, and paywalled Training Programs
CATALYST_CATEGORIES: dict[str, dict[str, Any]] = {
    "technique": {
        "section": 17,
        "name": "Olympic Weightlifting Technique",
    },
    "program_design": {
        "section": 13,
        "name": "Weightlifting Program Design",
    },
    "training": {
        "section": 18,
        "name": "Olympic Weightlifting Training",
    },
    "competition": {
        "section": 14,
        "name": "Weightlifting Competition",
    },
    "general": {
        "section": 19,
        "name": "Olympic Weightlifting General",
    },
    "recovery": {
        "section": 10,
        "name": "Mobility, Prep, Recovery & Injury",
    },
    "general_training": {          # added 2026-10-19: technique-heavy (#2261 Better Snatch Overhead Stability)
        "section": 1,
        "name": "General Training",
    },
}

# ── Charniga / Sportivny Press (via Wayback Machine) ───────────
# sportivnypress.com went offline after Andrew Charniga's death (Jan 2025) —
# the domain no longer resolves. His articles were freely, publicly published,
# so they are recovered from the Internet Archive. This is HTML (no OCR).
CHARNIGA_DOMAIN = "sportivnypress.com"
CHARNIGA_PROGRESS_FILE = SOURCES_DIR / "charniga_progress.json"
# CDX enumerates every archived URL under the domain.
# https, not http — the plain-http endpoint failed live (503/timeout) where
# https succeeded on the first attempt (audit4-F1)
WAYBACK_CDX_URL = "https://web.archive.org/cdx/search/cdx"
# The `id_` suffix returns the RAW capture (no Wayback toolbar / JS injection),
# so the parsed HTML is byte-identical to what was originally served.
WAYBACK_RAW_FMT = "https://web.archive.org/web/{timestamp}id_/{original}"

# Sportivny Press ran on WordPress (URL patterns /YYYY/slug/, /category/…).
# WordPress renders the post body in .entry-content; the fallback chain covers
# theme variations.
# TODO (DB machine): confirm the real content class against one live snapshot
# before the full run — the exact theme class may differ. Fetch e.g.
#   http://web.archive.org/web/2020id_/https://www.sportivnypress.com/2016/russian-training-part-2/
# and inspect the container that wraps the article body.
CHARNIGA_CONTENT_SELECTORS: list[dict[str, Any]] = [
    {"name": "div", "class_": re.compile(r"entry[-_]content", re.I)},
    {"name": "div", "class_": re.compile(r"post[-_]content", re.I)},
    {"name": "article"},
]
# Non-article URLs to skip: WP plumbing, taxonomy/listing pages, feeds, assets,
# and anything carrying a query string (comment/reply links, ?p=id duplicates).
_CHARNIGA_SKIP = re.compile(
    r"/(category|tag|author|page|feed|wp-content|wp-admin|wp-includes|wp-json|comments)(/|$)|"
    r"\.(jpg|jpeg|png|gif|svg|css|js|pdf|xml|ico|zip|mp4)$|"
    r"\?",
    re.I,
)
# Positive article-shape requirement (ING-M2): WordPress permalinks here are
# /YYYY/slug/ (optionally /YYYY/MM/slug/). The skip list alone let the
# homepage, bare date archives (/2016/), static pages (/about/), and
# comment-page-N pagination through to be ingested as nav soup.
# (:\d+)? — CDX originals from HTTP-era crawls carry :80; the filter runs
# before urlkey dedup, so rejecting them dropped whole essays (audit2-M2).
# (?!\d+/?$) — a purely numeric final segment is a month archive (/2016/05/)
# or a WP ?p=ID shortlink (/2014/439/) that duplicates a canonical essay
# (audit2-M1, audit4-F7). Hyphenated numeric-looking slugs (/2017-review/)
# still pass.
_CHARNIGA_ARTICLE_RE = re.compile(
    r"^https?://(www\.)?sportivnypress\.com(:\d+)?/\d{4}(/\d{2})?/(?!\d+/?$)[^/]+/?$",
    re.I,
)


# ── URL collection ─────────────────────────────────────────────

def collect_category_urls(section_id: int, section_name: str) -> list[str]:
    """Paginate through a category page and return all article URLs."""
    urls = []
    start = 0
    # Catalyst paginates in steps of 10 (?start=0,10,20,…). Kept as a named
    # constant so the offset step is discoverable if the site ever changes it (I-L10).
    page_size = _CATALYST_PAGE_SIZE

    while True:
        page_url = (
            f"{BASE_URL}/articles/section/{section_id}/{section_name.replace(' ', '-')}/"
            f"?start={start}"
        )
        resp, _ = _get_with_retry(page_url, timeout=15)
        if resp is None:
            logger.warning(f"Failed to fetch category page {page_url}")
            break

        soup = BeautifulSoup(resp.text, "lxml")
        # Article links follow /article/{id}/{slug}/
        page_links = [
            _href(a) for a in soup.find_all("a", href=True)
            if re.search(r"/article/\d+/", _href(a))
        ]
        # Normalise to absolute URLs, deduplicate
        page_links = list(dict.fromkeys(
            link if link.startswith("http") else BASE_URL + link
            for link in page_links
        ))

        if not page_links:
            break

        urls.extend(page_links)
        logger.info(f"  {section_name} (start={start}): found {len(page_links)} links")

        # Next page exists if any link advances `start` past the current page —
        # matching any larger offset (not exactly start+page_size) so a change in
        # the site's step doesn't silently truncate crawling (I-L10).
        has_next = any(
            (m := re.search(r"[?&]start=(\d+)", _href(a))) and int(m.group(1)) > start
            for a in soup.find_all("a", href=True)
        )
        if not has_next:
            break

        start += page_size
        hold_requests(WEB_LISTING_PAUSE_S)

    return list(dict.fromkeys(urls))  # global dedupe


# ── New articles only (--new-only) ─────────────────────────────
# The section listings lag the site: a new article sits on the /articles/ index
# before it is filed under a section (#2273 on 2026-10-19 had an empty category
# in its <title> and was in no listing). --new-only walks that index newest
# first, stops at the first page holding nothing newer than the newest article
# already ingested, and keeps the candidates whose page category is a crawled
# section or not filed yet. Each candidate's page is fetched with cache=True,
# so the ingest that follows reads the same copy.
CATALYST_INDEX_URL = f"{BASE_URL}/articles/"
NEW_ONLY_MAX_INDEX_PAGES = WEB_NEW_ONLY_MAX_INDEX_PAGES
_ARTICLE_ID_RE = re.compile(r"/article/(\d+)/")
_CATALYST_TITLE_CATEGORY_RE = re.compile(r" - ((?:(?! - ).)*?)\s*-\s+Catalyst Athletics", re.S)


def is_catalyst_url(url: str) -> bool:
    """True for a page of BASE_URL's site, with or without `www.`."""
    host = (urlsplit(url).hostname or "").removeprefix("www.")
    return host == (urlsplit(BASE_URL).hostname or "").removeprefix("www.")


def _href(a: Tag) -> str:
    """An <a>'s href as a string (bs4 types attribute values as str | list | None)."""
    return str(a.get("href") or "")


def catalyst_article_id(url: str) -> int | None:
    m = _ARTICLE_ID_RE.search(url)
    return int(m.group(1)) if m else None


def catalyst_page_category(html: str) -> str | None:
    """The section name in a Catalyst article's <title> (`<Title> by <Author> -
    <Category> - Catalyst Athletics | …`): '' when the site hasn't filed the
    article yet, None when the title has another shape."""
    m = re.search(r"<title>(.*?)</title>", html, re.S | re.I)
    if not m:
        return None
    cat = _CATALYST_TITLE_CATEGORY_RE.search(m.group(1))
    return cat.group(1).strip() if cat else None


def collect_new_catalyst_urls(known_urls: set[str], category_names: set[str],
                              pending_file: Path | None = None) -> list[tuple[str, str]]:
    """(url, category) for index articles newer than every known one, in a
    crawled section or not yet filed.

    `pending_file` remembers the articles an earlier run found but did not
    ingest: once a newer one succeeded, "newer than every known one" never
    offered them again (BUG-61). They are candidates until they are in
    `known_urls`, whatever the index shows."""
    known_ids = {aid for u in known_urls if (aid := catalyst_article_id(u)) is not None}
    newest = max(known_ids, default=0)
    logger.info(f"Newest ingested Catalyst article: #{newest}")
    candidates: dict[int, str] = {
        aid: u for u in (load_progress(pending_file) if pending_file else ())
        if (aid := catalyst_article_id(u)) is not None and aid not in known_ids
    }
    if candidates:
        logger.info(f"Left over from earlier runs: {', '.join(f'#{aid}' for aid in sorted(candidates))}")
    previous: list[str] = []
    for page in range(NEW_ONLY_MAX_INDEX_PAGES):
        resp, _ = _get_with_retry(f"{CATALYST_INDEX_URL}?start={page * _CATALYST_PAGE_SIZE}", timeout=15)
        if resp is None:
            raise RuntimeError("Catalyst article index unavailable — nothing collected, re-run later")
        links = list(dict.fromkeys(
            href if href.startswith("http") else BASE_URL + href
            for href in (_href(a) for a in BeautifulSoup(resp.text, "lxml").find_all("a", href=True))
            if _ARTICLE_ID_RE.search(href)
        ))
        if not links or links == previous:        # the end, or an index that ignores ?start=
            break
        newer = [u for u in links if (catalyst_article_id(u) or 0) > newest]
        for u in newer:
            if (aid := catalyst_article_id(u)) is not None:
                candidates.setdefault(aid, u)
        if not newer:
            break
        previous = links

    selected = []
    still_pending: set[str] = set()
    crawled = {c["name"] for c in CATALYST_CATEGORIES.values()}
    for aid in sorted(candidates):
        url = candidates[aid]
        resp, permanent = _get_with_retry(url, timeout=15, cache=True)
        if resp is None:
            if permanent:
                logger.warning(f"#{aid} is gone ({url})")
            else:
                logger.warning(f"#{aid} unavailable this run — left for the next one ({url})")
                still_pending.add(url)
            continue
        category = catalyst_page_category(resp.text)
        # ours, even when this run's --categories leaves it out
        if category == "" or category in category_names or category in crawled:
            still_pending.add(url)
        if category == "":
            logger.info(f"#{aid} is not filed under a section yet — taking it ({url})")
            selected.append((url, "Uncategorised"))
        elif category in category_names:
            selected.append((url, category))
        else:
            logger.info(f"#{aid} skipped: category {category!r} is not crawled ({url})")
    if pending_file:
        save_progress(still_pending, pending_file)
    return selected


# ── Article header boilerplate (RAG-L11) ───────────────────────

_DATE_LINE_RE = re.compile(
    r"^(?:(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},\s+\d{4}"
    r"|\d{1,2}\s+(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{4})$"
)
_HEADER_NOISE = {"see related articles", "related articles", "share this article", "print this article",
                 "written by", "by"}


def strip_article_header(text: str, title: str = "", author: str = "") -> str:
    """Drop the page chrome that precedes an article body: the title and author
    lines (already captured as metadata), a date line, and "See Related
    Articles". Without this every Catalyst article's first chunk embedded
    `Podcasts with Greg Everett | Greg Everett | January 23, 2015 | See Related
    Articles | …` (RAG-L11). Only LEADING lines are considered; the first real
    paragraph ends the scan."""
    known = {t.strip().lower() for t in (title, author) if t and t.strip()}
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        ln = lines[i].strip()
        if not ln or ln.lower() in known or ln.lower() in _HEADER_NOISE or _DATE_LINE_RE.match(ln):
            i += 1
            continue
        break
    return chr(10).join(lines[i:]).strip()


# ── Article fetching & extraction ──────────────────────────────

def fetch_article(url: str) -> tuple[dict | None, bool]:
    """Fetch an article URL and return (article, permanent_skip).

    Same contract as fetch_charniga_snapshot: permanent_skip=True only for
    failures that can never succeed (404-class, no content element) — a
    transient network blip must leave the URL pending for the next run
    instead of permanently dropping the article from the corpus (audit2-L1).
    """
    resp, permanent = _get_with_retry(url, timeout=15, cache=True)
    if resp is None:
        return None, permanent

    soup = BeautifulSoup(resp.text, "lxml")

    # ── Catalyst-specific: article body is in the left column ──
    main = soup.find("div", class_="sub_page_main_area_half_container_left")

    # Remove sidebar/comments/related from the left container if present
    if main:
        for tag in main(["div"], class_=re.compile(r"seealso|comments|author_bio", re.I)):
            tag.decompose()

    # Fallback chain for non-Catalyst or future sites
    if main is None:
        for tag in soup(["nav", "header", "footer", "script", "style", "aside"]):
            tag.decompose()
        main = (
            soup.find("div", class_=re.compile(r"article[-_]?(content|body|text)", re.I))
            or soup.find("article")
            or soup.find("main")
            or soup.find(id=re.compile(r"content", re.I))
            or soup.body
        )

    # ── Title — first line of the article container, or <title> tag ──
    title = ""
    if main:
        first_line = main.get_text(separator="\n", strip=True).split("\n")[0].strip()
        if len(first_line) > 5:
            title = first_line
    if not title:
        title_tag = soup.find("title")
        if title_tag:
            # Strip " - Category - Catalyst Athletics" suffix
            title = re.sub(r"\s*[-|]\s*(.*?)\s*[-|]\s*Catalyst Athletics.*$", "", title_tag.get_text(strip=True))

    # ── Author — second non-empty line in the container, or default ──
    author = "Greg Everett"
    if main:
        lines = [ln.strip() for ln in main.get_text(separator="\n", strip=True).split("\n") if ln.strip()]
        # Author line is typically the second line (after title), before the date
        if len(lines) > 1:
            candidate = lines[1]
            # Plausible author: 2-4 words, no digits, not a date
            if re.match(r"^[A-Z][a-zA-Z\s\-\.]{3,40}$", candidate) and not re.search(r"\d", candidate):
                author = candidate

    if main is None:
        logger.warning(f"No content element found for {url}")
        return None, True

    # block_text inserts \n\n paragraph markers so the chunker can split within
    # long articles (mutates `main` — must run after the title/author reads above)
    text = strip_article_header(block_text(main), title, author)

    if len(text) < 200:
        logger.warning(f"Very short article ({len(text)} chars) at {url} — skipping")
        return None, True

    return {"title": title, "author": author, "text": text, "url": url}, False


# ── Curated URL lists (any site) ───────────────────────────────

URL_LIST_PROGRESS_FILE = SOURCES_DIR / "urls_progress.json"
URL_LIST_DIR = SOURCES_DIR / "url_lists"
GENERIC_MIN_WORDS = WEB_GENERIC_MIN_WORDS          # video / podcast landing pages carry a blurb + teaser cards only
_GENERIC_CONTAINERS = [".entry-content", "article", "main", "#content", "#primary"]
_GENERIC_DROP = re.compile(
    r"share|social|related|comment|sidebar|newsletter|subscribe|author-box|author_bio|cookie|"
    r"breadcrumb|pagination|post-nav|jp-relatedposts|sharedaddy|promo|advert|d-none|featured-article|sticky|"
    r"lasso|aawp|affiliate|toc_container|ez-toc",
    re.I,
)
_SITE_TITLE_SUFFIX_RE = re.compile(r"\s*[-|•–]\s*[^-|•–]{2,60}$")
_BYLINE_LINE_RE = re.compile(r"^(written\s+)?by:?$", re.I)
_INLINE_BYLINE_RE = re.compile(r"^(written\s+)?by:?\s+(?P<name>.+)$", re.I)
_NAME_LINE_RE = re.compile(r"^[A-Z][a-zA-Z\-.']+(\s+[A-Z][a-zA-Z\-.']+){1,3}$")
# Page chrome that follows an article body on WordPress themes; the text is
# cut at the first of these once past _TRAILER_MIN_FRACTION of its length.
_TRAILER_RE = re.compile(
    r"^(see more in\b|related (posts|articles)|you may also like|popular products|featured articles|"
    r"leave a (reply|comment)|manage consent|scroll to top|share this|about the author|read next|view all|"
    r"\d+ comments?|post navigation)",
    re.I,
)
_TRAILER_MIN_FRACTION = 0.5
_LEADING_CHROME = {"skip to content", "menu", "home"}
_CATEGORY_LINE_RE = re.compile(r"^[A-Z][\w &-]{1,30}(, [A-Z][\w &-]{1,30}){0,4}$")


def _strip_generic_chrome(text: str, title: str, author: str) -> tuple[str, str]:
    """Drop leading page chrome (skip links, a `by <Name>` byline — returned
    as the author when none was given) and the trailing related-posts /
    comments / consent block. Returns (text, author)."""
    lines = text.splitlines()
    known = {t.strip().lower() for t in (title, author) if t and t.strip()}
    i = 0
    while i < len(lines):
        ln = lines[i].strip()
        if not ln or ln.lower() in _LEADING_CHROME or ln.lower() in known or _DATE_LINE_RE.match(ln):
            i += 1
        elif (m := _INLINE_BYLINE_RE.match(ln)) and _NAME_LINE_RE.match(m.group("name")):   # "by Brandon Roberts"
            if not author:
                author = m.group("name")
            i += 1
        elif _BYLINE_LINE_RE.match(ln):
            j = i + 1
            while j < len(lines) and not lines[j].strip():
                j += 1
            if j < len(lines) and _NAME_LINE_RE.match(lines[j].strip()):
                if not author:
                    author = lines[j].strip()
                i = j + 1
                k = i
                while k < len(lines) and not lines[k].strip():
                    k += 1
                if k < len(lines) and _CATEGORY_LINE_RE.match(lines[k].strip()):   # "Articles, Programming"
                    i = k + 1
            else:
                i += 1
        else:
            break
    lines = lines[i:]
    total = sum(len(ln) for ln in lines)
    seen = 0
    for k, ln in enumerate(lines):
        if seen >= _TRAILER_MIN_FRACTION * total and _TRAILER_RE.match(ln.strip()):
            lines = lines[:k]
            break
        seen += len(ln)
    return "\n".join(lines), author


def load_url_list(path: Path) -> list[tuple[str, str]]:
    """`[(url, author)]` from a curated list file.

    Format: `{"author": "<default author>", "urls": ["https://…", {"url": "…",
    "author": "…"}, …]}` — an entry may override the author. Order is kept;
    duplicates are dropped.
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    default_author = data.get("author", "")
    out, seen = [], set()
    for entry in data["urls"]:
        url, author = (entry, default_author) if isinstance(entry, str) else (entry["url"], entry.get("author", default_author))
        if url not in seen:
            seen.add(url)
            out.append((url, author))
    return out


def fetch_generic_article(url: str, author: str = "", html: str | None = None) -> tuple[dict | None, bool]:
    """Fetch one article from an arbitrary (WordPress-style) site.

    Same (article, permanent_skip) contract as fetch_article. The body is the
    largest of the usual containers after navigation, widgets, share bars and
    comment blocks are removed; a page under GENERIC_MIN_WORDS (a video or
    podcast landing page) is a permanent skip.

    `html`, when given, is parsed instead of fetching `url` (which is then only
    the article's URL) — for callers that pre-process the page, e.g.
    `sources/url_lists/cissik_medvedyev.py` swapping table images for text.
    """
    if html is None:
        resp, permanent = _get_with_retry(url, timeout=30, cache=True)
        if resp is None:
            return None, permanent
        html = resp.text
    soup = BeautifulSoup(html, "lxml")

    title = ""
    h1 = soup.find("h1")
    if h1 and len(h1.get_text(strip=True)) > 5:
        title = re.sub(r"\s+", " ", h1.get_text(" ", strip=True))
    elif soup.title:
        title = _SITE_TITLE_SUFFIX_RE.sub("", soup.title.get_text(strip=True))
    if not author:
        meta = soup.find("meta", attrs={"name": "author"})
        byline = soup.find(None, {"rel": "author"}) or soup.find(class_=re.compile(r"author[-_]?name|byline", re.I))
        candidate = str(meta.get("content") or "").strip() if meta else (byline.get_text(" ", strip=True) if byline else "")
        candidate = re.sub(r"^(written\s+)?by\s+", "", candidate, flags=re.I)
        if re.match(r"^[A-Z][a-zA-Z\s\-.']{3,40}$", candidate):
            author = candidate

    for tag in soup(["nav", "header", "footer", "script", "style", "aside", "form", "iframe", "noscript", "svg"]):
        tag.decompose()
    # Pick the container first, then clean inside it — a body-level theme class
    # like `content-sidebar` must not take the whole page with it.
    candidates = [el for sel in _GENERIC_CONTAINERS for el in soup.select(sel)] + ([soup.body] if soup.body else [])
    if not candidates:
        logger.warning(f"No content element found for {url}")
        return None, True
    sizes = {id(el): len(el.get_text(" ", strip=True)) for el in candidates}
    main = max(candidates, key=lambda el: sizes[id(el)])
    for el in candidates:                      # prefer the tightest container that still holds the article
        if el is not main and sizes[id(el)] >= 0.8 * sizes[id(main)]:
            main = el
    main_len = len(main.get_text(" ", strip=True))
    paragraphs = main.find_all("p")
    body_anchor = max(paragraphs, key=lambda p: len(p.get_text(" ", strip=True))) if paragraphs else None
    for tag in main.find_all(True, class_=_GENERIC_DROP) + main.find_all(True, id=_GENERIC_DROP):
        # a theme wrapper (`content-sidebar-wrap`) matches too — never drop the
        # element holding the article's longest paragraph
        if tag.parent is not None and (body_anchor is None or body_anchor not in tag.descendants):
            tag.decompose()
    for ul in main.find_all(["ul", "ol"]):      # link-only lists are menus / related posts
        items = ul.find_all("li", recursive=False)
        if items and all(
            li.find("a") is not None
            and len(li.get_text(" ", strip=True)) <= sum(len(a.get_text(" ", strip=True)) for a in li.find_all("a")) + 3
            for li in items
        ):
            ul.decompose()
    for teaser in main.find_all("article"):     # nested teaser cards (related-post grids)
        if len(teaser.get_text(" ", strip=True)) < 0.05 * main_len:
            teaser.decompose()
    if (h1 := main.find("h1")) is not None:
        h1.decompose()       # the title is stored on the source, not in the text

    text, author = _strip_generic_chrome(block_text(main), title, author)
    text = strip_article_header(text, title, author)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    words = len(text.split())
    if words < GENERIC_MIN_WORDS:
        logger.warning(f"Only {words} words at {url} (video/landing page?) — skipping")
        return None, True
    return {"title": title, "author": author or "Unknown", "text": text, "url": url}, False


# ── Charniga / Sportivny Press (Wayback Machine) ───────────────

def collect_charniga_urls() -> list[tuple[str, str]]:
    """Enumerate archived sportivnypress.com article URLs via the Wayback CDX API.

    sportivnypress.com is defunct, so every article is fetched from its Internet
    Archive snapshot. Returns (original_url, timestamp) pairs — one per unique
    article (deduplicated by the CDX urlkey, so http/https/www/trailing-slash
    variants collapse — ING-M1), keeping the most recent HTTP-200 text/html
    capture from before the domain lapsed to a parking service (ING-M3). The
    timestamp is carried through to build the raw snapshot URL at fetch time.
    """
    params = {
        "url": f"{CHARNIGA_DOMAIN}/*",
        "output": "json",
        "fl": "urlkey,original,timestamp",
        # The domain died Jan 2025; parking pages answer 200 text/html for
        # every path after that, so cap captures at 2024 (ING-M3).
        "to": "20241231",
        # Multiple `filter` values are ANDed by CDX.
        "filter": ["statuscode:200", "mimetype:text/html"],
    }
    # Through the shared retry helper — a single transient CDX 503 used to
    # return 0 URLs, and a real run then reported "Nothing to ingest",
    # masquerading as success (audit4-F1).
    resp, _ = _get_with_retry(WAYBACK_CDX_URL, timeout=60, params=params)
    if resp is None:
        logger.error("Wayback CDX query failed after retries")
        return []
    try:
        rows = resp.json()
    except ValueError as e:
        logger.error(f"Wayback CDX returned unparseable JSON: {e}")
        return []

    # rows[0] is the header (["urlkey","original","timestamp"]); the rest are
    # captures, potentially many per URL across crawls.
    if not rows or len(rows) < 2:
        logger.warning(f"Wayback CDX returned no captures for {CHARNIGA_DOMAIN}")
        return []

    header, *data = rows
    latest: dict[str, tuple[str, str]] = {}  # urlkey → (original, timestamp)
    for row in data:
        urlkey, original, timestamp = row[0], row[1], row[2]
        if _CHARNIGA_SKIP.search(original):
            continue
        if not _CHARNIGA_ARTICLE_RE.match(original):
            continue
        # Keep the most recent capture per urlkey — SURT form, so scheme/www/
        # port/slash variants of one essay share a key (ING-M1). Timestamps are
        # YYYYMMDDhhmmss, so a lexicographic max is chronological.
        if urlkey not in latest or timestamp > latest[urlkey][1]:
            latest[urlkey] = (original, timestamp)

    pairs = sorted(latest.values())
    logger.info(f"CDX: {len(data)} captures → {len(pairs)} unique article URLs")
    return pairs


# The 41 URLs the 2026-09-16 run kept pending as "51-char snapshots" were
# Wayback captures of the site's bot-check interstitial ("One moment, please...
# Please wait while your request is being verified") — the archive had saved
# the challenge page, not the article (CHARNIGA-STUBS). Such a capture is
# recognisable by its text; the fix is to try the URL's earlier captures.
_BOT_CHECK_RE = re.compile(r"please wait while your request is being verified|one moment, please", re.I)
ALTERNATE_CAPTURES_TO_TRY = WEB_ALTERNATE_CAPTURES


def _is_bot_check(soup: BeautifulSoup) -> bool:
    return bool(_BOT_CHECK_RE.search(soup.get_text(" ", strip=True)[:400]))


def alternate_captures(original_url: str, before: str, limit: int = ALTERNATE_CAPTURES_TO_TRY) -> list[str] | None:
    """Earlier HTTP-200 text/html capture timestamps of one URL, newest first,
    strictly before `before`; [] when the CDX answered with none, None when the
    lookup failed (so the caller can tell "no other capture" from "couldn't ask",
    BUG-15)."""
    resp, _ = _get_with_retry(WAYBACK_CDX_URL, timeout=60, params={
        "url": original_url, "output": "json", "fl": "timestamp", "to": "20241231",
        "filter": ["statuscode:200", "mimetype:text/html"],
    })
    if resp is None:
        return None
    try:
        rows = resp.json()
    except ValueError:
        return None
    stamps = sorted({r[0] for r in rows[1:] if r and r[0] < before}, reverse=True)
    return stamps[:limit]


def fetch_charniga_snapshot(original_url: str, timestamp: str, *, try_alternates: bool = True) -> tuple[dict | None, bool]:
    """Fetch one archived Charniga article from the Wayback Machine and extract text.

    Returns (article, permanent_skip). When article is None, permanent_skip=True
    means the URL can never yield content (404, empty document, only bot-check
    captures) and may be persisted as processed; False means a transient failure
    or a suspiciously short extraction (Wayback hiccup, content-selector
    mismatch) — the URL must stay pending so a later run can retry it (ING-H1).
    A capture that is the site's bot-check page falls back to the URL's earlier
    captures (CHARNIGA-STUBS); the URL is reported permanent only when the CDX
    answered and every earlier capture failed permanently (the challenge page, a
    dead capture) — or there is none (captures are bounded at 2024, so that
    can't change). A failed CDX lookup or a transient failure on any alternate
    keeps it pending (BUG-15).
    """
    snapshot = WAYBACK_RAW_FMT.format(timestamp=timestamp, original=original_url)
    resp, permanent = _get_with_retry(snapshot, timeout=30, cache=True)
    if resp is None:
        return None, permanent
    if _is_bot_check(BeautifulSoup(resp.content, "lxml")):
        if not try_alternates:
            return None, True
        alternates = alternate_captures(original_url, timestamp)
        if alternates is None:
            logger.warning(f"Bot-check capture of {original_url} and the CDX lookup failed — leaving pending")
            return None, False
        any_transient = False
        for alt in alternates:
            article, permanent = fetch_charniga_snapshot(original_url, alt, try_alternates=False)
            if article is not None:
                logger.info(f"Bot-check capture at {timestamp} for {original_url} — used capture {alt} instead")
                return article, permanent
            any_transient = any_transient or not permanent
        if any_transient:
            logger.warning(f"Bot-check capture of {original_url}; an earlier capture failed transiently — leaving pending")
            return None, False
        logger.warning(f"Every capture of {original_url} is the bot-check page or unusable — marking permanent")
        return None, True

    # Bytes, not resp.text — requests defaults charset-less text/* to
    # ISO-8859-1, mojibake-ing UTF-8 quotes/dashes in old captures; BS4's
    # detection honors the meta charset (ING-M4).
    soup = BeautifulSoup(resp.content, "lxml")

    # ── Title — WordPress h1.entry-title, else <title> (strip site suffix) ──
    title = ""
    h1 = soup.find(["h1", "h2"], class_=re.compile(r"entry[-_]title|post[-_]title", re.I))
    if h1:
        title = h1.get_text(strip=True)
    if not title:
        title_tag = soup.find("title")
        if title_tag:
            # WP titles separate with hyphen, pipe, or en/em dash (&#8211; is
            # decoded to – by BS4) — strip all of them (ING-L1)
            title = re.sub(r"\s*[-|–—]\s*Sportivny Press.*$", "", title_tag.get_text(strip=True), flags=re.I)

    # ── Body — first matching content selector, then a generic fallback ──
    main = None
    for sel in CHARNIGA_CONTENT_SELECTORS:
        main = soup.find(**sel)
        if main:
            break
    if main is None:
        for tag in soup(["nav", "header", "footer", "script", "style", "aside"]):
            tag.decompose()
        main = soup.find("main") or soup.body

    if main is None:
        logger.warning(f"No content element found for {original_url}")
        return None, True

    # Strip share / related / comment / nav widgets inside the content container.
    for tag in main(["div", "section", "ul"], class_=re.compile(r"share|related|comment|nav|sidebar|meta", re.I)):
        tag.decompose()

    # block_text inserts \n\n paragraph markers so the chunker can split within
    # long articles (mutates `main` — must run after the title read above).
    text = strip_article_header(block_text(main), title)
    if len(text) < 200:
        # Could be a stub page, but could equally be a selector/theme mismatch
        # or a parking page — keep it pending rather than discarding forever.
        logger.warning(f"Very short article ({len(text)} chars) at {original_url} — skipping (kept pending)")
        return None, False

    # Author: Charniga was translator/publisher for the whole corpus. Individual
    # translations carry an original Russian byline (Roman, Medvedev, …); the
    # source record uses the curator here. TODO: parse a per-article byline
    # (.entry-meta / byline) to refine attribution if desired.
    return {"title": title or original_url, "author": "Andrew Charniga", "text": text, "url": original_url}, False


# ── Ingestion ──────────────────────────────────────────────────

@dataclass
class WebIngestContext:
    """What `ingest_article` needs besides the article: the loaders and
    extractors of one run, and its options (REFAC-24)."""
    settings: Settings
    structured_loader: StructuredLoader
    vector_loader: VectorLoader
    classifier: ContentClassifier
    principle_extractor: PrincipleExtractor
    contextualize: bool = False
    context_model: str | None = None      # None = settings.light_model
    quarantine: bool = False
    principle_audit: bool = False

    def config_snapshot(self) -> dict:
        """The settings that shaped a run, for `ingestion_runs.config_snapshot`,
        under the names pipeline.py uses for the same settings."""
        snapshot = {
            "embedding_model": self.settings.embedding_model,
            "llm_model": self.settings.llm_model,
            "validate_chunks": self.settings.validate_chunks,
            "classifier": self.classifier.classifier,
            "contextualize": self.contextualize,
            "quarantine": self.quarantine,
            "principle_audit": self.principle_audit,
        }
        if self.contextualize:
            snapshot["context_model"] = light_model_for(self.settings, self.context_model)
        return snapshot


def ingest_article(article: dict, context: WebIngestContext | Mapping[str, Any],
                   run_stats: dict) -> tuple[dict, bool]:
    """`_ingest_article` with a spend ledger open for the article (COST-2):
    its totals go into the run's stats as `spend`. A mapping of the context's
    fields works too (`sources/url_lists/cissik_medvedyev.py` passes one)."""
    ctx = context if isinstance(context, WebIngestContext) else WebIngestContext(**context)
    with spend.track() as ledger:
        return _ingest_article(article, ctx, run_stats, ledger)


def _ingest_article(article: dict, ctx: WebIngestContext, run_stats: dict,
                    ledger: spend.SpendLedger) -> tuple[dict, bool]:
    """Ingest a single article: classify, then route each section through the
    shared SectionProcessor (chunk → validate → embed, principle extraction).

    Returns (run_stats, success). success=False on a run-level failure so the
    caller can leave the URL out of the progress file and retry it next run
    (I-M4) — previously every attempt was marked ingested regardless.
    """
    sl, vl, settings = ctx.structured_loader, ctx.vector_loader, ctx.settings

    title = article["title"]
    author = article["author"]
    text = article["text"]
    url = article["url"]

    # Upsert source record (one per article)
    # url disambiguates same-titled pages under the constant curator author,
    # which UNIQUE(title, author) would otherwise merge into one source (ING-L1)
    source_id = sl.upsert_source(title=title, author=author, source_type="website", url=url)

    # Ingestion run tracking
    run_id = sl.create_run(
        source_id=source_id,
        file_path=url,
        file_hash=text_sha256(text),
        config_snapshot=ctx.config_snapshot(),
    )

    try:
        word_count = len(text.split())
        target = SectionTarget(
            source_id=source_id, title=title, author=author,
            chunker=SemanticChunker.for_web_article(word_count), run_id=run_id,
        )
        # Same per-section routing as pipeline.py (I-L11), with no structured
        # handler: web articles have no table/program/exercise loaders, so those
        # sections are chunked as prose rather than dropped (I-M2).
        processor = SectionProcessor(
            settings, vl, sl, ctx.principle_extractor,
            contextualize=ctx.contextualize,
            context_model=light_model_for(settings, ctx.context_model) if ctx.contextualize else None,
        )
        stats = new_section_stats()
        failed: list[dict] = []          # BUG-3: {index, title, error} per dropped section

        for i, section in enumerate(ctx.classifier.classify_sections(text, title)):
            try:
                processor.process(section, target, stats)
            except Exception as e:
                logger.error(f"Section error in '{title}': {e}")
                processor.rollback()
                failed.append({"index": i, "title": str(section.metadata.get("title", "") or ""),
                               "error": f"{type(e).__name__}: {e}"})
        stats["sections_failed"] = failed

        # PRIN-AUDIT per article, against the article text itself
        if ctx.principle_audit and stats["principles"]:
            from processors.principle_audit import run_audit_pass
            stats["principle_audit"] = run_audit_pass(source_id, settings, text)

        # Jev junk pass per article, as pipeline.py does per source (JEV-1a)
        if ctx.quarantine and stats["chunks_loaded"]:
            stats["chunks_quarantined_jev"] = run_quarantine_pass(source_id, settings)

        stats["spend"] = ledger.totals()
        if failed:
            # A dropped section used to leave the article `completed` and its URL
            # in the progress file, so the section was never retried (BUG-3). The
            # run is marked failed and the URL stays pending: the next run
            # re-ingests the article, and the sections already stored dedupe.
            run_stats["sections_failed"] = run_stats.get("sections_failed", 0) + len(failed)
            logger.error(f"  {len(failed)} section(s) of '{title}' failed — run #{run_id} marked failed, URL stays pending")
            sl.fail_run(run_id, error_message=f"{len(failed)} section(s) failed",
                        error_details={"sections_failed": failed, "result": stats})
            return run_stats, False

        sl.complete_run(run_id, stats)
        chunks_loaded = stats["chunks_loaded"]
        principles_count = stats["principles"]

        run_stats["articles_ingested"] += 1
        run_stats["chunks_total"] += chunks_loaded
        run_stats["principles_total"] += principles_count
        logger.info(
            f"  Ingested: '{title}' — {chunks_loaded} chunks, {principles_count} principles"
        )

    # LLMRunStop (flex declined, key expired, no credit) and KeyboardInterrupt are
    # BaseExceptions: they used to pass this handler and leave the run `started`
    # (REFAC-7). As in pipeline.ingest: roll back (fail_run raises on an aborted
    # transaction), mark the run failed, and let a run stop end the whole run.
    except (Exception, LLMRunStop, KeyboardInterrupt) as e:
        import traceback
        rollback_loaders(sl, vl)
        mark_run_failed(sl, run_id, e, {"traceback": traceback.format_exc(), "spend": ledger.totals()})
        logger.error(f"Failed to ingest '{title}': {e or type(e).__name__}")
        if not isinstance(e, Exception):
            raise
        return run_stats, False

    return run_stats, True


# ── Progress tracking ──────────────────────────────────────────

def load_progress(path: Path = PROGRESS_FILE) -> set[str]:
    from shared.jsonio import read_json
    return set(read_json(path, default=[]))


def save_progress(ingested_urls: set[str], path: Path = PROGRESS_FILE):
    from shared.jsonio import write_json_atomic
    write_json_atomic(path, sorted(ingested_urls), indent=2)     # a torn file made every later run fail (UTIL-2)


# ── Main ───────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Ingest web articles (Catalyst Athletics live, or Charniga via Wayback Machine)")
    parser.add_argument(
        "--site", choices=["catalyst", "charniga", "urls"], default="catalyst",
        help="Source: 'catalyst' (live crawl), 'charniga' (Wayback Machine; sportivnypress.com is defunct) "
             "or 'urls' (curated list, --url-file)",
    )
    parser.add_argument("--url-file", type=Path, default=None,
                        help="--site urls: JSON list file (sources/url_lists/<name>.json)")
    parser.add_argument(
        "--categories", nargs="+",
        choices=list(CATALYST_CATEGORIES.keys()),
        default=list(CATALYST_CATEGORIES.keys()),
        help="Catalyst categories to ingest (default: all; ignored for --site charniga)",
    )
    parser.add_argument("--new-only", action="store_true",
                        help="Catalyst: only articles newer than the newest one ingested, from the /articles/ "
                             "index (catches articles not yet filed under a section) — no section-listing walk")
    parser.add_argument("--limit", type=int, default=0,
                        help="Max articles to ingest (0 = no limit, useful for testing)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Collect URLs only, print count, don't ingest")
    parser.add_argument("--delay", type=float, default=WEB_ARTICLE_PAUSE_S,
                        help="Seconds after an article before the next live request, on top of the "
                             f"{WEB_MIN_REQUEST_INTERVAL_S:g} s per-host interval; a cached page is not "
                             "delayed (default: %(default)s)")
    parser.add_argument("--contextualize", action="store_true",
                        help="Write an LLM retrieval-context prefix into each chunk before embedding (RAG-M3)")
    parser.add_argument("--context-model", default=None,
                        help="Model for --contextualize (default: settings.light_model)")
    parser.add_argument("--no-principle-audit", action="store_true",
                        help="Keep principle numbers the article never states (skip the PRIN-AUDIT pass)")
    parser.add_argument("--no-quarantine", action="store_true",
                        help="Skip the per-article Jev junk pass (needs TYPESAFE_API_KEY; skipped with a warning without it)")
    parser.add_argument("--no-web-cache", action="store_true",
                        help="Fetch every article live instead of from sources/.web_cache (WEB-POLITE)")
    args = parser.parse_args()
    if args.new_only and args.site != "catalyst":
        parser.error("--new-only is Catalyst-only")
    configure_web_fetching(cache_dir=None if args.no_web_cache else WEB_CACHE_DIR)

    # ── Collect URLs (per-site) ──
    # all_urls: list of (url, meta) — meta is the Catalyst category name, or the
    # Wayback snapshot timestamp for Charniga (needed to build the snapshot URL).
    if args.site == "charniga":
        progress_file = CHARNIGA_PROGRESS_FILE
        logger.info("Collecting archived sportivnypress.com URLs from the Wayback Machine")
        all_urls: list[tuple[str, str]] = collect_charniga_urls()
    elif args.site == "urls":
        if args.url_file is None:
            parser.error("--site urls needs --url-file")
        progress_file = URL_LIST_PROGRESS_FILE
        all_urls = load_url_list(args.url_file)      # meta = author
        logger.info(f"Loaded {len(all_urls)} URLs from {args.url_file}")
    elif args.new_only:
        progress_file = PROGRESS_FILE
        all_urls = collect_new_catalyst_urls(
            load_progress(progress_file), {CATALYST_CATEGORIES[k]["name"] for k in args.categories},
            pending_file=CATALYST_PENDING_FILE)
        if not all_urls:
            logger.info("No new Catalyst articles.")
            return
    else:
        progress_file = PROGRESS_FILE
        all_urls = []  # (url, category_name)
        for key in args.categories:
            cat = CATALYST_CATEGORIES[key]
            logger.info(f"Collecting URLs for: {cat['name']}")
            urls = collect_category_urls(cat["section"], cat["name"])
            logger.info(f"  Found {len(urls)} articles in {cat['name']}")
            all_urls.extend((url, cat["name"]) for url in urls)

    logger.info(f"Total URLs collected: {len(all_urls)}")

    if not all_urls and not args.dry_run:
        # 0 collected URLs used to fall through to "Nothing to ingest. All URLs
        # already processed." — a transient CDX/site failure masquerading as a
        # completed run (audit4-F1). Fail loudly instead.
        logger.error(
            "URL collection returned nothing — likely a transient enumeration "
            "failure, not an empty corpus. Nothing was marked ingested; re-run later."
        )
        raise SystemExit(1)

    if args.dry_run:
        for url, meta in all_urls:
            print(f"[{meta}] {url}")
        print(f"\nTotal: {len(all_urls)} articles")
        return

    # ── Filter already-ingested ──
    ingested_urls = load_progress(progress_file)
    pending = [(url, meta) for url, meta in all_urls if url not in ingested_urls]
    logger.info(f"Pending (not yet ingested): {len(pending)} / {len(all_urls)}")

    if args.limit:
        pending = pending[:args.limit]
        logger.info(f"Capped to {len(pending)} articles (--limit {args.limit})")

    if not pending:
        logger.info("Nothing to ingest. All URLs already processed.")
        return

    # ── Set up the run ──
    settings = Settings()
    settings.ensure_working_dirs()
    ctx = WebIngestContext(
        settings=settings,
        structured_loader=StructuredLoader(settings),
        vector_loader=VectorLoader(settings),
        classifier=ContentClassifier(settings),
        principle_extractor=PrincipleExtractor(settings),
        contextualize=args.contextualize,
        context_model=args.context_model,
        quarantine=not args.no_quarantine,
        principle_audit=not args.no_principle_audit,
    )

    run_stats = {"articles_ingested": 0, "chunks_total": 0, "principles_total": 0}
    with spend.track() as ledger:                       # the whole run, for the summary (COST-2)
        _ingest_pending(args, pending, ctx, run_stats, ingested_urls, progress_file)

    # ── Summary ──
    print("\nWeb ingestion complete:")
    print(f"  Articles ingested: {run_stats['articles_ingested']}")
    print(f"  Chunks loaded:     {run_stats['chunks_total']}")
    print(f"  Principles:        {run_stats['principles_total']}")
    if run_stats.get("sections_failed"):
        print(f"  Sections failed:   {run_stats['sections_failed']} (those articles stay pending — re-run to retry)")
    print(ledger.summary())


def _ingest_pending(args, pending: list, ctx: WebIngestContext, run_stats: dict, ingested_urls: set[str],
                    progress_file: Path) -> None:
    """The ingest loop: fetch each pending URL, ingest it, record progress.

    The progress file is written on every way out (REFAC-7): a run stop
    (`LLMRunStop` — a 401 / 402 or a declined flex fallback — or Ctrl-C) passes
    the per-article handler on purpose, and without the `finally` it lost the
    up-to-9 ingested (paid) articles since the last flush."""
    try:
        _ingest_loop(args, pending, ctx, run_stats, ingested_urls, progress_file)
    finally:
        save_progress(ingested_urls, progress_file)


def _ingest_loop(args, pending: list, ctx: WebIngestContext, run_stats: dict, ingested_urls: set[str],
                 progress_file: Path) -> None:
    successes = 0
    progress = Progress(len(pending), logger, label="article")
    for i, (url, meta) in enumerate(pending, 1):
        if i > 1:
            hold_requests(args.delay)       # counted from the end of the previous article (REFAC-25)
        progress.tick(i, f"{meta}: {url} · ingested={run_stats['articles_ingested']} chunks={run_stats['chunks_total']}")

        # One bad article must not abort the whole run: parts of the ingest
        # (upsert_source, run creation) sit outside ingest_article's internal
        # try, and an escaped exception used to kill the loop with the DB
        # connection in a failed-transaction state (audit3-M1). The URL stays
        # pending for the next run.
        try:
            if args.site == "charniga":
                article, permanent_skip = fetch_charniga_snapshot(url, meta)  # meta = Wayback timestamp
            elif args.site == "urls":
                if is_catalyst_url(url):                                       # Catalyst has its own selectors
                    article, permanent_skip = fetch_article(url)
                    if article is not None and meta:
                        article["author"] = meta
                else:
                    article, permanent_skip = fetch_generic_article(url, meta)  # meta = author
            else:
                article, permanent_skip = fetch_article(url)

            if article is None:
                if permanent_skip:
                    ingested_urls.add(url)  # can never succeed — safe to mark as seen
                    save_progress(ingested_urls, progress_file)
                # transient failures stay OUT of the progress file so the next run
                # retries them instead of silently discarding corpus (ING-H1)
                continue

            run_stats, ok = ingest_article(article, ctx, run_stats)
        except Exception as e:
            logger.error(f"Unhandled error ingesting {url}: {e} — URL stays pending")
            rollback_loaders(ctx.structured_loader, ctx.vector_loader)
            continue

        if ok:
            ingested_urls.add(url)  # only mark successful ingests — failures retry next run
            successes += 1
            # Counted in SUCCESSES — keyed on the loop index, a crash could lose
            # more successful (paid) ingests than one flush interval (ING-L2)
            if successes % WEB_PROGRESS_FLUSH_EVERY == 0:
                save_progress(ingested_urls, progress_file)


if __name__ == "__main__":
    main()
