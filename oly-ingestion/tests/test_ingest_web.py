# tests/test_ingest_web.py
"""
No-key unit tests for ingest_web.ingest_article's success-flag contract (I-M4):
a run-level failure must return success=False so the caller can leave the URL
out of the progress file and retry it next run.

Run: PYTHONUTF8=1 uv run pytest tests/test_ingest_web.py
"""

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent.parent))

import web_fetch
from ingest_web import ingest_article

_ARTICLE = {"title": "T", "author": "A", "text": "some article text", "url": "http://x/article/1/"}


def _components(classify_raises=False):
    sl = MagicMock()
    sl.upsert_source.return_value = 1
    sl.create_run.return_value = 7
    vl = MagicMock()
    vl.load_chunks.return_value = 1
    vl.last_skipped_count = 0
    classifier = MagicMock()
    if classify_raises:
        classifier.classify_sections.side_effect = RuntimeError("boom")
    else:
        classifier.classify_sections.return_value = []  # no sections → clean run
    settings = MagicMock()
    settings.embedding_model = "m"
    settings.llm_model = "l"
    return {
        "structured_loader": sl,
        "vector_loader": vl,
        "classifier": classifier,
        "principle_extractor": MagicMock(),
        "settings": settings,
    }


def _context(**options):
    from ingest_web import WebIngestContext
    return WebIngestContext(**_components(), **options)


def _stats():
    return {"articles_ingested": 0, "chunks_total": 0, "principles_total": 0}


def test_run_records_the_settings_that_shaped_it():
    """REFAC-24: config_snapshot held the two model ids only. A mapping of the
    same fields (the cissik script) records the same thing."""
    from ingest_web import WebIngestContext

    comps = {**_components(), "contextualize": False, "context_model": None, "quarantine": False}
    comps["settings"].validate_chunks = True
    comps["classifier"].classifier = "heuristic"
    for context in (comps, WebIngestContext(**comps)):
        assert ingest_article(_ARTICLE, context, _stats())[1] is True
        assert comps["structured_loader"].create_run.call_args.kwargs["config_snapshot"] == {
            "embedding_model": "m", "llm_model": "l", "validate_chunks": True, "classifier": "heuristic",
            "contextualize": False, "quarantine": False, "principle_audit": False}
    snapshot = WebIngestContext(**{**comps, "contextualize": True, "context_model": "claude-haiku-4-5"}).config_snapshot()
    assert snapshot["contextualize"] is True and snapshot["context_model"] == "claude-haiku-4-5"


def test_is_catalyst_url_matches_the_host_only():
    from ingest_web import is_catalyst_url

    assert is_catalyst_url("https://www.catalystathletics.com/article/1/A/")
    assert is_catalyst_url("http://catalystathletics.com/article/1/A/")
    assert not is_catalyst_url("https://example.com/?from=catalystathletics.com")
    assert not is_catalyst_url("https://notcatalystathletics.com/article/1/")


