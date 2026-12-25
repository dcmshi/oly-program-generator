# tests/test_vector_loader.py
"""
Integration tests for VectorLoader against the live database.

Requires:
  - Docker Postgres running (docker compose up -d)
  - OPENAI_API_KEY set in .env

Run: PYTHONUTF8=1 uv run python tests/test_vector_loader.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from config import Settings
from loaders.structured_loader import StructuredLoader
from loaders.vector_loader import VectorLoader
from processors.chunker import Chunk

TEST_PREFIX = "__test__"


def make_chunk(raw: str, chapter: str = "Test Chapter", topics: list[str] | None = None) -> Chunk:
    """Build a minimal Chunk with preamble prepended to content."""
    preamble = f"Source: Test Book | Chapter: {chapter}\n\n"
    return Chunk(
        content=preamble + raw,
        raw_content=raw,
        metadata={
            "chapter": chapter,
            "section_title": "Test Section",
            "chunk_type": "concept",
            "page_number": 1,
        },
        token_count=len(raw.split()),
        topics=topics or ["snatch", "technique"],
        contains_specific_numbers=True,
        information_density="high",
    )


def make_loaders() -> tuple[VectorLoader, StructuredLoader]:
    s = Settings()
    return VectorLoader(s), StructuredLoader(s)


def cleanup(vloader: VectorLoader, sloader: StructuredLoader, source_id: int | None = None):
    cur = vloader.conn.cursor()
    if source_id:
        cur.execute("DELETE FROM knowledge_chunks WHERE source_id = %s", (source_id,))
        cur.execute("DELETE FROM ingestion_runs WHERE source_id = %s", (source_id,))
        cur.execute("DELETE FROM sources WHERE id = %s", (source_id,))
    vloader.conn.commit()
    cur.close()


# ── embed_and_load ─────────────────────────────────────────────

def test_load_single_chunk():
    """Embed one chunk and verify it lands in knowledge_chunks."""
    vl, sl = make_loaders()
    sid = sl.upsert_source(f"{TEST_PREFIX}Vector Book", "Test Author", "book")

    chunk = make_chunk(
        "The snatch requires precise timing at the extension. "
        "Athletes should achieve full hip and knee extension before initiating the pull under. "
        "The bar should be close to the body throughout the lift.",
    )
    loaded = vl.load_chunks([chunk], source_id=sid)
    assert loaded == 1, f"Expected 1 chunk loaded, got {loaded}"

    cur = vl.conn.cursor()
    cur.execute(
        "SELECT content, chunk_type, topics, information_density FROM knowledge_chunks WHERE source_id = %s",
        (sid,),
    )
    row = cur.fetchone()
    cur.close()
    assert row is not None, "Chunk not found in DB"
    assert "snatch" in row[0].lower()
    assert row[1] == "concept"
    assert "snatch" in row[2]
    assert row[3] == "high"

    print(f"  load_single_chunk: chunk stored with embedding, source_id={sid} OK")
    cleanup(vl, sl, sid)
    vl.close()
    sl.close()


def test_dedup_skips_identical_chunk():
    """Re-inserting the same raw_content should be skipped (content_hash dedup)."""
    vl, sl = make_loaders()
    sid = sl.upsert_source(f"{TEST_PREFIX}Dedup Book", "Test Author", "book")

    chunk = make_chunk(
        "Clean and jerk demands a strong overhead position. "
        "The jerk split requires lat engagement to stabilize the bar overhead.",
    )
    first = vl.load_chunks([chunk], source_id=sid)
    assert first == 1

    second = vl.load_chunks([chunk], source_id=sid)
    assert second == 0, f"Expected 0 (dedup), got {second}"

    cur = vl.conn.cursor()
    cur.execute("SELECT count(*) FROM knowledge_chunks WHERE source_id = %s", (sid,))
    count = cur.fetchone()[0]
    cur.close()
    assert count == 1, f"Expected 1 row in DB (no duplicate), found {count}"

    print(f"  dedup: first={first}, second={second} (skipped) OK")
    cleanup(vl, sl, sid)
    vl.close()
    sl.close()


def test_embedding_is_nonzero():
    """Verify the embedding vector is non-trivial (not all zeros)."""
    vl, sl = make_loaders()
    sid = sl.upsert_source(f"{TEST_PREFIX}Embedding Check", "Test Author", "book")

    chunk = make_chunk(
        "Periodization structures training into phases of accumulation, "
        "intensification, and realization to peak for competition.",
        topics=["periodization", "programming"],
    )
    vl.load_chunks([chunk], source_id=sid)

    cur = vl.conn.cursor()
    cur.execute(
        "SELECT embedding FROM knowledge_chunks WHERE source_id = %s",
        (sid,),
    )
    row = cur.fetchone()
    cur.close()
    assert row is not None
    embedding = row[0].to_list()
    assert len(embedding) == 1536, f"Expected 1536 dims, got {len(embedding)}"
    assert any(v != 0.0 for v in embedding), "Embedding is all zeros"
    nonzero = sum(1 for v in embedding if v != 0.0)
    print(f"  embedding: 1536 dims, {nonzero} non-zero values OK")
    cleanup(vl, sl, sid)
    vl.close()
    sl.close()


def test_similarity_search_returns_relevant_chunk():
    """Insert a chunk and verify similarity search retrieves it for a related query."""
    vl, sl = make_loaders()
    sid = sl.upsert_source(f"{TEST_PREFIX}Search Book", "Test Author", "book")

    chunk = make_chunk(
        "Prilepin's chart prescribes optimal rep ranges for each intensity zone. "
        "At 70-75% of 1RM, athletes should perform 18-24 total reps per session. "
        "Exceeding this volume leads to accumulated fatigue without additional strength gains.",
        topics=["prilepin", "volume", "programming"],
    )
    vl.load_chunks([chunk], source_id=sid)

    results = vl.similarity_search(
        "How many reps should I do at 70 percent of max?",
        top_k=5,
    )
    assert len(results) > 0, "Similarity search returned no results"

    # The inserted chunk should be the top result (it's the only one with this content)
    top = results[0]
    assert "prilepin" in top["content"].lower() or "prilepin" in top["raw_content"].lower(), (
        f"Expected Prilepin chunk to rank first, got: {top['raw_content'][:80]}"
    )
    assert top["similarity"] > 0.5, f"Expected similarity > 0.5, got {top['similarity']:.4f}"

    print(f"  similarity_search: top result similarity={top['similarity']:.4f} OK")
    cleanup(vl, sl, sid)
    vl.close()
    sl.close()


def test_similarity_search_with_filters():
    """Filtered search: chunk_type filter should narrow results correctly."""
    vl, sl = make_loaders()
    sid = sl.upsert_source(f"{TEST_PREFIX}Filter Book", "Test Author", "book")

    chunk = make_chunk(
        "Back squat training builds the posterior chain strength necessary "
        "for a strong clean recovery. Sets of 3-5 at 80% are common.",
        topics=["squat", "strength"],
    )
    # Use a valid enum value that differs from the default 'concept'
    chunk.metadata["chunk_type"] = "fault_correction"

    vl.load_chunks([chunk], source_id=sid)

    # `chunk_types=` is the hard filter similarity_search still offers for ad-hoc
    # queries; production retrieval uses preferred_chunk_types (RAG-H2).
    # Filter for 'methodology' — our chunk is 'fault_correction', should be excluded
    results_other = vl.similarity_search(
        "back squat strength training",
        top_k=5,
        chunk_types=["methodology"],
    )
    source_ids_in_results = [r["source_id"] for r in results_other]
    assert sid not in source_ids_in_results, (
        "chunk_type='methodology' filter should have excluded our 'fault_correction' chunk"
    )

    # Filter for fault_correction — should include our chunk
    results_match = vl.similarity_search(
        "back squat strength training",
        top_k=5,
        chunk_types=["fault_correction"],
    )
    source_ids = [r["source_id"] for r in results_match]
    assert sid in source_ids, "fault_correction filter should return our chunk"

    print("  chunk_type filter: methodology excluded, fault_correction included OK")
    cleanup(vl, sl, sid)
    vl.close()
    sl.close()


def test_load_with_run_logging():
    """load_chunks with run_id should write rows to ingestion_chunk_log."""
    vl, sl = make_loaders()
    sid = sl.upsert_source(f"{TEST_PREFIX}Run Log Book", "Test Author", "book")
    run_id = sl.create_run(sid, "/test/run_log.pdf", "runloghash456")

    chunk = make_chunk(
        "The turnover in the snatch must be aggressive. "
        "Athletes who are slow in the pull under often miss forward.",
        topics=["snatch", "technique"],
    )
    loaded = vl.load_chunks([chunk], source_id=sid, run_id=run_id, structured_loader=sl)
    assert loaded == 1

    cur = vl.conn.cursor()
    cur.execute(
        "SELECT count(*) FROM ingestion_chunk_log WHERE ingestion_run_id = %s",
        (run_id,),
    )
    count = cur.fetchone()[0]
    cur.close()
    assert count == 1, f"Expected 1 log entry, got {count}"

    print("  run logging: 1 chunk logged to ingestion_chunk_log OK")
    cleanup(vl, sl, sid)
    vl.close()
    sl.close()


def test_empty_content_chunks_skipped_before_embed():
    """Chunks with empty content are filtered out before the embedding API is called.

    Requires: live DB only — no OPENAI_API_KEY needed because the filter
    runs before _embed_batch and returns 0 without making any API call.
    """
    from unittest.mock import patch

    vl, sl = make_loaders()
    sid = sl.upsert_source(f"{TEST_PREFIX}Empty Chunk Book", "Test Author", "book")

    empty_chunk = Chunk(
        content="   ",   # whitespace only
        raw_content="",
        metadata={"chapter": "Ch1", "section_title": "", "chunk_type": "concept", "page_number": 1},
        token_count=0,
        topics=[],
        contains_specific_numbers=False,
        information_density="low",
    )

    embed_calls = []
    original_embed = vl._embed_batch
    def tracking_embed(texts):
        embed_calls.append(texts)
        return original_embed(texts)

    with patch.object(vl, "_embed_batch", side_effect=tracking_embed):
        loaded = vl.load_chunks([empty_chunk], source_id=sid)

    assert loaded == 0, f"Expected 0 chunks loaded for empty content, got {loaded}"
    assert len(embed_calls) == 0, (
        f"_embed_batch should not be called for empty chunks, was called {len(embed_calls)} time(s)"
    )

    cur = vl.conn.cursor()
    cur.execute("SELECT count(*) FROM knowledge_chunks WHERE source_id = %s", (sid,))
    count = cur.fetchone()[0]
    cur.close()
    assert count == 0, f"Expected no chunks stored for empty content, found {count}"

    print("  empty_chunk_filter: 0 loaded, embed not called, DB clean OK")
    cleanup(vl, sl, sid)
    vl.close()
    sl.close()


def test_mixed_empty_and_valid_chunks_only_valid_embedded():
    """When a batch has both empty and valid chunks, only valid ones are embedded and stored."""

    vl, sl = make_loaders()
    sid = sl.upsert_source(f"{TEST_PREFIX}Mixed Chunk Book", "Test Author", "book")

    valid_chunk = make_chunk(
        "The snatch pull develops explosive hip extension critical for the full snatch.",
        topics=["snatch", "pull_programming"],
    )
    empty_chunk = Chunk(
        content="",
        raw_content="",
        metadata={"chapter": "Ch1", "section_title": "", "chunk_type": "concept", "page_number": 1},
        token_count=0,
        topics=[],
        contains_specific_numbers=False,
        information_density="low",
    )

    loaded = vl.load_chunks([empty_chunk, valid_chunk], source_id=sid)

    assert loaded == 1, f"Expected 1 chunk loaded (valid only), got {loaded}"

    cur = vl.conn.cursor()
    cur.execute("SELECT count(*) FROM knowledge_chunks WHERE source_id = %s", (sid,))
    count = cur.fetchone()[0]
    cur.close()
    assert count == 1, f"Expected 1 chunk in DB, found {count}"

    print(f"  mixed_chunks: {loaded} loaded (empty skipped, valid stored) OK")
    cleanup(vl, sl, sid)
    vl.close()
    sl.close()


# ── Filtered HNSW recall (RAG-H5) ──────────────────────────────

_MIN_CORPUS_FOR_HNSW_TEST = 500  # needs a real corpus for the index to matter


def test_filtered_search_with_index_forced_matches_exact_counts():
    """RAG-H5: with the HNSW index forced (enable_seqscan=off), a filtered search must
    return the same number of rows as an exact scan — i.e. min(top_k, true matches).

    Without hnsw.iterative_scan the scan collects ef_search candidates and post-filters,
    so selective chunk_type + min_similarity predicates returned 0 rows on 46/60 probe
    queries. Query vectors are drawn from stored `concept` embeddings, so no OpenAI
    call is made. Skips when the DB holds too few chunks for the index to matter.
    """
    import psycopg2

    vl, _sl = make_loaders()
    truth = psycopg2.connect(Settings().database_url)  # separate session: seq scan = exact
    try:
        cur = vl.conn.cursor()
        cur.execute("SELECT count(*) FROM knowledge_chunks")
        if cur.fetchone()[0] < _MIN_CORPUS_FOR_HNSW_TEST:
            print("  SKIP: corpus too small for the HNSW index to be used")
            return
        cur.execute("SET enable_seqscan = off")
        cur.execute(
            "SELECT id, embedding FROM knowledge_chunks WHERE chunk_type = 'concept' ORDER BY id LIMIT 20"
        )
        probes = cur.fetchall()
        cur.close()

        tcur = truth.cursor()
        short = []
        for chunk_id, emb in probes:
            vl._embed = lambda _q, _e=emb: _e  # stored vector stands in for the query embedding
            results = vl.similarity_search(
                "unused", top_k=5, chunk_types=["fault_correction"], min_similarity=0.45
            )
            tcur.execute(
                """
                SELECT count(*) FROM knowledge_chunks
                WHERE chunk_type::text = 'fault_correction'
                  AND 1 - (embedding <=> %s::vector) >= 0.45
                """,
                (emb,),
            )
            expected = min(5, tcur.fetchone()[0])
            if len(results) != expected:
                short.append((chunk_id, len(results), expected))
        tcur.close()
        assert not short, f"filtered HNSW returned fewer rows than exact scan for {len(short)}/20 queries: {short[:5]}"
        print("  filtered HNSW (index forced): 20/20 queries match exact counts OK")
    finally:
        truth.close()
        vl.conn.rollback()
        vl.close()


# ── chunk_type soft preference (RAG-H2) ────────────────────────

def test_preferred_chunk_types_boosts_without_excluding():
    """RAG-H2, live: with a preference the search still returns top_k rows drawn
    from ALL types, results are ordered by score, and score = similarity + boost
    exactly for preferred types. Query vector comes from a stored embedding (no key)."""
    from shared.constants import CHUNK_TYPE_PREFERENCE_BOOST

    vl, _sl = make_loaders()
    try:
        cur = vl.conn.cursor()
        cur.execute("SELECT count(*) FROM knowledge_chunks")
        if cur.fetchone()[0] < _MIN_CORPUS_FOR_HNSW_TEST:
            print("  SKIP: corpus too small")
            return
        # A fault_correction chunk's neighbourhood mixes types, so the boost has
        # something to reorder; the query row itself (similarity 1.0) is boosted too.
        cur.execute("SELECT embedding FROM knowledge_chunks WHERE chunk_type = 'fault_correction' ORDER BY id LIMIT 1")
        emb = cur.fetchone()[0]
        cur.close()
        vl._embed = lambda _q: emb

        results = vl.similarity_search("unused", top_k=10, preferred_chunk_types=["fault_correction"], min_similarity=0.3)
        assert len(results) == 10, len(results)
        scores = [r["score"] for r in results]
        assert scores == sorted(scores, reverse=True), scores
        for r in results:
            expected = r["similarity"] + (CHUNK_TYPE_PREFERENCE_BOOST if r["chunk_type"] == "fault_correction" else 0)
            assert abs(r["score"] - expected) < 1e-9, (r["chunk_type"], r["similarity"], r["score"])
        boosted = sum(r["chunk_type"] == "fault_correction" for r in results)
        assert boosted >= 1, "expected at least the query chunk itself to be boosted"
        assert boosted < 10, "a preference must not exclude other types the way the old filter did"
        print(f"  preferred_chunk_types: 10 rows, types={sorted({r['chunk_type'] for r in results})}, boosted={boosted} OK")
    finally:
        vl.conn.rollback()
        vl.close()


# ── Hybrid search, live (RAG-M1) — needs the corpus + OPENAI_API_KEY ──────────

def test_hybrid_surfaces_exact_term_chunks():
    """A query naming a rare exact term must surface chunks containing it under
    hybrid fusion; dense-only ranking may or may not. Also checks the row shape."""
    vl, _sl = make_loaders()
    try:
        cur = vl.conn.cursor()
        cur.execute("SELECT count(*) FROM knowledge_chunks WHERE tsv @@ to_tsquery('english', 'prilepin')")
        lexical_hits = cur.fetchone()[0]
        cur.close()
        if lexical_hits == 0:
            print("  SKIP: no chunk mentions Prilepin in this DB")
            return
        results = vl.similarity_search("Prilepin table optimal reps per set", top_k=5, hybrid=True, min_similarity=0.3)
        assert results, "hybrid search returned nothing"
        assert all({"similarity", "lex_score", "rrf", "score"} <= set(r) for r in results)
        scores = [r["score"] for r in results]
        assert scores == sorted(scores, reverse=True)
        assert any("prilepin" in r["raw_content"].lower() for r in results), \
            [r["raw_content"][:60] for r in results]
        dense = vl.similarity_search("Prilepin table optimal reps per set", top_k=5, min_similarity=0.3)
        print(f"  hybrid: {sum('prilepin' in r['raw_content'].lower() for r in results)}/5 mention Prilepin "
              f"(dense-only: {sum('prilepin' in r['raw_content'].lower() for r in dense)}/5) OK")
    finally:
        vl.conn.rollback()
        vl.close()

# ── Index hygiene (RAG-L7) ─────────────────────────────────────

def test_content_hash_is_indexed_once():
    """The UNIQUE constraint's index is the only btree on content_hash."""
    vl, _sl = make_loaders()
    try:
        cur = vl.conn.cursor()
        cur.execute("SELECT indexname FROM pg_indexes WHERE tablename = 'knowledge_chunks' AND indexdef ~ 'content_hash'")
        names = sorted(r[0] for r in cur.fetchall())
        cur.close()
        assert names == ["knowledge_chunks_content_hash_key"], names
        print("  content_hash indexed once OK")
    finally:
        vl.close()

# ── Runner ─────────────────────────────────────────────────────

if __name__ == "__main__":
    tests = [
        test_load_single_chunk,
        test_dedup_skips_identical_chunk,
        test_embedding_is_nonzero,
        test_similarity_search_returns_relevant_chunk,
        test_similarity_search_with_filters,
        test_load_with_run_logging,
        test_empty_content_chunks_skipped_before_embed,
        test_mixed_empty_and_valid_chunks_only_valid_embedded,
        test_filtered_search_with_index_forced_matches_exact_counts,
        test_preferred_chunk_types_boosts_without_excluding,
        test_hybrid_surfaces_exact_term_chunks,
        test_content_hash_is_indexed_once,
    ]
    passed = failed = 0
    for test in tests:
        try:
            test()
            print(f"  PASS  {test.__name__}")
            passed += 1
        except Exception as e:
            print(f"  FAIL  {test.__name__}: {e}")
            import traceback

            traceback.print_exc()
            failed += 1
    print(f"\n{passed} passed, {failed} failed")
