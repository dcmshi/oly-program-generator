# tests/test_vector_loader_units.py
"""
No-key unit tests for VectorLoader pure helpers.

Covers the dedup partition behind I-M9 (single existing-hash lookup + intra-batch
dedup) and I-M5 (accurate skipped count). No DB or OPENAI_API_KEY needed.

Run: PYTHONUTF8=1 uv run pytest tests/test_vector_loader_units.py
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from loaders.vector_loader import VectorLoader


@pytest.fixture(autouse=True)
def _empty_query_cache():
    """The query-embedding cache is process-wide (PERF-3): start each test empty."""
    VectorLoader._query_cache.clear()
    yield
    VectorLoader._query_cache.clear()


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
    InFailedSqlTransaction on the settings statement propagates, is rolled back,
    and leaves the flag alone — on the first probe and once they are known to work."""
    import psycopg2

    def _execute(sql, *args, **kwargs):
        if sql.startswith("SAVEPOINT") or "set_config" in sql:
            raise psycopg2.InternalError("current transaction is aborted, commands ignored "
                                         "until end of transaction block")

    for known in (None, True):
        vl, cur = _loader_with_mock_cursor()
        vl._hnsw_settings_supported = known
        cur.execute.side_effect = _execute
        with pytest.raises(psycopg2.InternalError):
            vl.similarity_search("q", top_k=5)
        assert vl._hnsw_settings_supported is known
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


def test_query_embedding_cache_is_shared_by_loaders_and_threads():
    """PERF-3: a loader is built per run, so the next run's loader must find the
    last one's vectors; another provider or width is another key; a failed call
    caches nothing."""
    from concurrent.futures import ThreadPoolExecutor

    first, second = _embedding_loader(), _embedding_loader()
    first._embed("snatch session")
    assert second._embed("snatch session") == [0.1, 0.2]
    second.embedder.embed_query.assert_not_called()
    second.embedder.dim = 768
    second._embed("snatch session")
    second.embedder.provider = "local"
    second._embed("snatch session")
    assert second.embedder.embed_query.call_count == 2

    second.embedder.embed_query.side_effect = RuntimeError("down")
    with pytest.raises(RuntimeError):
        second._embed("never cached")
    second.embedder.embed_query.side_effect = None
    assert second._embed("never cached") == [0.1, 0.2]

    first._QUERY_CACHE_MAX = 8
    with ThreadPoolExecutor(8) as pool:
        assert all(v == [0.1, 0.2] for v in pool.map(lambda i: first._embed(f"q{i % 20}"), range(400)))
    assert len(VectorLoader._query_cache) <= 8


def test_warm_query_cache_embeds_only_what_is_missing_in_one_call():
    """PERF-4: a program's session queries go out together, and the searches
    then find them. A provider with its own query encoding is left alone."""
    from loaders.embedders import Embedder

    class _Plain(Embedder):
        provider = "openai"
        calls: list[list[str]] = []

        def embed_documents(self, texts):
            self.calls.append(list(texts))
            return [[float(len(t))] for t in texts]

    class _WithInstruction(_Plain):
        def embed_query(self, text):
            return [0.5]

    vl = VectorLoader.__new__(VectorLoader)
    vl.embedder = _Plain("m", 1)
    assert vl._embed("a") == [1.0]
    assert vl.warm_query_cache(["a", "bb", "ccc", "bb"]) == 2
    assert _Plain.calls == [["a"], ["bb", "ccc"]]
    assert vl._embed("ccc") == [3.0] and vl.warm_query_cache(["a", "bb"]) == 0
    assert len(_Plain.calls) == 2, "every query was served from the cache"

    vl.embedder = _WithInstruction("n", 1)
    assert vl.warm_query_cache(["a"]) == 0 and len(_Plain.calls) == 2
    assert vl._embed("a") == [0.5]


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
    next_id = 999                               # id of the first newly inserted chunk

    def _execute(sql, params=None):
        """A chunk INSERT answers RETURNING id, content_hash — in reverse row
        order, because Postgres promises none."""
        nonlocal next_id
        if "INSERT INTO knowledge_chunks" in sql:
            hashes = params[2::13]
            cur.fetchall.return_value = [(next_id + n, h) for n, h in enumerate(hashes)][::-1]
            next_id += len(hashes)
    cur.execute.side_effect = _execute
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
    prov = [c for c in cur.execute.call_args_list if "INTO chunk_sources" in c.args[0]]
    assert len(prov) == 1 and prov[0].args[1] == (4242, 77) and "ON CONFLICT DO NOTHING" in prov[0].args[0]
    assert not any("INSERT INTO knowledge_chunks" in c.args[0] for c in cur.execute.call_args_list)