def _run_loop_on_a_clock(monkeypatch, tmp_path, *, delay, ingest_s, cached=()):
    """Drive _ingest_loop over four pages of one host through the real fetcher
    on a fake clock; returns the times its page requests were sent."""
    from types import SimpleNamespace

    import ingest_web

    clock = {"t": 1000.0}
    sent: list[float] = []

    def get(url, **kw):
        if url.endswith("/robots.txt"):
            return _mk_resp(status=404)
        sent.append(clock["t"])
        return _mk_resp(text="<p>page</p>")

    def fetch(url):
        resp, permanent = web_fetch._get_with_retry(url, cache=True)
        return {**_ARTICLE, "url": url, "text": resp.text}, permanent

    def ingest(article, ctx, stats):
        clock["t"] += ingest_s
        return stats, True

    monkeypatch.setattr(web_fetch.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(web_fetch.time, "sleep", lambda s: clock.update(t=clock["t"] + s))
    monkeypatch.setattr(web_fetch.SESSION, "get", get)
    monkeypatch.setattr(ingest_web, "fetch_article", fetch)
    monkeypatch.setattr(ingest_web, "ingest_article", ingest)
    pending = [(f"https://a.test/article/{n}/", "cat") for n in range(4)]
    args = SimpleNamespace(site="catalyst", delay=delay)
    try:
        web_fetch.configure_web_fetching(cache_dir=tmp_path / "cache")
        for n in cached:
            fetch(pending[n][0])
        sent.clear()
        web_fetch.configure_web_fetching(cache_dir=tmp_path / "cache")          # a new run, same cache
        started = clock["t"]
        ingest_web._ingest_loop(args, pending, _context(), _stats(), set(), tmp_path / "progress.json")
    finally:
        web_fetch._policy = web_fetch._WebPolicy()
    return sent, clock["t"] - started


def test_live_requests_keep_the_spacing_they_had_with_two_sleeps(monkeypatch, tmp_path):
    """REFAC-25 / WEB-POLITE: one throttle, and never faster than before: a
    request waits for the 3 s interval and for `--delay` after the previous
    article ends, whichever is later."""
    def gaps(name, **kw):
        sent, _elapsed = _run_loop_on_a_clock(monkeypatch, tmp_path / name, **kw)
        return [round(b - a, 3) for a, b in zip(sent, sent[1:], strict=False)]

    assert gaps("quick", delay=1.0, ingest_s=0.5) == [3.0, 3.0, 3.0]
    assert gaps("slow", delay=1.0, ingest_s=5.0) == [6.0, 6.0, 6.0]       # interval alone would allow 5.0
    assert gaps("asked", delay=10.0, ingest_s=0.5) == [10.5, 10.5, 10.5]


def test_cached_pages_are_not_delayed(monkeypatch, tmp_path):
    sent, elapsed = _run_loop_on_a_clock(monkeypatch, tmp_path, delay=1.0, ingest_s=0.0, cached=range(4))
    assert sent == [] and elapsed == 0


def test_ingest_article_success_returns_true():
    comps = _components()
    _, ok = ingest_article(_ARTICLE, comps, _stats())
    assert ok is True
    comps["structured_loader"].complete_run.assert_called_once()


def test_ingest_article_failure_returns_false():
    comps = _components(classify_raises=True)
    _, ok = ingest_article(_ARTICLE, comps, _stats())
    assert ok is False
    comps["structured_loader"].fail_run.assert_called_once()


def test_table_section_chunked_not_dropped():
    """I-M2: a TABLE section in a web article is chunked as prose (there's no
    structured loader in the web path) instead of being silently dropped."""
    from processors.classifier import ClassifiedSection, ContentType
    comps = _components()
    comps["classifier"].classify_sections.return_value = [
        ClassifiedSection(
            content="Week 1: Snatch 70% x 3, Clean 75% x 2. Table content here.",
            content_type=ContentType.TABLE,
            metadata={},
        )
    ]
    _, ok = ingest_article(_ARTICLE, comps, _stats())
    assert ok is True
    comps["vector_loader"].load_chunks.assert_called()  # not dropped


# ── ING-H1: transient Wayback failures must not be marked ingested ────────────

def _mk_resp(status=200, text="", raise_http=False):
    import requests
    resp = MagicMock()
    resp.status_code = status
    resp.text = text
    resp.content = text.encode("utf-8")
    resp.encoding = "utf-8"
    if raise_http:
        resp.raise_for_status.side_effect = requests.HTTPError(response=resp)
    else:
        resp.raise_for_status.return_value = None
    return resp


def test_charniga_connection_error_is_transient_and_retried():
    import ingest_web
    import requests
    from ingest_web import fetch_charniga_snapshot

    with patch.object(ingest_web.SESSION, "get", side_effect=requests.ConnectionError("boom")) as mock_get, \
         patch("time.sleep"):
        article, permanent = fetch_charniga_snapshot("http://sportivnypress.com/2016/x/", "20200101000000")
    assert article is None
    assert permanent is False, "connection errors are transient — URL must stay pending"
    assert mock_get.call_count == 3, f"expected 3 attempts, got {mock_get.call_count}"


def test_charniga_404_is_permanent_no_retry():
    import ingest_web
    from ingest_web import fetch_charniga_snapshot

    with patch.object(ingest_web.SESSION, "get", return_value=_mk_resp(status=404, raise_http=True)) as mock_get, \
         patch("time.sleep"):
        article, permanent = fetch_charniga_snapshot("http://sportivnypress.com/2016/x/", "20200101000000")
    assert article is None
    assert permanent is True, "a 404 capture can never succeed — safe to persist"
    assert mock_get.call_count == 1, "no retry for permanent failures"


def test_charniga_429_retries_then_transient():
    import ingest_web
    from ingest_web import fetch_charniga_snapshot

    with patch.object(ingest_web.SESSION, "get", return_value=_mk_resp(status=429, raise_http=True)) as mock_get, \
         patch("time.sleep"):
        article, permanent = fetch_charniga_snapshot("http://sportivnypress.com/2016/x/", "20200101000000")
    assert article is None and permanent is False
    assert mock_get.call_count == 3


def test_charniga_short_content_is_transient():
    """<200 chars usually means the content selector missed (theme mismatch) or
    a parking page — must NOT be permanently marked ingested."""
    import ingest_web
    from ingest_web import fetch_charniga_snapshot

    html = "<html><body><div class='entry-content'><p>too short</p></div></body></html>"
    with patch.object(ingest_web.SESSION, "get", return_value=_mk_resp(text=html)):
        article, permanent = fetch_charniga_snapshot("http://sportivnypress.com/2016/x/", "20200101000000")
    assert article is None and permanent is False


def test_charniga_good_article_parses():
    import ingest_web
    from ingest_web import fetch_charniga_snapshot

    body = "<p>" + "Soviet weightlifting methodology. " * 20 + "</p>"
    html = (
        "<html><head><title>Essay – Sportivny Press</title></head><body>"
        "<h1 class='entry-title'>Essay</h1>"
        f"<div class='entry-content'>{body}</div></body></html>"
    )
    with patch.object(ingest_web.SESSION, "get", return_value=_mk_resp(text=html)):
        article, permanent = fetch_charniga_snapshot("http://sportivnypress.com/2016/x/", "20200101000000")
    assert article is not None
    assert article["title"] == "Essay"
    assert len(article["text"]) >= 200


# ── ING-M1/M2/M3: CDX enumeration — urlkey dedup, article shape, pre-2025 cap ─

def test_cdx_dedupes_variants_and_caps_pre2025():
    import ingest_web
    from ingest_web import collect_charniga_urls

    rows = [
        ["urlkey", "original", "timestamp"],
        ["com,sportivnypress)/2016/essay", "http://sportivnypress.com/2016/essay/", "20200101000000"],
        ["com,sportivnypress)/2016/essay", "https://www.sportivnypress.com/2016/essay/", "20210101000000"],
        ["com,sportivnypress)/2016/other", "https://sportivnypress.com/2016/other/", "20200601000000"],
    ]
    resp = MagicMock()
    resp.json.return_value = rows
    resp.raise_for_status.return_value = None
    with patch.object(ingest_web.SESSION, "get", return_value=resp) as mock_get:
        pairs = collect_charniga_urls()
    assert len(pairs) == 2, f"scheme/www variants must collapse via urlkey (ING-M1): {pairs}"
    assert ("https://www.sportivnypress.com/2016/essay/", "20210101000000") in pairs, pairs
    params = mock_get.call_args.kwargs["params"]
    assert "urlkey" in params["fl"], "dedup must key on the CDX urlkey (SURT)"
    assert params.get("to") == "20241231", "cap captures before the 2025 domain lapse (ING-M3)"


def test_cdx_requires_article_shaped_urls():
    import ingest_web
    from ingest_web import collect_charniga_urls

    def row(orig, ts="20200101000000"):
        return ["key_" + orig, orig, ts]

    rows = [
        ["urlkey", "original", "timestamp"],
        row("https://sportivnypress.com/"),                            # homepage
        row("https://sportivnypress.com/2016/"),                       # bare date archive
        row("https://sportivnypress.com/about/"),                      # static WP page
        row("https://sportivnypress.com/2016/essay/comment-page-2/"),  # comment pagination
        row("https://sportivnypress.com/2016/essay/"),                 # real article
    ]
    resp = MagicMock()
    resp.json.return_value = rows
    resp.raise_for_status.return_value = None
    with patch.object(ingest_web.SESSION, "get", return_value=resp):
        pairs = collect_charniga_urls()
    assert pairs == [("https://sportivnypress.com/2016/essay/", "20200101000000")], \
        f"only /YYYY/slug/ article URLs should survive (ING-M2): {pairs}"


# ── ING-M4: captures without a charset header must not mojibake ───────────────

def test_charniga_utf8_without_charset_header_no_mojibake():
    import ingest_web
    from ingest_web import fetch_charniga_snapshot

    body = "<p>" + "Restoration — the Soviet method. " * 15 + "</p>"
    html = (
        '<html><head><meta charset="utf-8"><title>E</title></head><body>'
        f"<div class='entry-content'>{body}</div></body></html>"
    )
    resp = MagicMock()
    resp.status_code = 200
    resp.content = html.encode("utf-8")
    # requests defaults text/* without charset to ISO-8859-1 → mojibake in .text
    resp.text = html.encode("utf-8").decode("iso-8859-1")
    resp.raise_for_status.return_value = None
    with patch.object(ingest_web.SESSION, "get", return_value=resp):
        article, _ = fetch_charniga_snapshot("http://sportivnypress.com/2016/x/", "20200101000000")
    assert article is not None
    assert "—" in article["text"], "em-dash lost"
    assert "â€”" not in article["text"], "mojibake reached the chunker (ING-M4)"


# ── audit2 M1/M2: article-shape regex edge cases ──────────────────────────────

def test_article_regex_rejects_month_archives():
    """audit2-M1: WP month archives (/YYYY/MM/) are listing pages, not articles."""
    from ingest_web import _CHARNIGA_ARTICLE_RE
    assert not _CHARNIGA_ARTICLE_RE.match("http://sportivnypress.com/2016/05/")
    assert not _CHARNIGA_ARTICLE_RE.match("https://www.sportivnypress.com/2016/05")
    assert not _CHARNIGA_ARTICLE_RE.match("http://sportivnypress.com/2016/")
    # real permalinks still pass
    assert _CHARNIGA_ARTICLE_RE.match("http://sportivnypress.com/2016/russian-training/")
    assert _CHARNIGA_ARTICLE_RE.match("https://www.sportivnypress.com/2016/05/essay-name/")


def test_article_regex_accepts_port_qualified_originals():
    """audit2-M2: CDX originals from HTTP-era crawls carry :80 — the filter runs
    BEFORE urlkey dedup, so rejecting them silently drops whole essays."""
    from ingest_web import _CHARNIGA_ARTICLE_RE
    assert _CHARNIGA_ARTICLE_RE.match("http://sportivnypress.com:80/2016/russian-training/")
    assert _CHARNIGA_ARTICLE_RE.match("https://www.sportivnypress.com:443/2016/essay/")


# ── audit2-L1: Catalyst transient failures must stay pending ─────────────────

def test_catalyst_connection_error_is_transient_and_retried():
    import ingest_web
    import requests
    from ingest_web import fetch_article

    with patch.object(ingest_web.SESSION, "get", side_effect=requests.ConnectionError("boom")) as mock_get, \
         patch("time.sleep"):
        article, permanent = fetch_article("http://x/article/1/")
    assert article is None
    assert permanent is False, "a Wi-Fi blip must not permanently drop the article (audit2-L1)"
    assert mock_get.call_count == 3


def test_403_is_transient_not_persisted():
    """audit3-L3 (ingestion): a WAF/rate-limit 403 marked the URL permanently
    ingested — the exact silent-drop ING-H1/audit2-L1 set out to prevent."""
    import ingest_web
    from ingest_web import fetch_article

    with patch.object(ingest_web.SESSION, "get", return_value=_mk_resp(status=403, raise_http=True)) as mock_get, \
         patch("time.sleep"):
        article, permanent = fetch_article("http://x/article/1/")
    assert article is None
    assert permanent is False, "403 is usually WAF/rate limiting — keep the URL pending"
    assert mock_get.call_count == 3


def test_catalyst_404_is_permanent():
    import ingest_web
    from ingest_web import fetch_article

    with patch.object(ingest_web.SESSION, "get", return_value=_mk_resp(status=404, raise_http=True)), \
         patch("time.sleep"):
        article, permanent = fetch_article("http://x/article/1/")
    assert article is None and permanent is True


# ── ING-L1: title suffix stripping + sources.url population ──────────────────

def test_charniga_title_strips_endash_suffix():
    import ingest_web
    from ingest_web import fetch_charniga_snapshot

    body = "<p>" + "Text and more text. " * 30 + "</p>"
    html = (
        "<html><head><title>Essay Name – Sportivny Press Weightlifting Library</title></head>"
        f"<body><div class='entry-content'>{body}</div></body></html>"
    )
    with patch.object(ingest_web.SESSION, "get", return_value=_mk_resp(text=html)):
        article, _ = fetch_charniga_snapshot("http://sportivnypress.com/2016/x/", "20200101000000")
    assert article is not None
    assert article["title"] == "Essay Name", article["title"]


def test_ingest_article_passes_url_to_source():
    comps = _components()
    ingest_article(_ARTICLE, comps, _stats())
    kwargs = comps["structured_loader"].upsert_source.call_args.kwargs
    assert kwargs.get("url") == _ARTICLE["url"], \
        "sources.url must disambiguate same-titled pages (ING-L1)"


# ── ING-L2: progress flushed on success count, not loop index ────────────────

def test_progress_flush_counts_successes(tmp_path, monkeypatch):
    """The file is written after every WEB_PROGRESS_FLUSH_EVERY successes, so a
    crash loses fewer than that; failures in between don't move the count."""
    from types import SimpleNamespace

    import ingest_web

    from shared.constants import WEB_PROGRESS_FLUSH_EVERY as EVERY

    results = iter(([False] + [True] * EVERY) * 2)
    monkeypatch.setattr(ingest_web, "fetch_article", lambda url: ({**_ARTICLE, "url": url}, False))
    monkeypatch.setattr(ingest_web, "ingest_article", lambda article, ctx, stats: (stats, next(results)))
    saved: list[int] = []
    monkeypatch.setattr(ingest_web, "save_progress", lambda urls, path: saved.append(len(urls)))
    pending = [(f"http://x/article/{n}/", "cat") for n in range(2 * (EVERY + 1))]
    ingest_web._ingest_loop(SimpleNamespace(site="catalyst", delay=0), pending, _context(), _stats(), set(),
                            tmp_path / "progress.json")
    assert saved == [EVERY, 2 * EVERY]


# ── audit4-F1: CDX enumeration must retry and use https ──────────────────────

def test_cdx_503_is_retried():
    """audit4-F1: a transient Wayback 503 on the CDX call returned 0 URLs with
    no retry — and a real run then logs 'Nothing to ingest', masquerading as
    success. The enumeration must go through the shared retry helper."""
    import ingest_web
    from ingest_web import collect_charniga_urls

    with patch.object(ingest_web.SESSION, "get", return_value=_mk_resp(status=503, raise_http=True)) as mock_get, \
         patch("time.sleep"):
        pairs = collect_charniga_urls()
    assert pairs == []
    assert mock_get.call_count == 3, f"CDX 503 must be retried, got {mock_get.call_count} attempt(s)"


def test_wayback_urls_use_https():
    """audit4-F1: the plain-http CDX endpoint failed live where https succeeded
    first try."""
    from ingest_web import WAYBACK_CDX_URL, WAYBACK_RAW_FMT
    assert WAYBACK_CDX_URL.startswith("https://"), WAYBACK_CDX_URL
    assert WAYBACK_RAW_FMT.startswith("https://"), WAYBACK_RAW_FMT


# ── audit4-F7: numeric WP shortlinks must not pass the article filter ─────────

def test_article_regex_rejects_numeric_shortlinks():
    """audit4-F7: /YYYY/439/ style WP shortlinks (3+ digits) leaked through the
    1-2-digit month-archive lookahead — 6 of them in the live CDX probe."""
    from ingest_web import _CHARNIGA_ARTICLE_RE
    assert not _CHARNIGA_ARTICLE_RE.match("http://www.sportivnypress.com:80/2014/439/")
    assert not _CHARNIGA_ARTICLE_RE.match("https://sportivnypress.com/2016/2218/")
    # hyphenated numeric-looking slugs are real essays and must still pass
    assert _CHARNIGA_ARTICLE_RE.match("https://sportivnypress.com/2016/05/2017-review/")


# ── ING-M5: parse-prompt goal vocabulary must match the DB CHECK ──────────────

def test_program_parse_prompt_goal_line_matches_db_check():
    from pipeline import _PROGRAM_PARSE_PROMPT
    goal_line = next(line for line in _PROGRAM_PARSE_PROMPT.splitlines() if '"goal"' in line)
    assert "technique_focus" in goal_line and "peaking" in goal_line, goal_line
    assert "accumulation" not in goal_line and "intensification" not in goal_line, \
        f"legacy goal labels violate the program_templates CHECK: {goal_line}"


# ── RAG-L11: article header boilerplate is stripped ──────────────────────────

def test_strip_article_header_removes_title_author_date_and_related_line():
    from ingest_web import strip_article_header

    body = ("Podcasts with Greg Everett\n\nGreg Everett\n\nJanuary 23, 2015\n\nSee Related Articles\n\n"
            "I thought I'd try to collect some of the podcast interviews.\n\nSecond paragraph.")
    out = strip_article_header(body, "Podcasts with Greg Everett", "Greg Everett")
    assert out.startswith("I thought I'd try")
    assert "See Related Articles" not in out and "January 23, 2015" not in out
    assert out.endswith("Second paragraph.")


def test_strip_article_header_only_touches_leading_lines():
    from ingest_web import strip_article_header

    body = "Real first paragraph.\n\nGreg Everett\n\nSee Related Articles\n\nMore text."
    assert strip_article_header(body, "Some Title", "Greg Everett") == body
    assert strip_article_header("", "T", "A") == ""


def test_fetch_article_output_starts_with_the_body(monkeypatch):
    import ingest_web as w

    html = ("<html><body><div class='sub_page_main_area_half_container_left'>"
            "<h1>Podcasts with Greg Everett</h1><p>Greg Everett</p><p>January 23, 2015</p><p>See Related Articles</p>"
            "<p>" + "Body sentence about snatch technique. " * 20 + "</p></div></body></html>")
    resp = MagicMock(text=html, status_code=200)
    monkeypatch.setattr(w, "_get_with_retry", lambda url, timeout=15, **k: (resp, False))
    art, permanent = w.fetch_article("https://www.catalystathletics.com/article/1/x/")
    assert art is not None and not permanent
    assert art["title"] == "Podcasts with Greg Everett" and art["author"] == "Greg Everett"
    assert art["text"].startswith("Body sentence about snatch technique.")


def test_bot_check_capture_falls_back_to_an_earlier_capture(monkeypatch):
    """CHARNIGA-STUBS: a Wayback capture of the site's bot-check interstitial
    triggers a CDX lookup for earlier captures; the first real one is used, and
    a URL whose captures are all the challenge page becomes a permanent skip."""
    from types import SimpleNamespace

    import ingest_web as mod

    challenge = b"<html><body><h1>One moment, please...</h1><p>Please wait while your request is being verified...</p></body></html>"
    real = ("<html><head><title>More About The Jerk - Sportivny Press</title></head><body>"
            "<h1 class='entry-title'>More About The Jerk</h1><div class='entry-content'>"
            + "".join(f"<p>Paragraph {i} about the jerk drive and the split receiving position.</p>" for i in range(12))
            + "</div></body></html>").encode()
    calls = []

    def fake_get(url, timeout=30, params=None, cache=False):
        calls.append(url if params is None else (url, params["url"]))
        if params is not None:                                   # CDX lookup
            return SimpleNamespace(json=lambda: [["timestamp"], ["20240920003433"], ["20230101000000"], ["20220101000000"]]), False
        if "20240920003433" in url:
            return SimpleNamespace(content=challenge), False
        if "20230101000000" in url:
            return SimpleNamespace(content=challenge), False
        return SimpleNamespace(content=real), False

    monkeypatch.setattr(mod, "_get_with_retry", fake_get)
    article, permanent = mod.fetch_charniga_snapshot("https://www.sportivnypress.com/2014/more-about-the-jerk/", "20240920003433")
    assert article is not None and article["title"] == "More About The Jerk" and not permanent
    assert any(isinstance(c, tuple) for c in calls)              # CDX consulted once
    assert sum(1 for c in calls if isinstance(c, str)) == 3      # latest + 2023 (challenge) + 2022 (real)

    def all_challenge(url, timeout=30, params=None, cache=False):
        if params is not None:
            return SimpleNamespace(json=lambda: [["timestamp"], ["20230101000000"]]), False
        return SimpleNamespace(content=challenge), False

    monkeypatch.setattr(mod, "_get_with_retry", all_challenge)
    article, permanent = mod.fetch_charniga_snapshot("https://www.sportivnypress.com/2014/x/", "20240920003433")
    assert article is None and permanent is True


def test_bot_check_capture_stays_pending_when_the_fallback_never_ran(monkeypatch):
    """BUG-15: a bot-check capture was marked permanent when the CDX lookup failed
    (no alternates tried) or an alternate failed transiently. Only a CDX answer
    whose captures all fail permanently — or that has none — is permanent."""
    from types import SimpleNamespace

    import ingest_web as mod

    challenge = b"<html><body><h1>One moment, please...</h1><p>Please wait while your request is being verified...</p></body></html>"
    url, stamp = "https://www.sportivnypress.com/2014/x/", "20240920003433"

    def cdx_503(u, timeout=30, params=None, cache=False):
        if params is not None:
            return None, False                                   # CDX 503, transient
        return SimpleNamespace(content=challenge), False
    monkeypatch.setattr(mod, "_get_with_retry", cdx_503)
    assert mod.fetch_charniga_snapshot(url, stamp) == (None, False)

    def alternate_times_out(u, timeout=30, params=None, cache=False):
        if params is not None:
            return SimpleNamespace(json=lambda: [["timestamp"], ["20230101000000"], ["20220101000000"]]), False
        if "20230101000000" in u:
            return None, False                                   # transient on one alternate
        return SimpleNamespace(content=challenge), False
    monkeypatch.setattr(mod, "_get_with_retry", alternate_times_out)
    assert mod.fetch_charniga_snapshot(url, stamp) == (None, False)

    def cdx_bad_json(u, timeout=30, params=None, cache=False):
        if params is not None:
            def bad():
                raise ValueError("not json")
            return SimpleNamespace(json=bad), False
        return SimpleNamespace(content=challenge), False
    monkeypatch.setattr(mod, "_get_with_retry", cdx_bad_json)
    assert mod.fetch_charniga_snapshot(url, stamp) == (None, False)

    def no_earlier_capture(u, timeout=30, params=None, cache=False):
        if params is not None:
            return SimpleNamespace(json=lambda: [["timestamp"], [stamp]]), False
        return SimpleNamespace(content=challenge), False
    monkeypatch.setattr(mod, "_get_with_retry", no_earlier_capture)
    assert mod.fetch_charniga_snapshot(url, stamp) == (None, True)


def _wp_page(body_paragraphs: int, byline: bool = True) -> bytes:
    """A WordPress-shaped page: skip link, byline, article body, hidden
    related-post cards, teaser <article>s and a cookie banner."""
    paras = "".join(
        f"<p>Paragraph {i}: the taper reduces volume by forty to sixty percent while intensity is held for one to two weeks.</p>"
        for i in range(body_paragraphs)
    )
    return f"""<html><head><title>Tapering and Peaking: Why and How • Stronger by Science</title>
    <meta name="author" content="Brandon Roberts"></head>
    <body class="single content-sidebar"><a class="skip-link" href="#c">Skip to content</a>
    <header><nav><ul><li><a href="/">Home</a></li><li><a href="/articles">Articles</a></li></ul></nav></header>
    <main class="site-main"><div class="content-sidebar-wrap">
      <h1 class="entry-title">Tapering and  Peaking: Why and How</h1>
      <div class="post-meta">{'<span>by</span> <span class="author-name">Brandon Roberts</span>' if byline else ''}</div>
      <div class="entry-content">{paras}</div>
      <div class="featured-article-list"><div class="featured-article-item"><h5><a href="/x">Pillars of Front Squat</a></h5></div></div>
      <article class="elementor-post"><h3><a href="/y">High volume vs high intensity</a></h3><p>Milo Wolf</p></article>
      <ul><li><a href="/a">Related One</a></li><li><a href="/b"><img src="i.png"><span>Related Two</span></a></li></ul>
      <h2>Read Next</h2><p>Some teaser copy that should be cut.</p>
    </div></main>
    <div class="cookie-consent"><p>Manage Cookie Consent — we use technologies like cookies.</p></div>
    <footer><p>Scroll to Top</p></footer></body></html>""".encode()


def test_fetch_generic_article_keeps_the_body_and_drops_the_chrome(monkeypatch):
    """--site urls: the article body survives a theme wrapper whose class matches
    the junk regex, while skip links, byline, related cards, link-only lists,
    teaser <article>s, the trailing "Read Next" block and the cookie banner go.
    The author comes from the meta tag when the list gives none."""
    from types import SimpleNamespace

    import ingest_web as mod

    monkeypatch.setattr(mod, "_get_with_retry", lambda url, timeout=30, params=None, cache=False: (SimpleNamespace(text=_wp_page(30).decode()), False))
    article, permanent = mod.fetch_generic_article("https://www.strongerbyscience.com/tapering/")
    assert article is not None and not permanent
    assert article["title"] == "Tapering and Peaking: Why and How"
    assert article["author"] == "Brandon Roberts"
    text = article["text"]
    assert text.startswith("Paragraph 0:")
    assert text.count("Paragraph ") == 30
    for junk in ("Skip to content", "Brandon Roberts", "Pillars of Front Squat", "Related One", "Related Two",
                 "Milo Wolf", "Read Next", "teaser copy", "Cookie Consent", "Scroll to Top", "Home"):
        assert junk not in text, junk

    # a list-level author wins over the page's meta tag
    article, _ = mod.fetch_generic_article("https://www.strongerbyscience.com/tapering/", "Greg Nuckols")
    assert article["author"] == "Greg Nuckols"


def test_fetch_generic_article_parses_given_html_without_fetching(monkeypatch):
    """`html=` (cissik_medvedyev.py's pre-patched page) is parsed as-is: no
    request is made, and the result matches a fetched page's."""
    import ingest_web as mod

    def no_fetch(*a, **k):
        raise AssertionError("fetch_generic_article fetched despite html=")

    monkeypatch.setattr(mod, "_get_with_retry", no_fetch)
    article, permanent = mod.fetch_generic_article("https://example.com/x/", "A. Author", html=_wp_page(30).decode())
    assert article is not None and not permanent
    assert article["author"] == "A. Author"
    assert article["title"] == "Tapering and Peaking: Why and How"
    assert article["text"].startswith("Paragraph 0:")
    # a short page is still a permanent skip
    article, permanent = mod.fetch_generic_article("https://example.com/y/", html=_wp_page(3).decode())
    assert article is None and permanent is True


def test_main_unhandled_error_rolls_back_both_loaders_and_logs_failures(monkeypatch, tmp_path, caplog):
    """An exception escaping ingest_article (audit3-M1 path in main) rolls back
    both loader connections through the shared helper; a rollback that itself
    fails is logged, not swallowed, and the other loader is still rolled back."""
    import logging

    import ingest_web as mod

    url_file = tmp_path / "list.json"
    url_file.write_text('{"author": "X", "urls": ["https://example.com/a/"]}', encoding="utf-8")
    loaders = {}

    def make(name, fail):
        m = MagicMock()
        if fail:
            m.conn.rollback.side_effect = RuntimeError(f"{name} conn gone")
        loaders[name] = m
        return lambda settings: m

    monkeypatch.setattr(mod, "StructuredLoader", make("structured", True))
    monkeypatch.setattr(mod, "VectorLoader", make("vector", False))
    monkeypatch.setattr(mod, "ContentClassifier", lambda s: MagicMock())
    monkeypatch.setattr(mod, "PrincipleExtractor", lambda s: MagicMock())
    monkeypatch.setattr(mod, "Settings", lambda: MagicMock())
    monkeypatch.setattr(mod, "fetch_generic_article", lambda url, meta: ({"url": url, "text": "t"}, False))
    monkeypatch.setattr(mod, "ingest_article", MagicMock(side_effect=RuntimeError("boom")))
    monkeypatch.setattr(mod, "save_progress", lambda *a, **k: None)
    monkeypatch.setattr(mod, "load_progress", lambda *a, **k: set())
    monkeypatch.setattr(sys, "argv", ["ingest_web.py", "--site", "urls", "--url-file", str(url_file), "--delay", "0"])
    with caplog.at_level(logging.WARNING):
        mod.main()
    loaders["structured"].conn.rollback.assert_called_once()
    loaders["vector"].conn.rollback.assert_called_once()
    assert "structured conn gone" in caplog.text
    assert "URL stays pending" in caplog.text


def test_fetch_generic_article_skips_video_landing_pages(monkeypatch):
    """A page whose body is a blurb plus teaser cards is under GENERIC_MIN_WORDS
    and a permanent skip — JTS's video posts must not become 300-word sources."""
    from types import SimpleNamespace

    import ingest_web as mod

    monkeypatch.setattr(mod, "_get_with_retry", lambda url, timeout=30, params=None, cache=False: (SimpleNamespace(text=_wp_page(3).decode()), False))
    article, permanent = mod.fetch_generic_article("https://www.jtsstrength.com/programming-for-weightlifting/")
    assert article is None and permanent is True


def test_load_url_list_keeps_order_dedupes_and_overrides_author(tmp_path):
    import json

    from ingest_web import load_url_list

    f = tmp_path / "list.json"
    f.write_text(json.dumps({"author": "Glenn Pendlay", "urls": [
        "https://a.example/one/", {"url": "https://a.example/two/", "author": "Bo Sandoval"}, "https://a.example/one/",
    ]}), encoding="utf-8")
    assert load_url_list(f) == [("https://a.example/one/", "Glenn Pendlay"), ("https://a.example/two/", "Bo Sandoval")]


def test_research_profile_maps_the_pritchard_sources():
    """CORPUS.md rows 3–4: the `research` profile exists and the three Pritchard
    titles resolve to it instead of the silent `programming` fallback."""
    from processors.chunker import CHUNK_PROFILES, SemanticChunker, SourceProfile

    assert SourceProfile.RESEARCH in CHUNK_PROFILES
    for title in ("Tapering Strategies to Enhance Maximal Strength",
                  "Short-term training cessation as a method of tapering to improve maximal strength",
                  "Higher vs lower intensity strength training taper effects on neuromuscular performance"):
        assert SemanticChunker.for_source(title).source_profile is SourceProfile.RESEARCH, title


# ── I-L11: the web path shares pipeline.py's section routing ──────────────────

_PROSE = ("The snatch pull is trained in the accumulation block with moderate loads, "
          "because the athlete needs positional strength before speed work. ") * 12


def _prose_section(content=_PROSE):
    from processors.classifier import ClassifiedSection, ContentType
    return ClassifiedSection(content=content, content_type=ContentType.PROSE, metadata={})


def test_web_path_validates_chunks():
    """The web path used to skip validate_chunk (the gap behind I-H1); it now
    runs through SectionProcessor.process_prose like the book path."""
    comps = _components()
    comps["settings"].validate_chunks = True
    comps["classifier"].classify_sections.return_value = [_prose_section()]
    with patch("processors.section_processor.validate_chunk", wraps=__import__(
            "processors.chunker", fromlist=["validate_chunk"]).validate_chunk) as vc:
        _, ok = ingest_article(_ARTICLE, comps, _stats())
    assert ok is True
    assert vc.call_count >= 1


def test_web_path_records_the_shared_stats_shape():
    comps = _components()
    comps["settings"].validate_chunks = False
    comps["classifier"].classify_sections.return_value = [_prose_section()]
    stats = _stats()
    ingest_article(_ARTICLE, comps, stats)
    result = comps["structured_loader"].complete_run.call_args.args[1]
    for key in ("prose_chunks", "prose_chunks_valid", "chunks_loaded", "chunks_skipped_dedup", "principles"):
        assert key in result, key
    assert result["chunks_loaded"] == stats["chunks_total"] >= 1


def test_web_path_runs_quarantine_pass_only_when_enabled():
    for enabled, expected in ((True, 1), (False, 0)):
        comps = _components()
        comps["settings"].validate_chunks = False
        comps["classifier"].classify_sections.return_value = [_prose_section()]
        comps["quarantine"] = enabled
        with patch("ingest_web.run_quarantine_pass", return_value=0) as q:
            ingest_article(_ARTICLE, comps, _stats())
        assert q.call_count == expected, enabled


def test_web_section_error_rolls_back_continues_and_keeps_the_url_pending():
    """A failing section is rolled back and the next one still loads; the
    failure is counted, the run marked failed and the article reported
    unsuccessful, so its URL stays out of the progress file (BUG-3)."""
    comps = _components()
    comps["settings"].validate_chunks = False
    comps["vector_loader"].load_chunks.side_effect = [RuntimeError("bad"), 1]
    comps["classifier"].classify_sections.return_value = [_prose_section(), _prose_section()]
    run_stats, ok = ingest_article(_ARTICLE, comps, _stats())
    assert ok is False
    comps["vector_loader"].conn.rollback.assert_called_once()
    sl = comps["structured_loader"]
    sl.complete_run.assert_not_called()
    details = sl.fail_run.call_args.kwargs["error_details"]
    assert details["sections_failed"] == [{"index": 0, "title": details["sections_failed"][0]["title"],
                                           "error": "RuntimeError: bad"}]
    assert details["result"]["chunks_loaded"] == 1
    assert run_stats["sections_failed"] == 1 and run_stats["articles_ingested"] == 0


def test_web_clean_article_records_no_failed_sections():
    comps = _components()
    comps["settings"].validate_chunks = False
    comps["classifier"].classify_sections.return_value = [_prose_section()]
    _, ok = ingest_article(_ARTICLE, comps, _stats())
    assert ok is True
    assert comps["structured_loader"].complete_run.call_args.args[1]["sections_failed"] == []


def test_principle_section_goes_to_extractor_not_vector_store():
    from processors.classifier import ClassifiedSection, ContentType
    comps = _components()
    comps["principle_extractor"].extract.return_value = ["p1", "p2"]
    comps["classifier"].classify_sections.return_value = [
        ClassifiedSection(content="If the athlete misses, reduce 5%.", content_type=ContentType.PRINCIPLE, metadata={})
    ]
    stats = _stats()
    ingest_article(_ARTICLE, comps, stats)
    comps["vector_loader"].load_chunks.assert_not_called()
    assert stats["principles_total"] == 2


def test_web_path_runs_principle_audit_on_the_article_text():
    from processors.classifier import ClassifiedSection, ContentType
    comps = _components()
    comps["principle_extractor"].extract.return_value = ["p1"]
    comps["classifier"].classify_sections.return_value = [
        ClassifiedSection(content="If the athlete misses, reduce 5%.", content_type=ContentType.PRINCIPLE, metadata={})
    ]
    comps["principle_audit"] = True
    with patch("processors.principle_audit.run_audit_pass", return_value={"claims": 1}) as audit:
        ingest_article(_ARTICLE, comps, _stats())
    assert audit.call_args.args[0] == 1 and audit.call_args.args[2] == _ARTICLE["text"]
    comps["principle_audit"] = False
    with patch("processors.principle_audit.run_audit_pass") as audit:
        ingest_article(_ARTICLE, comps, _stats())
    audit.assert_not_called()


# ── Polite fetching (WEB-POLITE) ───────────────────────────────

def _policy_get(robots_text, pages):
    """A SESSION.get fake: robots.txt from `robots_text` (None → 404), other
    URLs from `pages` (an exception instance is raised)."""
    def get(url, timeout=None, params=None):
        if url.endswith("/robots.txt"):
            return _mk_resp(status=404) if robots_text is None else _mk_resp(text=robots_text)
        page = pages[url]
        if isinstance(page, Exception):
            raise page
        return _mk_resp(text=page)
    return get


def test_policy_off_by_default_makes_no_robots_request():
    import ingest_web as w
    web_fetch._policy = web_fetch._WebPolicy()
    with patch.object(w.SESSION, "get", side_effect=_policy_get(None, {"https://a.test/x": "page"})) as get:
        resp, _ = w._get_with_retry("https://a.test/x", cache=True)
    assert resp.text == "page" and [c.args[0] for c in get.call_args_list] == ["https://a.test/x"]


def test_robots_disallow_is_permanent_and_never_fetches_the_page(tmp_path):
    import ingest_web as w
    w.configure_web_fetching(cache_dir=tmp_path, min_interval_s=0)
    robots = "User-agent: *\nDisallow: /private/\n"
    try:
        with patch.object(w.SESSION, "get", side_effect=_policy_get(robots, {})) as get:
            resp, permanent = w._get_with_retry("https://a.test/private/x")
        assert resp is None and permanent is True
        assert [c.args[0] for c in get.call_args_list] == ["https://a.test/robots.txt"]
    finally:
        web_fetch._policy = web_fetch._WebPolicy()


def test_article_page_is_cached_and_a_rerun_reads_the_copy(tmp_path):
    import ingest_web as w
    w.configure_web_fetching(cache_dir=tmp_path, min_interval_s=0)
    try:
        with patch.object(w.SESSION, "get", side_effect=_policy_get(None, {"https://a.test/art": "<p>body</p>"})):
            first, _ = w._get_with_retry("https://a.test/art", cache=True)
        assert first.text == "<p>body</p>" and len(list(tmp_path.glob("*.json"))) == 1
        w.configure_web_fetching(cache_dir=tmp_path, min_interval_s=0)          # a new run
        with patch.object(w.SESSION, "get") as get:
            again, permanent = w._get_with_retry("https://a.test/art", cache=True)
        get.assert_not_called()
        assert again.text == "<p>body</p>" and again.content == b"<p>body</p>" and permanent is False
        with patch.object(w.SESSION, "get", side_effect=_policy_get(None, {"https://a.test/list": "l"})):
            w._get_with_retry("https://a.test/list")                            # listings are never cached
        assert len(list(tmp_path.glob("*.json"))) == 1
    finally:
        web_fetch._policy = web_fetch._WebPolicy()


def test_unanswering_host_is_not_contacted_again_this_run(tmp_path):
    import ingest_web as w
    import requests
    w.configure_web_fetching(cache_dir=tmp_path, min_interval_s=0)
    pages = {"https://a.test/1": requests.ConnectTimeout("t"), "https://a.test/2": "never",
             "https://b.test/1": "other host"}
    try:
        with patch.object(w.SESSION, "get", side_effect=_policy_get(None, pages)) as get, patch("time.sleep"):
            assert w._get_with_retry("https://a.test/1") == (None, False)
            assert w._get_with_retry("https://a.test/2") == (None, False)
            assert w._get_with_retry("https://b.test/1")[0].text == "other host"
        fetched = [c.args[0] for c in get.call_args_list]
        assert fetched.count("https://a.test/1") == 3 and "https://a.test/2" not in fetched
    finally:
        web_fetch._policy = web_fetch._WebPolicy()


def test_unreachable_robots_marks_the_host_down(tmp_path):
    import ingest_web as w
    import requests
    w.configure_web_fetching(cache_dir=tmp_path, min_interval_s=0)
    try:
        with patch.object(w.SESSION, "get", side_effect=requests.ConnectTimeout("t")) as get:
            assert w._get_with_retry("https://a.test/1") == (None, False)
            assert w._get_with_retry("https://a.test/2") == (None, False)
        assert [c.args[0] for c in get.call_args_list] == ["https://a.test/robots.txt"]
    finally:
        web_fetch._policy = web_fetch._WebPolicy()


def test_requests_to_one_host_are_spaced_by_the_larger_of_interval_and_crawl_delay(tmp_path):
    import ingest_web as w
    w.configure_web_fetching(cache_dir=tmp_path, min_interval_s=3.0)
    clock = {"t": 1000.0}

    def sleep(s):
        clock["t"] += s
    robots = "User-agent: *\nCrawl-delay: 10\n"
    pages = {"https://a.test/1": "1", "https://a.test/2": "2", "https://b.test/1": "b"}
    try:
        with patch.object(w.SESSION, "get", side_effect=_policy_get(robots, pages)), \
             patch("time.monotonic", side_effect=lambda: clock["t"]), patch("time.sleep", side_effect=sleep) as slept:
            w._get_with_retry("https://a.test/1")      # robots (first contact) → wait 3 s → page
            w._get_with_retry("https://a.test/2")      # Crawl-delay 10 s
        waits = [round(c.args[0], 1) for c in slept.call_args_list]
        assert waits == [10.0, 10.0]
    finally:
        web_fetch._policy = web_fetch._WebPolicy()


def _rate_limited(retry_after):
    resp = _mk_resp(status=429, raise_http=True)
    resp.headers = {"Retry-After": retry_after}
    return resp


def test_retry_after_is_honoured_on_a_429(tmp_path):
    import ingest_web as w
    w.configure_web_fetching(cache_dir=tmp_path, min_interval_s=0)
    responses = iter([_rate_limited("20"), _mk_resp(text="ok")])
    try:
        with patch.object(w.SESSION, "get", side_effect=lambda url, **kw: _mk_resp(status=404)
                          if url.endswith("/robots.txt") else next(responses)),              patch("time.sleep") as sleep:
            resp, _ = w._get_with_retry("https://a.test/x")
        assert resp.text == "ok"
        assert 20 in [c.args[0] for c in sleep.call_args_list]         # not the 2 s backoff
    finally:
        web_fetch._policy = web_fetch._WebPolicy()


def test_a_long_retry_after_leaves_the_host_for_the_next_run(tmp_path):
    import ingest_web as w
    w.configure_web_fetching(cache_dir=tmp_path, min_interval_s=0)
    try:
        with patch.object(w.SESSION, "get", side_effect=lambda url, **kw: _mk_resp(status=404)
                          if url.endswith("/robots.txt") else _rate_limited("3600")) as get,              patch("time.sleep") as sleep:
            assert w._get_with_retry("https://a.test/1") == (None, False)
            assert w._get_with_retry("https://a.test/2") == (None, False)
        sleep.assert_not_called()
        assert [c.args[0] for c in get.call_args_list] == ["https://a.test/robots.txt", "https://a.test/1"]
    finally:
        web_fetch._policy = web_fetch._WebPolicy()


def test_rate_limited_robots_marks_the_host_down(tmp_path):
    import ingest_web as w
    w.configure_web_fetching(cache_dir=tmp_path, min_interval_s=0)
    try:
        with patch.object(w.SESSION, "get", return_value=_mk_resp(status=429)) as get:
            assert w._get_with_retry("https://a.test/1") == (None, False)
        assert [c.args[0] for c in get.call_args_list] == ["https://a.test/robots.txt"]
    finally:
        web_fetch._policy = web_fetch._WebPolicy()


def test_robots_5xx_keeps_the_hosts_urls_pending_not_disallowed(tmp_path):
    """BUG-14: a 503 on robots.txt set disallow_all without marking the host down,
    so every URL came back (None, True) — "robots.txt disallows", which ingest_web
    records as done forever. It must be transient, like a 429."""
    import ingest_web as w
    w.configure_web_fetching(cache_dir=tmp_path, min_interval_s=0)
    try:
        with patch.object(w.SESSION, "get", return_value=_mk_resp(status=503)) as get:
            assert w._get_with_retry("https://a.test/1") == (None, False)
            assert w._get_with_retry("https://a.test/2") == (None, False)
        assert [c.args[0] for c in get.call_args_list] == ["https://a.test/robots.txt"]
    finally:
        web_fetch._policy = web_fetch._WebPolicy()


# ── BUG-56: one failing URL is not a failing host ───────────────

def _status_get(statuses):
    """A SESSION.get fake: no robots.txt; each URL answers its status (200 → "ok")."""
    def get(url, timeout=None, params=None):
        if url.endswith("/robots.txt"):
            return _mk_resp(status=404)
        status = statuses[url]
        return _mk_resp(text="ok") if status == 200 else _mk_resp(status=status, raise_http=True)
    return get


def test_one_persistently_failing_url_does_not_take_its_host_down(tmp_path):
    """BUG-56: a members-only 403 (or an always-500 page) exhausted its retries,
    put the host on the down list, and every later URL on the host was skipped —
    again on every run, since the failing URL stays pending and is retried first."""
    import ingest_web as w
    w.configure_web_fetching(cache_dir=tmp_path, min_interval_s=0)
    statuses = {"https://a.test/members": 403, "https://a.test/broken": 500, "https://a.test/2": 200}
    try:
        with patch.object(w.SESSION, "get", side_effect=_status_get(statuses)) as get, patch("time.sleep"):
            for _ in range(4):                                   # the same URL, however often, is one URL
                assert w._get_with_retry("https://a.test/members") == (None, False)
            assert w._get_with_retry("https://a.test/broken") == (None, False)
            resp, permanent = w._get_with_retry("https://a.test/2")
        assert resp.text == "ok" and permanent is False
        assert "a.test" not in web_fetch._policy.down_hosts
        assert [c.args[0] for c in get.call_args_list].count("https://a.test/members") == 12
    finally:
        web_fetch._policy = web_fetch._WebPolicy()


def test_host_goes_down_after_failures_on_consecutive_distinct_urls(tmp_path):
    import ingest_web as w

    from shared.constants import WEB_HOST_DOWN_AFTER_URLS as N
    w.configure_web_fetching(cache_dir=tmp_path, min_interval_s=0)
    statuses = {f"https://a.test/{i}": 503 for i in range(N)} | {"https://a.test/ok": 200, "https://b.test/ok": 200}
    try:
        with patch.object(w.SESSION, "get", side_effect=_status_get(statuses)) as get, patch("time.sleep"):
            for i in range(N):
                assert "a.test" not in web_fetch._policy.down_hosts
                assert w._get_with_retry(f"https://a.test/{i}") == (None, False)
            assert w._get_with_retry("https://a.test/ok") == (None, False)       # no request: the host is down
            assert w._get_with_retry("https://b.test/ok")[0].text == "ok"        # another host is unaffected
        assert "https://a.test/ok" not in [c.args[0] for c in get.call_args_list]
    finally:
        web_fetch._policy = web_fetch._WebPolicy()


def test_a_success_resets_the_hosts_failure_count(tmp_path):
    import ingest_web as w

    from shared.constants import WEB_HOST_DOWN_AFTER_URLS as N
    w.configure_web_fetching(cache_dir=tmp_path, min_interval_s=0)
    statuses = {f"https://a.test/{i}": 500 for i in range(2 * (N - 1))} | {"https://a.test/ok": 200}
    try:
        with patch.object(w.SESSION, "get", side_effect=_status_get(statuses)), patch("time.sleep"):
            for i in range(N - 1):
                assert w._get_with_retry(f"https://a.test/{i}") == (None, False)
            assert w._get_with_retry("https://a.test/ok")[0].text == "ok"
            for i in range(N - 1, 2 * (N - 1)):
                assert w._get_with_retry(f"https://a.test/{i}") == (None, False)
            assert w._get_with_retry("https://a.test/ok")[0].text == "ok"
        assert "a.test" not in web_fetch._policy.down_hosts
    finally:
        web_fetch._policy = web_fetch._WebPolicy()


def test_a_persistent_429_still_takes_the_host_down_at_once(tmp_path):
    """The rate-limit behaviour is unchanged by BUG-56: a host that keeps answering
    429 through the retries is left alone for the rest of the run."""
    import ingest_web as w
    w.configure_web_fetching(cache_dir=tmp_path, min_interval_s=0)
    statuses = {"https://a.test/1": 429, "https://a.test/2": 200}
    try:
        with patch.object(w.SESSION, "get", side_effect=_status_get(statuses)) as get, patch("time.sleep"):
            assert w._get_with_retry("https://a.test/1") == (None, False)
            assert w._get_with_retry("https://a.test/2") == (None, False)
        assert "https://a.test/2" not in [c.args[0] for c in get.call_args_list]
    finally:
        web_fetch._policy = web_fetch._WebPolicy()


def _catalyst_title(title, category):
    return f"<html><head><title>{title} by Greg Everett - {category} - Catalyst Athletics | Olympic Weightlifting</title></head></html>"


def test_catalyst_page_category_reads_the_title():
    import ingest_web as w
    assert w.catalyst_page_category(_catalyst_title("Everett Volume Squat Cycle", "Weightlifting Program Design"))         == "Weightlifting Program Design"
    assert w.catalyst_page_category(_catalyst_title("Snatch - The Basics", "General Training")) == "General Training"
    assert w.catalyst_page_category(
        "<title>Leg Drive Makes Hip Extension Work by Greg Everett -  - Catalyst Athletics | Olympic Weightlifting</title>") == ""
    assert w.catalyst_page_category("<title>Something else</title>") is None


def test_new_only_takes_newer_articles_in_crawled_or_unfiled_sections(tmp_path):
    import ingest_web as w
    base = w.BASE_URL
    index0 = "".join(f'<a href="/article/{i}/A{i}/">x</a>' for i in (2276, 2275, 2274, 2273, 2272))
    index1 = "".join(f'<a href="/article/{i}/A{i}/">x</a>' for i in (2271, 2270))
    pages = {
        f"{w.CATALYST_INDEX_URL}?start=0": index0,
        f"{w.CATALYST_INDEX_URL}?start=10": index1,
        f"{base}/article/2274/A2274/": _catalyst_title("Pulls", "Olympic Weightlifting Technique"),
        f"{base}/article/2275/A2275/": _catalyst_title("Interview", "Interviews"),
        f"{base}/article/2276/A2276/": _catalyst_title("New", ""),
    }
    known = {f"{base}/article/2273/A2273/", f"{base}/article/100/Old/"}
    w.configure_web_fetching(cache_dir=tmp_path, min_interval_s=0)
    try:
        with patch.object(w.SESSION, "get", side_effect=_policy_get(None, pages)) as get:
            got = w.collect_new_catalyst_urls(known, {"Olympic Weightlifting Technique"})
        assert got == [(f"{base}/article/2274/A2274/", "Olympic Weightlifting Technique"),
                       (f"{base}/article/2276/A2276/", "Uncategorised")]
        fetched = [c.args[0] for c in get.call_args_list]
        assert f"{w.CATALYST_INDEX_URL}?start=10" in fetched          # page 0 still had newer ids
        assert not any("/article/2272/" in u or "/article/2271/" in u for u in fetched)
        assert len(list(tmp_path.glob("*.json"))) == 3                # candidate pages cached for the ingest
    finally:
        web_fetch._policy = web_fetch._WebPolicy()


def test_new_only_stops_when_the_index_ignores_pagination(tmp_path):
    import ingest_web as w
    same = '<a href="/article/2280/X/">x</a>'
    w.configure_web_fetching(cache_dir=tmp_path, min_interval_s=0)
    try:
        with patch.object(w.SESSION, "get", side_effect=lambda url, **kw: _mk_resp(status=404)
                          if url.endswith("/robots.txt") else _mk_resp(text=same if "/articles/" in url
                          else _catalyst_title("X", "Interviews"))) as get:
            assert w.collect_new_catalyst_urls({f"{w.BASE_URL}/article/2279/Y/"}, {"Olympic Weightlifting Technique"}) == []
        assert sum("/articles/?start=" in c.args[0] for c in get.call_args_list) == 2
    finally:
        web_fetch._policy = web_fetch._WebPolicy()


# ── REFAC-7: run stops mark the run failed and never lose the progress file ──

def test_run_stop_in_an_article_marks_the_run_failed_and_reraises():
    """LLMRunStop (402, expired key, declined flex) and Ctrl-C are BaseExceptions:
    they passed `except Exception`, leaving the run `started`. The loaders are
    rolled back before fail_run, and the stop is re-raised to end the run."""
    import pytest

    from shared.llm import FlexUnavailable

    for stop in (FlexUnavailable("standard not approved"), KeyboardInterrupt()):
        comps = _components()
        comps["classifier"].classify_sections.side_effect = stop
        order = MagicMock()
        order.attach_mock(comps["structured_loader"].conn.rollback, "rollback")
        order.attach_mock(comps["structured_loader"].fail_run, "fail_run")
        with pytest.raises(type(stop)):
            ingest_article(_ARTICLE, comps, _stats())
        assert [c[0] for c in order.mock_calls] == ["rollback", "fail_run"]
        comps["vector_loader"].conn.rollback.assert_called_once()
        sl = comps["structured_loader"]
        assert sl.fail_run.call_args.args[0] == 7
        assert sl.fail_run.call_args.kwargs["error_message"] in ("standard not approved", "KeyboardInterrupt")
        sl.complete_run.assert_not_called()


def test_article_error_rolls_back_before_fail_run_and_survives_a_dead_connection():
    comps = _components(classify_raises=True)
    comps["structured_loader"].fail_run.side_effect = RuntimeError("connection already closed")
    _, ok = ingest_article(_ARTICLE, comps, _stats())          # the fail_run error is logged, not raised
    assert ok is False
    comps["structured_loader"].conn.rollback.assert_called_once()

    # a run stop is still the error that leaves, even when fail_run fails too
    import pytest

    from shared.llm import FlexUnavailable
    comps = _components()
    comps["classifier"].classify_sections.side_effect = FlexUnavailable("no")
    comps["structured_loader"].fail_run.side_effect = RuntimeError("connection already closed")
    with pytest.raises(FlexUnavailable):
        ingest_article(_ARTICLE, comps, _stats())


def test_run_stop_mid_loop_still_writes_the_progress_file(tmp_path, monkeypatch):
    """The loop flushes every 10 successes; a run stop after 3 paid articles
    used to skip the final save_progress and lose all three."""
    from types import SimpleNamespace

    import ingest_web
    import pytest

    from shared.llm import FlexUnavailable

    outcomes = iter([True, True, True, FlexUnavailable("standard not approved")])

    def fake_ingest(article, components, run_stats):
        outcome = next(outcomes)
        if isinstance(outcome, BaseException):
            raise outcome
        return run_stats, outcome
    monkeypatch.setattr(ingest_web, "fetch_article", lambda url: ({**_ARTICLE, "url": url}, False))
    monkeypatch.setattr(ingest_web, "ingest_article", fake_ingest)
    progress_file = tmp_path / "progress.json"
    ingested: set[str] = set()
    pending = [(f"http://x/article/{n}/", "cat") for n in range(6)]
    with pytest.raises(FlexUnavailable):
        ingest_web._ingest_pending(SimpleNamespace(site="catalyst", delay=0), pending, _context(), _stats(),
                                   ingested, progress_file)
    assert ingest_web.load_progress(progress_file) == {f"http://x/article/{n}/" for n in range(3)}

    # Ctrl-C between articles: same guarantee
    outcomes = iter([True, KeyboardInterrupt()])
    progress_file = tmp_path / "progress2.json"
    with pytest.raises(KeyboardInterrupt):
        ingest_web._ingest_pending(SimpleNamespace(site="catalyst", delay=0), pending, _context(), _stats(),
                                   set(), progress_file)
    assert ingest_web.load_progress(progress_file) == {"http://x/article/0/"}


# ── BUG-61: --new-only remembers what it found but didn't ingest ──

def test_new_only_offers_a_failed_article_again_after_a_newer_one_succeeded(tmp_path):
    import ingest_web as w
    base, section = w.BASE_URL, w.CATALYST_CATEGORIES["technique"]["name"]

    def url(i):
        return f"{base}/article/{i}/A{i}/"

    pages = {f"{w.CATALYST_INDEX_URL}?start=0":
             "".join(f'<a href="/article/{i}/A{i}/">x</a>' for i in (2283, 2282, 2281, 2280, 2279)),
             f"{w.CATALYST_INDEX_URL}?start=10": "",
             url(2280): _catalyst_title("Pulls", section), url(2281): _catalyst_title("Jerks", section),
             url(2282): _catalyst_title("Chat", "Interviews")}                      # 2283's page is missing: a 404
    down = {url(2281)}
    pending_file = tmp_path / "pending.json"

    def get(u, **kw):
        if u.endswith("/robots.txt"):
            return _mk_resp(status=404)
        if u in down:
            return _mk_resp(status=503, raise_http=True)
        return _mk_resp(text=pages[u]) if u in pages else _mk_resp(status=404, raise_http=True)

    def collect(known):
        w.configure_web_fetching(cache_dir=tmp_path / "cache", min_interval_s=0)
        try:
            with patch.object(w.SESSION, "get", side_effect=get), patch("time.sleep"):
                return w.collect_new_catalyst_urls(known, {section}, pending_file=pending_file)
        finally:
            web_fetch._policy = web_fetch._WebPolicy()

    known = {url(2279)}
    assert collect(known) == [(url(2280), section)]                  # 2281 is down this run
    assert w.load_progress(pending_file) == {url(2280), url(2281)}   # not the 404, not the uncrawled category

    # 2280 failed to ingest and a newer article went in: both are offered again
    down.clear()
    known.add(url(2283))
    assert collect(known) == [(url(2280), section), (url(2281), section)]
    known |= {url(2280), url(2281)}
    assert collect(known) == [] and w.load_progress(pending_file) == set()


def test_new_only_keeps_a_pending_article_outside_this_runs_categories(tmp_path):
    import ingest_web as w
    article = f"{w.BASE_URL}/article/50/A/"
    pending_file = tmp_path / "pending.json"
    w.save_progress({article}, pending_file)
    page = _catalyst_title("Cycle", w.CATALYST_CATEGORIES["program_design"]["name"])
    w.configure_web_fetching(cache_dir=tmp_path / "cache", min_interval_s=0)
    try:
        with patch.object(w.SESSION, "get", side_effect=lambda u, **kw: _mk_resp(status=404)
                          if u.endswith("/robots.txt") else _mk_resp(text=page if u == article else "")):
            assert w.collect_new_catalyst_urls({f"{w.BASE_URL}/article/60/B/"}, {"Something Else"},
                                               pending_file=pending_file) == []
    finally:
        web_fetch._policy = web_fetch._WebPolicy()
    assert w.load_progress(pending_file) == {article}
