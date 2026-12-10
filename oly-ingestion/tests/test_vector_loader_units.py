# tests/test_vector_loader_units.py
"""
No-key unit tests for VectorLoader pure helpers.

Covers the dedup partition behind I-M9 (single existing-hash lookup + intra-batch
dedup) and I-M5 (accurate skipped count). No DB or OPENAI_API_KEY needed.

Run: PYTHONUTF8=1 uv run pytest tests/test_vector_loader_units.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from loaders.vector_loader import VectorLoader

# chunk objects are opaque to the partitioner — plain strings stand in.

def test_partition_all_new():
    new, skipped = VectorLoader._partition_new_chunks(["a", "b"], ["h1", "h2"], set())
    assert skipped == 0
    assert [h for _, h in new] == ["h1", "h2"]


def test_partition_skips_existing_db_hashes():
    new, skipped = VectorLoader._partition_new_chunks(["a", "b"], ["h1", "h2"], {"h1"})
    assert skipped == 1
    assert [h for _, h in new] == ["h2"]


def test_partition_dedups_within_batch():
    # 3rd chunk duplicates the 1st within the same call — must be skipped so it
    # doesn't collide on the UNIQUE(content_hash) insert after embedding (I-M9).
    new, skipped = VectorLoader._partition_new_chunks(["a", "b", "a"], ["h1", "h2", "h1"], set())
    assert skipped == 1
    assert [h for _, h in new] == ["h1", "h2"]


def test_partition_all_duplicates_counts_all_skipped():
    # I-M5: a fully-duplicate batch reports the real skipped count, not 0.
    new, skipped = VectorLoader._partition_new_chunks(["a", "a", "a"], ["h1", "h1", "h1"], set())
    assert skipped == 2
    assert len(new) == 1


def test_partition_empty():
    new, skipped = VectorLoader._partition_new_chunks([], [], set())
    assert new == [] and skipped == 0


# ── HNSW query settings (RAG-H5) — mocked cursor, no DB ─────────────────────

def _loader_with_mock_cursor(fail_on_set: bool = False):
    """A VectorLoader with no DB/API: only the attributes similarity_search touches."""
    from unittest.mock import MagicMock

    import psycopg2

    vl = VectorLoader.__new__(VectorLoader)
    vl.settings = MagicMock(embedding_model="text-embedding-3-small")
    vl._hnsw_settings_supported = None
    vl._embed = lambda _q: [0.0, 0.0, 0.0]

    cur = MagicMock()
    cur.description = [("id",), ("content",)]
    cur.fetchall.return_value = []
    if fail_on_set:
        def _execute(sql, *args, **kwargs):
            if "set_config('hnsw.iterative_scan'" in sql:
                raise psycopg2.Error("unrecognized configuration parameter")
        cur.execute.side_effect = _execute
    vl.conn = MagicMock()
    vl.conn.cursor.return_value = cur
    return vl, cur


def _executed_sql(cur):
    return [c.args[0] for c in cur.execute.call_args_list]


def test_similarity_search_sets_iterative_scan_and_ef_search_before_select():
    """RAG-H5: both HNSW GUCs are set (transaction-local) before the SELECT runs."""
    from shared.constants import HNSW_EF_SEARCH, HNSW_ITERATIVE_SCAN

    vl, cur = _loader_with_mock_cursor()
    vl.similarity_search("q", top_k=5, chunk_types=["fault_correction"], min_similarity=0.45)

    sql = _executed_sql(cur)
    i_scan = next(i for i, s in enumerate(sql) if "set_config('hnsw.iterative_scan'" in s)
    i_ef = next(i for i, s in enumerate(sql) if "set_config('hnsw.ef_search'" in s)
    i_select = next(i for i, s in enumerate(sql) if "FROM knowledge_chunks" in s)
    assert i_scan < i_select and i_ef < i_select, sql
    assert cur.execute.call_args_list[i_scan].args[1] == (HNSW_ITERATIVE_SCAN,)
    assert cur.execute.call_args_list[i_ef].args[1] == (str(HNSW_EF_SEARCH),)
    assert vl._hnsw_settings_supported is True


def test_preferred_chunk_types_reranks_a_candidate_pool_instead_of_filtering():
    """RAG-H2: a preference takes a pure-similarity pool (index-friendly), adds the
    boost to preferred types and re-ranks — no chunk_type predicate in WHERE."""
    from shared.constants import (
        CHUNK_TYPE_PREFERENCE_BOOST,
        VECTOR_SEARCH_CANDIDATE_MULTIPLIER,
        VECTOR_SEARCH_MIN_CANDIDATES,
    )

    vl, cur = _loader_with_mock_cursor()
    vl.similarity_search("q", top_k=5, preferred_chunk_types=["periodization"], min_similarity=0.45)

    select_call = next(c for c in cur.execute.call_args_list if "FROM knowledge_chunks" in c.args[0])
    sql, params = select_call.args
    assert "WITH candidates AS" in sql and "AS score" in sql and "ORDER BY score DESC" in sql
    assert "chunk_type::text = ANY(%s)" in sql.split("SELECT c.*,")[1], "boost must be in the re-rank, not the WHERE"
    assert "chunk_type::text = ANY(%s)" not in sql.split("WITH candidates AS")[1].split(")")[0]
    pool = max(5 * VECTOR_SEARCH_CANDIDATE_MULTIPLIER, VECTOR_SEARCH_MIN_CANDIDATES)
    # no athlete_populations → the population penalty is 0
    assert params[-6:] == [pool, ["periodization"], CHUNK_TYPE_PREFERENCE_BOOST, [], 0.0, 5], params[-6:]


def test_population_penalty_demotes_other_populations_sources_in_the_pool():
    """RAGX-7: with athlete_populations, a chunk from a source written for a
    population the athlete is not in loses POPULATION_SOURCE_MISMATCH_PENALTY in
    the re-rank (never a WHERE filter); [] penalises every population source."""
    from shared.constants import POPULATION_SOURCE_MISMATCH_PENALTY

    vl, cur = _loader_with_mock_cursor()
    vl.similarity_search("q", top_k=5, preferred_chunk_types=["periodization"], athlete_populations={"masters"})
    sql, params = next(c for c in cur.execute.call_args_list if "FROM knowledge_chunks" in c.args[0]).args
    assert "LEFT JOIN sources s ON s.id = c.source_id" in sql
    assert "s.population IS NOT NULL AND NOT (s.population = ANY(%s))" in sql.split("SELECT c.*,")[1]
    assert "population" not in sql.split("WITH candidates AS")[1].split(")")[0]
    assert params[-3:] == [["masters"], POPULATION_SOURCE_MISMATCH_PENALTY, 5]

    # no chunk-type preference: the penalty alone still takes the pool path
    vl, cur = _loader_with_mock_cursor()
    vl.similarity_search("q", top_k=5, athlete_populations=[])
    sql, params = next(c for c in cur.execute.call_args_list if "FROM knowledge_chunks" in c.args[0]).args
    assert "WITH candidates AS" in sql and params[-3:] == [[], POPULATION_SOURCE_MISMATCH_PENALTY, 5]


def test_hard_chunk_types_filter_still_available():
    vl, cur = _loader_with_mock_cursor()
    vl.similarity_search("q", top_k=5, chunk_types=["fault_correction"])
    sql = next(c.args[0] for c in cur.execute.call_args_list if "FROM knowledge_chunks" in c.args[0])
    assert "WITH candidates" not in sql and "chunk_type::text = ANY(%s)" in sql


def test_similarity_search_survives_missing_hnsw_gucs():
    """RAG-H5: on pgvector < 0.8 the SET fails; the savepoint is rolled back, the
    SELECT still runs, and later calls skip the probe instead of re-failing."""
    vl, cur = _loader_with_mock_cursor(fail_on_set=True)
    vl.similarity_search("q", top_k=5)

    sql = _executed_sql(cur)
    assert any("ROLLBACK TO SAVEPOINT hnsw_cfg" in s for s in sql), sql
    assert any("FROM knowledge_chunks" in s for s in sql), sql
    assert vl._hnsw_settings_supported is False

    cur.execute.reset_mock()
    vl.similarity_search("q2", top_k=5)
    sql2 = _executed_sql(cur)
    assert not any("set_config" in s for s in sql2), "second call must not re-probe the GUC"
    assert any("FROM knowledge_chunks" in s for s in sql2)


def test_failed_search_rolls_back_and_keeps_iterative_scan():
    """BUG-2: a SELECT that raises once must not poison the connection or flip
    `_hnsw_settings_supported` — every search ends with a rollback, and the next
    one still sets the HNSW GUCs and runs its SELECT."""
    import psycopg2

    vl, cur = _loader_with_mock_cursor()
    failures = iter([psycopg2.OperationalError("canceling statement due to statement timeout")])

    def _execute(sql, *args, **kwargs):
        if "FROM knowledge_chunks" in sql:
            exc = next(failures, None)
            if exc is not None:
                raise exc
    cur.execute.side_effect = _execute

    try:
        vl.similarity_search("q1", top_k=5)
        raise AssertionError("expected the SQL error to propagate")
    except psycopg2.OperationalError:
        pass
    assert vl.conn.rollback.call_count == 1 and cur.close.call_count == 1
    assert vl._hnsw_settings_supported is True

    cur.execute.reset_mock(side_effect=False)
    assert vl.similarity_search("q2", top_k=5) == []
    sql = _executed_sql(cur)
    assert any("set_config('hnsw.iterative_scan'" in s for s in sql), sql
    assert any("FROM knowledge_chunks" in s for s in sql), sql
    assert vl.conn.rollback.call_count == 2            # a successful search ends its transaction too


def test_aborted_transaction_does_not_mark_hnsw_settings_unsupported():
    """BUG-2: only "unrecognized configuration parameter" means old pgvector. An
    InFailedSqlTransaction on SAVEPOINT propagates, is rolled back, and leaves the
    flag alone."""
    import psycopg2

    vl, cur = _loader_with_mock_cursor()
    vl._hnsw_settings_supported = True

    def _execute(sql, *args, **kwargs):
        if sql.startswith("SAVEPOINT"):
            raise psycopg2.InternalError("current transaction is aborted, commands ignored "
                                         "until end of transaction block")
    cur.execute.side_effect = _execute
    try:
        vl.similarity_search("q", top_k=5)
        raise AssertionError("expected the error to propagate")
    except psycopg2.InternalError:
        pass
    assert vl._hnsw_settings_supported is True
    assert vl.conn.rollback.call_count == 1
    assert not any("FROM knowledge_chunks" in s for s in _executed_sql(cur))


def test_missing_guc_detection_by_pgcode_or_message():
    import psycopg2

    assert VectorLoader._is_missing_guc_error(psycopg2.Error('unrecognized configuration parameter "hnsw.x"'))
    assert VectorLoader._is_missing_guc_error(psycopg2.Error('invalid configuration parameter name "hnsw.x"'))
    assert not VectorLoader._is_missing_guc_error(psycopg2.Error("current transaction is aborted"))
    assert not VectorLoader._is_missing_guc_error(psycopg2.OperationalError("server closed the connection"))


# ── Hybrid lexical + vector search (RAG-M1) ──────────────────────────────────

def test_lexical_tsquery_ors_deduped_alphanumeric_terms():
    q = "exercise selection for a snatch session with squat support at 70-80% intensity, snatch technique"
    ts = VectorLoader._lexical_tsquery(q)
    assert ts is not None
    terms = ts.split(" | ")
    assert "snatch" in terms and terms.count("snatch") == 1
    assert "squat" in terms and "technique" in terms
    # domain boilerplate present in every production query is dropped (no IDF in ts_rank_cd)
    assert not {"exercise", "selection", "session", "intensity", "support"} & set(terms), terms
    assert all(t.isalnum() and len(t) >= 3 for t in terms), terms
    assert VectorLoader._lexical_tsquery("70-80% @ 5x3") is None
    assert VectorLoader._lexical_tsquery("exercise selection for the session") is None


def test_hybrid_search_fuses_two_legs_with_rrf():
    """RAG-M1: with hybrid=True the SQL has a vector leg, a tsvector leg joined by
    FULL OUTER JOIN, reciprocal-rank fusion, the similarity floor on the vector
    leg only, and the chunk_type boost on the RRF scale."""
    from shared.constants import CHUNK_TYPE_PREFERENCE_BOOST_RRF, HYBRID_CANDIDATES_PER_LEG, RRF_K

    vl, cur = _loader_with_mock_cursor()
    vl.similarity_search("snatch pull prilepin", top_k=5, min_similarity=0.45,
                         preferred_chunk_types=["periodization"], hybrid=True)
    call = next(c for c in cur.execute.call_args_list if "FROM knowledge_chunks" in c.args[0])
    sql, params = call.args
    assert "WITH vec AS" in sql and "lex AS" in sql and "FULL OUTER JOIN" in sql
    assert "to_tsquery('english', %s)" in sql and "tsv @@ q" in sql
    vec_leg = sql.split("lex AS")[0]
    lex_leg = sql.split("lex AS")[1].split("fused AS")[0]
    assert ">= %s" in vec_leg and ">= %s" not in lex_leg, "min_similarity must apply to the vector leg only"
    assert "embedding_model = %s" in lex_leg, "metadata filters apply to both legs"
    assert params.count(HYBRID_CANDIDATES_PER_LEG) == 2 and params.count(RRF_K) == 2
    assert "snatch | pull | prilepin" in params
    assert params[-5:] == [["periodization"], CHUNK_TYPE_PREFERENCE_BOOST_RRF, [], 0.0, 5]


def test_hybrid_applies_the_population_penalty_on_the_rrf_scale():
    from shared.constants import POPULATION_SOURCE_MISMATCH_PENALTY_RRF

    sql, params = _hybrid_call(athlete_populations=["female", "masters"])
    assert "LEFT JOIN sources s ON s.id = k.source_id" in sql
    assert params[-3:] == [["female", "masters"], POPULATION_SOURCE_MISMATCH_PENALTY_RRF, 5]


def test_hybrid_falls_back_to_dense_when_query_has_no_terms():
    vl, cur = _loader_with_mock_cursor()
    vl.similarity_search("70% 5x3", top_k=5, hybrid=True)
    sql = next(c.args[0] for c in cur.execute.call_args_list if "FROM knowledge_chunks" in c.args[0])
    assert "lex AS" not in sql


def test_hybrid_off_by_default_keeps_dense_sql():
    vl, cur = _loader_with_mock_cursor()
    vl.similarity_search("snatch", top_k=5, preferred_chunk_types=["periodization"])
    sql = next(c.args[0] for c in cur.execute.call_args_list if "FROM knowledge_chunks" in c.args[0])
    assert "tsv" not in sql and "WITH candidates AS" in sql

# ── Query-embedding LRU (RAG-L2) ─────────────────────────────────────────────

def _embedding_loader(model="text-embedding-3-small"):
    """A loader whose embedder is a mock provider (loaders/embedders.Embedder shape)."""
    from unittest.mock import MagicMock

    vl = VectorLoader.__new__(VectorLoader)
    vl.settings = MagicMock(embedding_model=model, embedding_dim=1536)
    vl.embedder = MagicMock(provider="openai", model_name=model, dim=1536)
    vl.embedder.embed_query.return_value = [0.1, 0.2]
    return vl


def test_query_embedding_is_cached_per_text_and_model():
    vl = _embedding_loader()
    assert vl._embed("correcting early arm bend") == [0.1, 0.2]
    assert vl._embed("correcting early arm bend") == [0.1, 0.2]
    assert vl.embedder.embed_query.call_count == 1, "second identical query must hit the cache"
    vl._embed("a different query")
    assert vl.embedder.embed_query.call_count == 2
    vl.embedder.model_name = "text-embedding-3-large"      # model change → different key space
    vl._embed("correcting early arm bend")
    assert vl.embedder.embed_query.call_count == 3


def test_query_embedding_cache_is_bounded(monkeypatch):
    vl = _embedding_loader()
    monkeypatch.setattr(VectorLoader, "_QUERY_CACHE_MAX", 2)
    for q in ("q1", "q2", "q3"):
        vl._embed(q)
    assert len(vl._query_cache) == 2
    vl._embed("q1")   # evicted (oldest) → refetched
    assert vl.embedder.embed_query.call_count == 4

# ── Dedup provenance (RAG-L5) ────────────────────────────────────────────────

def _loading_loader(existing_rows):
    """A loader whose hash lookup returns `existing_rows` ([(hash, id), …])."""
    from unittest.mock import MagicMock

    from processors.chunker import Chunk

    vl = VectorLoader.__new__(VectorLoader)
    vl.settings = MagicMock(embedding_model="text-embedding-3-small", embedding_dim=1536)
    vl.batch_size = 50
    vl.last_skipped_count = 0
    vl._embed_batch = lambda texts: [[0.0, 0.0] for _ in texts]
    cur = MagicMock()
    cur.fetchall.return_value = existing_rows
    cur.fetchone.return_value = (999,)          # id of a newly inserted chunk
    vl.conn = MagicMock()
    vl.conn.cursor.return_value = cur
    return vl, cur, Chunk


def test_duplicate_chunk_records_provenance_for_the_second_source():
    import hashlib

    vl, cur, Chunk = _loading_loader([])
    dup = Chunk(content="[Source: A]" + chr(10) * 2 + "shared passage", raw_content="shared passage")
    h = hashlib.sha256(b"shared passage").hexdigest()
    cur.fetchall.return_value = [(h, 4242)]     # already embedded under another source
    loaded = vl.load_chunks([dup], source_id=77)
    assert loaded == 0 and vl.last_skipped_count == 1
    prov = [c for c in cur.executemany.call_args_list if "chunk_sources" in c.args[0]]
    assert prov and prov[0].args[1] == [(4242, 77)]
    assert not any("INSERT INTO knowledge_chunks" in c.args[0] for c in cur.execute.call_args_list)


def test_new_chunk_records_its_own_provenance_row():
    vl, cur, Chunk = _loading_loader([])
    vl.load_chunks([Chunk(content="[Source: A]" + chr(10) * 2 + "fresh text", raw_content="fresh text")], source_id=5)
    prov = [c for c in cur.executemany.call_args_list if "chunk_sources" in c.args[0]]
    assert prov and prov[-1].args[1] == [(999, 5)]

# ── Column widths (RAG-L8) ───────────────────────────────────────────────────

def test_chapter_and_section_titles_truncated_to_column_width():
    from shared.constants import CHUNK_TITLE_MAX_CHARS

    vl, cur, Chunk = _loading_loader([])
    long_title = "Week 1 " + "x" * 400
    chunk = Chunk(content="[Source: A]" + chr(10) * 2 + "body", raw_content="body",
                  metadata={"chapter": "Chapter " + "y" * 400, "section_title": long_title})
    vl.load_chunks([chunk], source_id=1)
    insert = next(c for c in cur.execute.call_args_list if "INSERT INTO knowledge_chunks" in c.args[0])
    params = insert.args[1]
    chapter, section = params[5], params[6]
    assert len(chapter) == CHUNK_TITLE_MAX_CHARS and len(section) == CHUNK_TITLE_MAX_CHARS
    assert section.startswith("Week 1 ")


# ── Weighted RRF fusion (AUD-3) ──────────────────────────────────────────────

def _hybrid_call(**kwargs):
    vl, cur = _loader_with_mock_cursor()
    vl.similarity_search("snatch pull prilepin", top_k=5, hybrid=True, **kwargs)
    return next(c for c in cur.execute.call_args_list if "FROM knowledge_chunks" in c.args[0]).args


def test_hybrid_fusion_weights_the_lexical_leg_only():
    """score = 1/(k + vec_rank) + w/(k + lex_rank): the weight multiplies the
    lexical term alone, and defaults to HYBRID_LEXICAL_WEIGHT."""
    from shared.constants import HYBRID_LEXICAL_WEIGHT, RRF_K

    sql, params = _hybrid_call()
    assert "coalesce(1.0 / (%s + v.rnk), 0) + coalesce(%s / (%s + l.rnk), 0)" in sql
    i = params.index("snatch | pull | prilepin")
    # lexical leg: tsquery, embedding_model filter, LIMIT; then k, weight, k
    assert params[i + 3:i + 6] == [RRF_K, HYBRID_LEXICAL_WEIGHT, RRF_K], params


def test_hybrid_fusion_overrides_per_call():
    sql, params = _hybrid_call(lexical_weight=0.3, rrf_k=20, candidates_per_leg=40)
    i = params.index("snatch | pull | prilepin")
    assert params[i + 3:i + 6] == [20, 0.3, 20], params
    assert params.count(40) == 2, "both legs take candidates_per_leg"


def test_lexical_weight_zero_skips_the_lexical_leg():
    vl, cur = _loader_with_mock_cursor()
    vl.similarity_search("snatch pull prilepin", top_k=5, hybrid=True, lexical_weight=0)
    sql = next(c.args[0] for c in cur.execute.call_args_list if "FROM knowledge_chunks" in c.args[0])
    assert "lex AS" not in sql and "tsv" not in sql