def test_new_chunk_records_its_own_provenance_row():
    vl, cur, Chunk = _loading_loader([])
    vl.load_chunks([Chunk(content="[Source: A]" + chr(10) * 2 + "fresh text", raw_content="fresh text")], source_id=5)
    prov = [c for c in cur.execute.call_args_list if "INTO chunk_sources" in c.args[0]]
    assert len(prov) == 1 and prov[0].args[1] == (999, 5)


# ── Batched inserts (PERF-24) ────────────────────────────────────────────────

def _numbered_chunks(Chunk, n):
    return [Chunk(content=f"[Source: A] text {i}", raw_content=f"text {i}",
                  metadata={"page_number": i, "section_title": f"S{i}", "chunk_type": "concept"}) for i in range(n)]


def test_chunks_insert_one_statement_per_commit_batch():
    """Five chunks at batch_size 2: three INSERTs, three provenance statements,
    a commit after each pair and the batch's log rows after its commit. Every id
    is matched to its chunk by hash, whatever order RETURNING answers in."""
    import hashlib
    from unittest.mock import MagicMock, call

    vl, cur, Chunk = _loading_loader([])
    vl.batch_size = 2
    order = MagicMock()
    order.attach_mock(cur.execute, "execute")
    order.attach_mock(vl.conn.commit, "commit")
    sl = MagicMock()
    order.attach_mock(sl.log_chunks, "log")
    assert vl.load_chunks(_numbered_chunks(Chunk, 5), source_id=7, run_id=3, structured_loader=sl) == 5

    steps = []
    for name, args, _kw in order.mock_calls:
        if name == "execute":
            steps.append("lookup" if "SELECT content_hash" in args[0]
                         else "chunks" if "INTO knowledge_chunks" in args[0] else "sources")
        elif name in ("commit", "log"):
            steps.append(name)
    assert steps == ["lookup"] + ["chunks", "sources", "commit", "log"] * 3

    inserts = [c.args for c in cur.execute.call_args_list if "INTO knowledge_chunks" in c.args[0]]
    assert [sql.count("(%s") for sql, _p in inserts] == [2, 2, 1]
    assert all(sql.count("%s") == len(params) for sql, params in inserts)
    assert [h for _s, p in inserts for h in p[2::13]] == [hashlib.sha256(f"text {i}".encode()).hexdigest() for i in range(5)]
    prov = [c.args[1] for c in cur.execute.call_args_list if "INTO chunk_sources" in c.args[0]]
    assert prov == [(999, 7, 1000, 7), (1001, 7, 1002, 7), (1003, 7)]
    assert sl.log_chunks.call_args_list == [
        call(3, [(999, 0, "S0", "concept"), (1000, 1, "S1", "concept")]),
        call(3, [(1001, 2, "S2", "concept"), (1002, 3, "S3", "concept")]),
        call(3, [(1003, 4, "S4", "concept")]),
    ]


def test_only_new_chunks_are_embedded_and_duplicates_still_get_provenance():
    import hashlib

    vl, cur, Chunk = _loading_loader([(hashlib.sha256(b"text 1").hexdigest(), 4242)])
    embedded = []
    vl._embed_batch = lambda texts: embedded.extend(texts) or [[0.0, 0.0] for _ in texts]
    chunks = _numbered_chunks(Chunk, 3)
    assert vl.load_chunks([*chunks, chunks[0]], source_id=7) == 2      # text 1 stored, text 0 repeated
    assert vl.last_skipped_count == 2 and embedded == ["[Source: A] text 0", "[Source: A] text 2"]
    prov = [c.args[1] for c in cur.execute.call_args_list if "INTO chunk_sources" in c.args[0]]
    assert prov == [(4242, 7), (999, 7, 1000, 7)]


def test_vectors_embedded_ahead_are_stored_without_a_second_call():
    """PERF-19: `embed_new_chunks` embeds what several sections hold in one call
    — nothing stored, repeated or empty — and `load_chunks(vectors=…)` embeds
    only what is missing from it."""
    import hashlib

    vl, cur, Chunk = _loading_loader([(hashlib.sha256(b"text 1").hexdigest(), 4242)])
    calls = []
    vl._embed_batch = lambda texts: calls.append(texts) or [[float(t[-1]), 0.0] for t in texts]
    chunks = _numbered_chunks(Chunk, 3)
    vectors = vl.embed_new_chunks([*chunks, chunks[0], Chunk(content=" ", raw_content="blank")])
    assert calls == [["[Source: A] text 0", "[Source: A] text 2"]]
    assert sorted(v[0] for v in vectors.values()) == [0.0, 2.0]
    assert not any("INSERT" in c.args[0] for c in cur.execute.call_args_list)

    cur.fetchall.return_value = []
    assert vl.load_chunks([chunks[0], chunks[2]], source_id=7, vectors=vectors) == 2
    assert len(calls) == 1                                                   # nothing embedded twice
    insert = next(c.args[1] for c in cur.execute.call_args_list if "INTO knowledge_chunks" in c.args[0])
    assert insert[3::13] == [[0.0, 0.0], [2.0, 0.0]]                       # each chunk got its own vector
    cur.fetchall.return_value = []
    assert vl.load_chunks(_numbered_chunks(Chunk, 4)[2:], source_id=7, vectors=vectors) == 2
    assert calls[1:] == [["[Source: A] text 3"]]


def test_a_failed_batch_keeps_the_committed_ones_and_does_not_commit():
    """The caller rolls the section back (SectionProcessor.rollback): batches
    already committed stay and are logged, the failed one is neither."""
    from unittest.mock import MagicMock

    vl, cur, Chunk = _loading_loader([])
    vl.batch_size = 2
    answer, inserts = cur.execute.side_effect, []

    def _second_insert_fails(sql, params=None):
        if "INTO knowledge_chunks" in sql:
            inserts.append(params)
            if len(inserts) == 2:
                raise RuntimeError("value too long")
        answer(sql, params)
    cur.execute.side_effect = _second_insert_fails
    sl = MagicMock()
    with pytest.raises(RuntimeError, match="value too long"):
        vl.load_chunks(_numbered_chunks(Chunk, 5), source_id=7, run_id=3, structured_loader=sl)
    assert vl.conn.commit.call_count == 1 and sl.log_chunks.call_count == 1


def test_an_insert_that_returns_too_few_ids_raises():
    vl, cur, Chunk = _loading_loader([])
    cur.execute.side_effect = None              # fetchall keeps answering []
    with pytest.raises(RuntimeError, match="no id for 1 of 1"):
        vl.load_chunks(_numbered_chunks(Chunk, 1), source_id=7)
    vl.conn.commit.assert_not_called()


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


# ── HNSW settings once known to work (PERF-6), savepoint fallback (TEST-30) ──

def test_known_hnsw_settings_go_in_one_statement_without_a_savepoint():
    from shared.constants import HNSW_EF_SEARCH, HNSW_ITERATIVE_SCAN

    vl, cur = _loader_with_mock_cursor()
    vl.similarity_search("q", top_k=5)
    assert [s for s in _executed_sql(cur) if "SAVEPOINT" in s] == ["SAVEPOINT hnsw_cfg", "RELEASE SAVEPOINT hnsw_cfg"]

    cur.execute.reset_mock()
    vl.similarity_search("q", top_k=5)
    settings, select = cur.execute.call_args_list
    assert "'hnsw.iterative_scan', %s, true" in settings.args[0] and "'hnsw.ef_search', %s, true" in settings.args[0]
    assert settings.args[1] == (HNSW_ITERATIVE_SCAN, str(HNSW_EF_SEARCH))
    assert "FROM knowledge_chunks" in select.args[0]
    assert vl.conn.rollback.call_count == 2


def test_missing_guc_after_a_passing_probe_falls_back_and_still_searches():
    """An old pgvector that isn't loaded in the backend yet lets the first
    set_config pass; when a later one fails, the aborted transaction is rolled
    back before the SELECT and the settings aren't tried again."""
    vl, cur = _loader_with_mock_cursor(fail_on_set=True)
    vl._hnsw_settings_supported = True
    fails, rollbacks_at_select = cur.execute.side_effect, []

    def _execute(sql, *args, **kwargs):
        if "FROM knowledge_chunks" in sql:
            rollbacks_at_select.append(vl.conn.rollback.call_count)
        fails(sql, *args, **kwargs)
    cur.execute.side_effect = _execute
    assert vl.similarity_search("q", top_k=5) == []
    assert vl._hnsw_settings_supported is False and rollbacks_at_select == [1]
    assert vl.conn.rollback.call_count == 2

    cur.execute.reset_mock()
    vl.similarity_search("q", top_k=5)
    assert not any("set_config" in s for s in _executed_sql(cur))


@pytest.mark.parametrize("pgcode, missing", [("42704", True), ("42602", True), ("57014", False), ("25P02", False)])
def test_only_the_missing_setting_codes_mark_iterative_scan_unsupported(pgcode, missing):
    import psycopg2

    class PgError(psycopg2.Error):
        pass
    PgError.pgcode = pgcode

    vl, cur = _loader_with_mock_cursor()

    def _execute(sql, *args, **kwargs):
        if "set_config" in sql:
            raise PgError("some server message")
    cur.execute.side_effect = _execute
    if missing:
        assert vl.similarity_search("q", top_k=5) == []
        assert vl._hnsw_settings_supported is False
        assert "ROLLBACK TO SAVEPOINT hnsw_cfg" in _executed_sql(cur)
    else:
        with pytest.raises(PgError):
            vl.similarity_search("q", top_k=5)
        assert vl._hnsw_settings_supported is None
    assert vl.conn.rollback.call_count == 1 and cur.close.call_count == 1


def test_a_failed_rollback_does_not_hide_the_results():
    import psycopg2

    vl, cur = _loader_with_mock_cursor()
    cur.fetchall.return_value = [(1, "text")]
    vl.conn.rollback.side_effect = psycopg2.InterfaceError("connection already closed")
    assert vl.similarity_search("q", top_k=5) == [{"id": 1, "content": "text"}]


def test_similarity_floor_and_type_preference_together():
    """The floor filters the candidate pool on raw similarity; the boost only
    re-ranks what passed it. Parameters stay in placeholder order."""
    from shared.constants import CHUNK_TYPE_PREFERENCE_BOOST, VECTOR_SEARCH_MIN_CANDIDATES

    vl, cur = _loader_with_mock_cursor()
    vl.similarity_search("q", top_k=2, preferred_chunk_types=["periodization"], min_similarity=0.45, topics=["snatch"])
    sql, params = _search_call(cur)
    pool, rerank = sql.split("SELECT c.*,")
    assert "1 - (embedding <=> %s::vector) >= %s" in pool and ">= %s" not in rerank
    q = [0.0, 0.0, 0.0]
    assert params == [q, "text-embedding-3-small", ["snatch"], q, 0.45, q, VECTOR_SEARCH_MIN_CANDIDATES,
                      ["periodization"], CHUNK_TYPE_PREFERENCE_BOOST, [], 0.0, 2]
    assert sql.count("%s") == len(params)


# ── Predicates every ranking query carries (TEST-5) ──────────────────────────

def _search_call(cur):
    return next(c for c in cur.execute.call_args_list if "FROM knowledge_chunks" in c.args[0]).args


@pytest.mark.parametrize("kwargs", [
    {},
    {"preferred_chunk_types": ["periodization"], "min_similarity": 0.45},
    {"athlete_populations": []},
    {"chunk_types": ["concept"]},
])
def test_dense_search_excludes_quarantined_rows_and_other_embedding_models(kwargs):
    vl, cur = _loader_with_mock_cursor()
    vl.similarity_search("q", top_k=5, **kwargs)
    sql, params = _search_call(cur)
    where = sql.split("WHERE", 1)[1].split("ORDER BY")[0]
    assert "NOT quarantined" in where and "embedding_model = %s" in where
    assert params[1] == "text-embedding-3-small"


def test_both_hybrid_legs_exclude_quarantined_rows_and_other_embedding_models():
    sql, params = _hybrid_call(min_similarity=0.45)
    vec, rest = sql.split("lex AS")
    lex = rest.split("fused AS")[0]
    for leg in (vec, lex):
        where = leg.split("WHERE", 1)[1].split("ORDER BY")[0]
        assert "NOT quarantined" in where and "embedding_model = %s" in where, leg
    assert params.count("text-embedding-3-small") == 2


def test_vector_distance_queries_live_only_in_the_vector_loader():
    """Any other query ranking by distance would miss iterative_scan, the
    quarantine and the embedding_model filter — go through similarity_search."""
    import os
    import re

    repo = Path(__file__).parent.parent.parent
    allowed = {"oly-ingestion/loaders/vector_loader.py"}
    skip = {".venv", "tests", "__pycache__", "node_modules", "sources", "logs"}
    found = set()
    for top in ("oly-ingestion", "oly-agent", "shared"):
        for folder, dirs, files in os.walk(repo / top):
            dirs[:] = [d for d in dirs if d not in skip]
            for name in files:
                path = Path(folder) / name
                if name.endswith(".py") and re.search(r"<=>|embedding\s*<[-#+]>", path.read_text(encoding="utf-8")):
                    found.add(path.relative_to(repo).as_posix())
    assert found == allowed
