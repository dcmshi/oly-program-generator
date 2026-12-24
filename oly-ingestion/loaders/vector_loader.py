# loaders/vector_loader.py
"""
Loads processed chunks into pgvector with embeddings.

Handles:
- Embedding generation through loaders/embedders.py (OpenAI, an OpenAI-compatible server, or a local model)
- Batch inserts with configurable commit size
- Deduplication: skips chunks whose content hash already exists
- Similarity search with pre-filtering for the downstream agent
"""

import logging
import re
import threading
from collections import OrderedDict
from collections.abc import Collection, Mapping
from contextlib import closing
from typing import Any

import psycopg2
from pgvector.psycopg2 import register_vector
from processors.chunker import Chunk
from processors.tokens import truncate_to_tokens

from shared.constants import (
    CHUNK_TITLE_MAX_CHARS,
    CHUNK_TYPE_PREFERENCE_BOOST,
    CHUNK_TYPE_PREFERENCE_BOOST_RRF,
    EMBED_MAX_TOKENS,
    HNSW_EF_SEARCH,
    HNSW_ITERATIVE_SCAN,
    HYBRID_CANDIDATES_PER_LEG,
    HYBRID_LEXICAL_WEIGHT,
    POPULATION_SOURCE_MISMATCH_PENALTY,
    POPULATION_SOURCE_MISMATCH_PENALTY_RRF,
    RRF_K,
    VECTOR_SEARCH_CANDIDATE_MULTIPLIER,
    VECTOR_SEARCH_MIN_CANDIDATES,
)
from shared.hashing import content_hash

logger = logging.getLogger(__name__)


def cap_embedding_inputs(texts: list[str]) -> list[str]:
    """Each stored chunk's text capped at EMBED_MAX_TOKENS for embedding.

    The cap is by TOKENS (RAG-M2) — the old 30k-char cap assumed ~4
    chars/token, which numeric notation breaks. An oversized chunk loses its
    tail but is still embedded — better than dropping it. Every path that writes
    a chunk's embedding (load_chunks, reembed.py, normalize_rep_notation.py)
    runs its texts through here before `_embed_batch` (BUG-21).
    """
    capped = [truncate_to_tokens(t, EMBED_MAX_TOKENS) for t in texts]
    over = sum(1 for t, c in zip(texts, capped, strict=True) if c != t)
    if over:
        logger.warning(f"  Truncated {over} oversized chunk(s) to {EMBED_MAX_TOKENS} tokens for embedding")
    return capped


def _values_sql(columns: int, rows: int) -> str:
    """The `(%s, %s), (%s, %s)` placeholder list of a multi-row VALUES."""
    return ", ".join(["(" + ", ".join(["%s"] * columns) + ")"] * rows)


# Query vectors by (provider, model, dim, text), shared by every VectorLoader in
# the process: the web worker builds a loader per run, so a per-loader cache made
# each resume, regenerate and repair embed the same queries again (PERF-3).
_QUERY_CACHE: OrderedDict[tuple[str, str, int, str], list[float]] = OrderedDict()
_QUERY_CACHE_LOCK = threading.Lock()


class VectorLoader:
    def __init__(self, settings):
        self.settings = settings
        self.conn = psycopg2.connect(settings.database_url)
        register_vector(self.conn)
        self.batch_size = settings.batch_size
        # None = not yet probed; False = this pgvector has no hnsw.iterative_scan
        # (pre-0.8), so skip the SET on later calls instead of erroring each time.
        self._hnsw_settings_supported: bool | None = None

        # Embedding backend behind one interface (loaders/embedders.py):
        # EMBEDDING_PROVIDER = openai | openai_compat | local. The loader never
        # calls an embedding API itself.
        from loaders.embedders import make_embedder
        self.embedder = make_embedder(settings)
        self.last_skipped_count = 0  # dedup-skip count from the most recent load_chunks call

    @staticmethod
    def _record_chunk_sources(cursor, pairs: list[tuple[int, int]]) -> None:
        """Insert (chunk_id, source_id) provenance rows; duplicates are no-ops (RAG-L5)."""
        cursor.execute(
            f"INSERT INTO chunk_sources (chunk_id, source_id) VALUES {_values_sql(2, len(pairs))} ON CONFLICT DO NOTHING",
            tuple(value for pair in pairs for value in pair),
        )

    def _insert_chunks(self, cursor, rows: list[tuple[Chunk, str, list[float]]], source_id: int) -> dict[str, int]:
        """Insert (chunk, content_hash, embedding) rows in one statement and
        return {content_hash: new id}. Ids are matched by hash (UNIQUE), because
        Postgres doesn't promise the order of RETURNING."""
        params: list[Any] = []
        for chunk, digest, embedding in rows:
            params += [
                chunk.content,
                chunk.raw_content,
                digest,
                embedding,
                source_id,
                # VARCHAR(300): a long heading line that matched a section-break
                # regex raised StringDataRightTruncation and lost the whole
                # section to the section-level handler (RAG-L8)
                (chunk.metadata.get("chapter") or "")[:CHUNK_TITLE_MAX_CHARS],
                (chunk.metadata.get("section_title") or "")[:CHUNK_TITLE_MAX_CHARS],
                chunk.metadata.get("chunk_type", "concept"),
                chunk.topics or [],
                chunk.information_density,
                chunk.contains_specific_numbers,
                self.settings.embedding_model,  # which vector space this row lives in (RAG-M8)
                chunk.metadata.get("context_prefix"),  # LLM-written retrieval context (RAG-M3)
            ]
        cursor.execute(
            f"""
            INSERT INTO knowledge_chunks
                (content, raw_content, content_hash, embedding,
                 source_id, chapter, section,
                 chunk_type, topics,
                 information_density, contains_specific_numbers,
                 embedding_model, context_prefix)
            VALUES {_values_sql(13, len(rows))}
            RETURNING id, content_hash
            """,
            params,
        )
        ids = {digest: chunk_id for chunk_id, digest in cursor.fetchall()}
        missing = [h for _c, h, _e in rows if h not in ids]
        if missing:
            raise RuntimeError(f"INSERT INTO knowledge_chunks returned no id for {len(missing)} of {len(rows)} rows")
        return ids

    @staticmethod
    def _partition_new_chunks(chunks, hashes, existing):
        """Split (chunk, hash) pairs into (new_chunks, skipped_count).

        A chunk is skipped if its content hash is already in the DB (`existing`)
        or has already appeared earlier in THIS batch — the intra-batch check
        prevents two identical chunks from both passing and then colliding on the
        UNIQUE(content_hash) insert (I-M9). Pure/static so it's unit-testable
        without a DB or embedding client.
        """
        new_chunks: list[tuple[Chunk, str]] = []  # (chunk, content_hash)
        seen_in_batch: set[str] = set()
        skipped = 0
        for chunk, digest in zip(chunks, hashes, strict=True):
            if digest in existing or digest in seen_in_batch:
                skipped += 1
            else:
                seen_in_batch.add(digest)
                new_chunks.append((chunk, digest))
        return new_chunks, skipped

    @staticmethod
    def _stored_ids(cursor, hashes: list[str]) -> dict[str, int]:
        """{content_hash: id} of the hashes already in knowledge_chunks — one
        round trip, not one SELECT per chunk."""
        if not hashes:
            return {}
        cursor.execute("SELECT content_hash, id FROM knowledge_chunks WHERE content_hash = ANY(%s)", (hashes,))
        return {row[0]: row[1] for row in cursor.fetchall()}

    def embed_new_chunks(self, chunks: list[Chunk]) -> dict[str, list[float]]:
        """{content_hash: vector} for the chunks `load_chunks` would store.

        For a caller holding the chunks of several sections: embed them together,
        then pass the result to each section's `load_chunks(vectors=…)`, so many
        small sections share one API call (PERF-19). Stores nothing."""
        hashes = [content_hash(c.raw_content) for c in chunks]
        with closing(self.conn.cursor()) as cursor:
            existing = set(self._stored_ids(cursor, hashes))
        new, _skipped = self._partition_new_chunks(chunks, hashes, existing)
        new = [(chunk, h) for chunk, h in new if chunk.content.strip()]
        if not new:
            return {}
        vectors = self._embed_batch(cap_embedding_inputs([chunk.content for chunk, _ in new]))
        return {h: vec for (_chunk, h), vec in zip(new, vectors, strict=True)}

    def load_chunks(
        self,
        chunks: list[Chunk],
        source_id: int,
        run_id: int | None = None,
        structured_loader=None,
        vectors: Mapping[str, list[float]] | None = None,
    ) -> int:
        """Embed and store chunks in pgvector.

        Uses batch embedding (multiple texts per API call) for efficiency.
        A 300-page book produces ~200-300 chunks, so 2-3 API calls total
        instead of 200-300 individual calls.

        Args:
            chunks: Processed Chunk objects from the SemanticChunker.
            source_id: FK to the sources table.
            run_id: Optional ingestion run ID for chunk logging/rollback support.
            structured_loader: Required if run_id is provided (used to log chunks).
            vectors: Embeddings already computed by `embed_new_chunks`, by content
                hash; a chunk missing there is embedded here.

        Returns:
            Number of chunks loaded (excludes duplicates).
        """
        cursor = self.conn.cursor()
        loaded = 0
        skipped = 0
        self.last_skipped_count = 0  # exposed so callers can track dedup stats

        # Step 1: Filter out duplicates before hitting the embedding API.
        # One round-trip for all existing hashes (not one SELECT per chunk), plus
        # a local set so two identical chunks WITHIN this call don't both pass the
        # DB check and then collide on the UNIQUE(content_hash) INSERT after
        # embeddings were already paid for (I-M9).
        hashes = [content_hash(c.raw_content) for c in chunks]
        existing_ids = self._stored_ids(cursor, hashes)
        existing = set(existing_ids)

        new_chunks, skipped = self._partition_new_chunks(chunks, hashes, existing)

        # Provenance for duplicates (RAG-L5): the text already lives in another
        # source's chunk — record that THIS source contains it too, otherwise the
        # second source silently loses every shared passage.
        dup_pairs = {(existing_ids[h], source_id) for h in hashes if h in existing_ids}
        if dup_pairs:
            self._record_chunk_sources(cursor, sorted(dup_pairs))
            self.conn.commit()

        # Set for ALL return paths (was only set on the success path, so a
        # fully-deduped section reported 0 skipped — I-M5).
        self.last_skipped_count = skipped
        if skipped:
            logger.info(f"  Skipped {skipped} duplicate chunks (pre-embedding filter)")

        if not new_chunks:
            logger.info("  No new chunks to embed")
            cursor.close()
            return 0

        # Filter out chunks with empty content — OpenAI rejects empty strings.
        empty_count = sum(1 for chunk, _ in new_chunks if not chunk.content.strip())
        if empty_count:
            logger.warning(f"  Skipped {empty_count} chunk(s) with empty content (would cause API error)")
            new_chunks = [(chunk, h) for chunk, h in new_chunks if chunk.content.strip()]
        if not new_chunks:
            cursor.close()
            return 0

        # Step 2: Batch embed all new chunks (capped at the model's input limit).
        known = dict(vectors or {})
        missing = [(chunk, h) for chunk, h in new_chunks if h not in known]
        if missing:
            fresh = self._embed_batch(cap_embedding_inputs([chunk.content for chunk, _ in missing]))
            known.update(zip((h for _chunk, h in missing), fresh, strict=True))

        # Step 3: Insert chunks with their embeddings, one statement per commit
        # batch (PERF-24). The log rows go in after the commit: they are written on
        # the structured loader's connection, which can't see the FK target before.
        rows = [(chunk, h, known[h]) for chunk, h in new_chunks]
        for start in range(0, len(rows), self.batch_size):
            batch = rows[start:start + self.batch_size]
            ids = self._insert_chunks(cursor, batch, source_id)
            self._record_chunk_sources(cursor, [(ids[h], source_id) for _c, h, _v in batch])
            self.conn.commit()
            loaded += len(batch)
            if loaded < len(rows):
                logger.info(f"  Committed batch: {loaded} chunks loaded so far")
            if run_id is not None and structured_loader is not None:
                structured_loader.log_chunks(run_id, [
                    (
                        ids[h],
                        chunk.metadata.get("page_number"),
                        (chunk.metadata.get("section_title") or "")[:CHUNK_TITLE_MAX_CHARS] or None,
                        chunk.metadata.get("chunk_type"),
                    )
                    for chunk, h, _v in batch
                ])
        cursor.close()
        self.last_skipped_count = skipped
        logger.info(f"  Loaded {loaded} chunks into knowledge_chunks")
        return loaded

    def _embed_batch(self, texts: list[str]) -> list[list[float]]:
        """Embed many texts through the configured provider (batching and
        retries live in the provider). Vectors arrive fitted to embedding_dim."""
        return self.embedder.embed_documents(texts)

    _QUERY_CACHE_MAX = 512  # distinct query strings kept per process
    _query_cache = _QUERY_CACHE

    def _embed(self, text: str) -> list[float]:
        """Embed a single text for query-time search, with a process-wide LRU.

        Production queries are fixed templates (`build_session_query`,
        `build_fault_query`, `build_limiter_query`), so the same strings recur
        across sessions, programs and eval runs in the long-lived worker; caching
        by (provider, model, dim, text) removes those repeat API calls and makes
        repeated evals deterministic (RAG-L2). Keyed on the model so a settings
        change can never serve a vector from another embedding space. The lock
        isn't held during the API call: two threads missing on one query at once
        both embed it. Callers must not modify the returned list.
        """
        key = (self.embedder.provider, self.embedder.model_name, self.embedder.dim, text)
        with _QUERY_CACHE_LOCK:
            cached = _QUERY_CACHE.get(key)
            if cached is not None:
                _QUERY_CACHE.move_to_end(key)
                return cached
        vector = self.embedder.embed_query(text)
        self._cache_query_vector(key, vector)
        return vector

    def _cache_query_vector(self, key: tuple[str, str, int, str], vector: list[float]) -> None:
        with _QUERY_CACHE_LOCK:
            _QUERY_CACHE[key] = vector
            _QUERY_CACHE.move_to_end(key)
            while len(_QUERY_CACHE) > self._QUERY_CACHE_MAX:
                _QUERY_CACHE.popitem(last=False)

    def warm_query_cache(self, texts: list[str]) -> int:
        """Embed the texts `_embed` has no vector for in one `embed_documents`
        call and cache them (PERF-4); returns how many were embedded. A provider
        with its own query encoding (`embed_query` overridden: the local
        models' query instruction) is left alone — a document vector is not its
        query vector."""
        from loaders.embedders import Embedder

        if type(self.embedder).embed_query is not Embedder.embed_query:
            return 0
        keys = {t: (self.embedder.provider, self.embedder.model_name, self.embedder.dim, t) for t in texts}
        with _QUERY_CACHE_LOCK:
            missing = [t for t, key in keys.items() if key not in _QUERY_CACHE]
        missing = missing[:self._QUERY_CACHE_MAX]        # more would evict each other
        if not missing:
            return 0
        for text, vector in zip(missing, self.embedder.embed_documents(missing), strict=True):
            self._cache_query_vector(keys[text], vector)
        return len(missing)

    def _apply_hnsw_query_settings(self, cursor) -> None:
        """Set the HNSW scan knobs for the current transaction (RAG-H5).

        A filtered HNSW scan collects ``hnsw.ef_search`` candidates and only then
        applies the WHERE clause, so a selective ``chunk_type`` + ``min_similarity``
        filter can return fewer than ``top_k`` rows — or none — while good matches
        exist just outside the candidate set. Measured with the index forced on the
        local corpus: 46/60 fault queries returned 0 rows; with
        ``iterative_scan = relaxed_order`` 59/60 returned the full top_k.

        ``set_config(..., is_local=true)`` is transaction-scoped, so this runs on
        every search (each search's transaction is rolled back at its end).
        The first call is wrapped in a SAVEPOINT: on pgvector < 0.8 the GUC doesn't
        exist and the error would otherwise abort the transaction the SELECT runs
        in. Only that error marks the settings unsupported; any other one
        propagates. Once they are known to work, both go in one statement with no
        savepoint (PERF-6).
        """
        if self._hnsw_settings_supported is False:
            return
        if self._hnsw_settings_supported:
            try:
                cursor.execute(
                    "SELECT set_config('hnsw.iterative_scan', %s, true), set_config('hnsw.ef_search', %s, true)",
                    (HNSW_ITERATIVE_SCAN, str(HNSW_EF_SEARCH)),
                )
            except psycopg2.Error as e:
                if not self._is_missing_guc_error(e):
                    raise
                # A backend that hasn't loaded pgvector yet accepts any `hnsw.*`
                # name as a placeholder, so an old pgvector can pass the first
                # probe and fail here. The search's transaction holds nothing yet.
                self._mark_hnsw_settings_unsupported(e)
                self.conn.rollback()
            return
        try:
            cursor.execute("SAVEPOINT hnsw_cfg")
            cursor.execute("SELECT set_config('hnsw.iterative_scan', %s, true)", (HNSW_ITERATIVE_SCAN,))
            cursor.execute("SELECT set_config('hnsw.ef_search', %s, true)", (str(HNSW_EF_SEARCH),))
            cursor.execute("RELEASE SAVEPOINT hnsw_cfg")
            self._hnsw_settings_supported = True
        except psycopg2.Error as e:
            if not self._is_missing_guc_error(e):
                # Anything else (an aborted transaction, a dropped connection)
                # says nothing about pgvector: leave the flag alone and let the
                # search fail; similarity_search rolls back (BUG-2).
                raise
            self._mark_hnsw_settings_unsupported(e)
            try:
                cursor.execute("ROLLBACK TO SAVEPOINT hnsw_cfg")
            except psycopg2.Error as rb_err:
                logger.debug(f"ROLLBACK TO SAVEPOINT hnsw_cfg failed (non-fatal): {rb_err}")

    def _mark_hnsw_settings_unsupported(self, exc: psycopg2.Error) -> None:
        self._hnsw_settings_supported = False
        logger.warning(
            f"hnsw.iterative_scan/ef_search unavailable ({type(exc).__name__}: {exc}) — "
            "filtered ANN queries may return fewer than top_k rows; upgrade pgvector to >= 0.8"
        )

    # 42704 undefined_object ("unrecognized configuration parameter"); 42602
    # invalid_name (a GUC under an extension's reserved prefix that this
    # pgvector version doesn't define).
    _MISSING_GUC_PGCODES = frozenset({"42704", "42602"})

    @classmethod
    def _is_missing_guc_error(cls, exc: psycopg2.Error) -> bool:
        """True only for "this server has no such setting" — the one error that
        means pgvector predates iterative scan."""
        if getattr(exc, "pgcode", None) in cls._MISSING_GUC_PGCODES:
            return True
        msg = str(exc).lower()
        return "unrecognized configuration parameter" in msg or "invalid configuration parameter" in msg

    def similarity_search(
        self,
        query: str,
        top_k: int = 5,
        chunk_types: list[str] | None = None,
        topics: list[str] | None = None,
        min_density: str | None = None,
        require_numbers: bool = False,
        min_similarity: float | None = None,
        preferred_chunk_types: list[str] | None = None,
        hybrid: bool = False,
        lexical_weight: float | None = None,
        rrf_k: int | None = None,
        candidates_per_leg: int | None = None,
        athlete_populations: Collection[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Retrieve similar chunks with optional pre-filtering.

        hybrid: fuse the vector leg with a lexical leg over the `tsv` column
        (migration 0009) by reciprocal rank — score = Σ 1/(RRF_K + rank) over
        the top HYBRID_CANDIDATES_PER_LEG of each leg, plus
        CHUNK_TYPE_PREFERENCE_BOOST_RRF for preferred types; `min_similarity`
        applies to the vector leg only (RAG-M1). Rows carry `similarity`,
        `lex_score`, `rrf` and `score`. Production (`retrieve.py`) passes
        HYBRID_SEARCH_ENABLED; the eval and tests default to dense-only.

        lexical_weight / rrf_k / candidates_per_leg override HYBRID_LEXICAL_WEIGHT,
        RRF_K and HYBRID_CANDIDATES_PER_LEG for one call (the eval sweeps them):
        score = 1/(k + vec_rank) + lexical_weight/(k + lex_rank). A weight of 0
        skips the lexical leg entirely (the dense path runs instead).

        Used downstream by the programming agent. Supports filtered
        similarity search: filter by metadata first, then rank by
        vector similarity within the filtered set.

        min_similarity: if set, drops chunks whose cosine similarity falls
        below the threshold before applying top_k. This prevents the agent
        from receiving low-confidence chunks that waste prompt space.

        preferred_chunk_types: a SOFT preference (RAG-H2). `chunk_type` is a
        first-match keyword label and `concept` is ~61% of the corpus, so the
        hard `chunk_types` filter left session generation 15% of the chunks.
        With a preference, a candidate pool of
        max(top_k * VECTOR_SEARCH_CANDIDATE_MULTIPLIER, VECTOR_SEARCH_MIN_CANDIDATES)
        is taken by pure similarity (index-friendly), then
        CHUNK_TYPE_PREFERENCE_BOOST is added to preferred types and the pool is
        re-ranked; each row carries `score` (= similarity + boost) alongside the
        raw `similarity`. `chunk_types` remains available as a hard filter.

        athlete_populations (RAGX-7): the populations ('female', 'youth',
        'masters') the athlete belongs to — [] for none. When given, a chunk
        whose source is written for another population (`sources.population`,
        migration 0025) loses POPULATION_SOURCE_MISMATCH_PENALTY (RRF scale:
        POPULATION_SOURCE_MISMATCH_PENALTY_RRF) from its score, in the same
        re-ranked candidate pool as the chunk-type preference. None = no penalty
        (fault, limiter and population queries; ingestion callers).
        """
        query_embedding = self._embed(query)
        cursor = self.conn.cursor()
        try:
            self._apply_hnsw_query_settings(cursor)

            # Only rows in the query's embedding space: a cosine distance between
            # vectors from two models is meaningless, so a half-finished re-embed
            # (reembed.py) must never mix into one ranking (RAG-M8).
            # Quarantined rows (indexes, reference lists, TOCs — JEV-1a, migration
            # 0015) stay in the table for provenance but never rank.
            where_clauses = ["embedding_model = %s", "NOT quarantined"]
            params: list[Any] = [self.settings.embedding_model]

            if chunk_types:
                where_clauses.append("chunk_type::text = ANY(%s)")
                params.append(chunk_types)

            if topics:
                where_clauses.append("topics && %s")  # array overlap operator
                params.append(topics)

            # (the `athlete_level` filter was removed in RAG-M7: athlete_level_relevance
            # was NULL on every row, so the predicate was always true)

            if min_density:
                density_order = {"low": 0, "medium": 1, "high": 2}
                min_val = density_order.get(min_density, 0)
                allowed = [k for k, v in density_order.items() if v >= min_val]
                where_clauses.append("information_density = ANY(%s)")
                params.append(allowed)

            if require_numbers:
                where_clauses.append("contains_specific_numbers = TRUE")

            # Metadata filters apply to both legs; the similarity floor only to the
            # vector leg (a lexical-only hit is allowed to sit below it — RAG-M1).
            filter_sql = " AND ".join(where_clauses) if where_clauses else "TRUE"
            vec_where, vec_params = filter_sql, list(params)
            if min_similarity is not None:
                vec_where += " AND 1 - (embedding <=> %s::vector) >= %s"
                vec_params += [query_embedding, min_similarity]

            penalise = athlete_populations is not None
            populations = sorted(athlete_populations or [])
            w_lex = HYBRID_LEXICAL_WEIGHT if lexical_weight is None else float(lexical_weight)
            k_rrf = RRF_K if rrf_k is None else int(rrf_k)
            per_leg = HYBRID_CANDIDATES_PER_LEG if candidates_per_leg is None else int(candidates_per_leg)
            lex_query = self._lexical_tsquery(query) if hybrid and w_lex > 0 else None
            if lex_query:
                cursor.execute(
                    f"""
                    WITH vec AS (
                        SELECT id, 1 - (embedding <=> %s::vector) AS similarity,
                               row_number() OVER (ORDER BY embedding <=> %s::vector) AS rnk
                        FROM knowledge_chunks
                        WHERE {vec_where}
                        ORDER BY embedding <=> %s::vector
                        LIMIT %s
                    ), lex AS (
                        SELECT id, ts_rank_cd(tsv, q) AS lex_score,
                               row_number() OVER (ORDER BY ts_rank_cd(tsv, q) DESC) AS rnk
                        FROM knowledge_chunks, to_tsquery('english', %s) q
                        WHERE tsv @@ q AND {filter_sql}
                        ORDER BY lex_score DESC
                        LIMIT %s
                    ), fused AS (
                        SELECT coalesce(v.id, l.id) AS id,
                               (coalesce(1.0 / (%s + v.rnk), 0) + coalesce(%s / (%s + l.rnk), 0))::float8 AS rrf,
                               v.similarity, l.lex_score::float8 AS lex_score
                        FROM vec v FULL OUTER JOIN lex l ON v.id = l.id
                    )
                    SELECT k.id, k.content, k.raw_content, k.chapter, k.section,
                           k.chunk_type, k.topics, k.information_density, k.source_id,
                           coalesce(f.similarity, 1 - (k.embedding <=> %s::vector)) AS similarity,
                           f.lex_score, f.rrf,
                           (f.rrf + CASE WHEN k.chunk_type::text = ANY(%s) THEN %s ELSE 0 END
                                  - CASE WHEN s.population IS NOT NULL AND NOT (s.population = ANY(%s))
                                         THEN %s ELSE 0 END)::float8 AS score
                    FROM fused f JOIN knowledge_chunks k ON k.id = f.id
                    LEFT JOIN sources s ON s.id = k.source_id
                    ORDER BY score DESC, similarity DESC
                    LIMIT %s
                    """,
                    [
                        query_embedding, query_embedding, *vec_params, query_embedding, per_leg,
                        lex_query, *params, per_leg,
                        k_rrf, w_lex, k_rrf,
                        query_embedding, list(preferred_chunk_types or []), CHUNK_TYPE_PREFERENCE_BOOST_RRF,
                        populations, POPULATION_SOURCE_MISMATCH_PENALTY_RRF if penalise else 0.0, top_k,
                    ],
                )
                columns = [desc[0] for desc in cursor.description]
                results = [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]
                return results

            base_select = f"""
                SELECT id, content, raw_content, chapter, section,
                       chunk_type, topics, information_density,
                       source_id,
                       1 - (embedding <=> %s::vector) AS similarity
                FROM knowledge_chunks
                WHERE {vec_where}
                ORDER BY embedding <=> %s::vector
                LIMIT %s
            """

            if preferred_chunk_types or penalise:
                pool = max(top_k * VECTOR_SEARCH_CANDIDATE_MULTIPLIER, VECTOR_SEARCH_MIN_CANDIDATES)
                cursor.execute(
                    f"""
                    WITH candidates AS ({base_select})
                    SELECT c.*,
                           c.similarity + CASE WHEN c.chunk_type::text = ANY(%s) THEN %s ELSE 0 END
                               - CASE WHEN s.population IS NOT NULL AND NOT (s.population = ANY(%s))
                                      THEN %s ELSE 0 END AS score
                    FROM candidates c LEFT JOIN sources s ON s.id = c.source_id
                    ORDER BY score DESC, similarity DESC
                    LIMIT %s
                    """,
                    [query_embedding, *vec_params, query_embedding, pool,
                     list(preferred_chunk_types or []), CHUNK_TYPE_PREFERENCE_BOOST,
                     populations, POPULATION_SOURCE_MISMATCH_PENALTY if penalise else 0.0, top_k],
                )
            else:
                cursor.execute(base_select, [query_embedding, *vec_params, query_embedding, top_k])

            columns = [desc[0] for desc in cursor.description]
            results = [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]
            return results
        finally:
            cursor.close()
            self._end_read_transaction()

    def _end_read_transaction(self) -> None:
        """Roll back the transaction a search opened (BUG-2).

        The search only reads, and its HNSW settings are transaction-local, so
        nothing is lost. Without it a failed SELECT left the connection in an
        aborted transaction, every later search failed on ``SAVEPOINT hnsw_cfg``,
        and a successful one held a PgBouncer server connection idle in
        transaction for the whole run. Don't interleave a search with uncommitted
        writes on the same loader: this discards them (no ingestion path does).
        """
        try:
            self.conn.rollback()
        except psycopg2.Error as e:
            logger.warning(f"rollback after similarity_search failed: {type(e).__name__}: {e}")

    _LEX_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9]{2,}")
    # Domain boilerplate that appears in most chunks AND in every production
    # query template. ts_rank_cd has no IDF, so with an OR query these terms
    # would let "reps"/"sets"/"training" chunks crowd out the one that mentions
    # "Prilepin" (measured: 1/5 vs 2/5 dense-only before the stoplist).
    _LEXICAL_STOPLIST = frozenset({
        "exercise", "exercises", "selection", "session", "sessions", "support", "during",
        "phase", "intensity", "athlete", "athletes", "lifter", "lifters", "weightlifter",
        "weightlifting", "training", "program", "programming", "workout", "week", "weeks",
        "reps", "rep", "sets", "set", "per", "with", "for", "and", "the", "optimal",
        "development", "strength", "addressing", "focus", "level", "beginner",
        "intermediate", "advanced", "elite", "correcting", "work",
    })

    @classmethod
    def _lexical_tsquery(cls, query: str) -> str | None:
        """OR-of-terms tsquery text for a natural-language query.

        Production queries are sentences ("exercise selection for a snatch
        session … at 70-80% intensity, intermediate athlete"); `plainto_` /
        `websearch_to_tsquery` AND every term and would match nothing. Terms are
        alphanumeric tokens of 3+ chars minus the domain stoplist, deduped, joined
        with `|`; the 'english' config drops its own stopwords and stems at query
        time. Returns None when nothing distinctive is left (the caller then runs
        the vector-only path).
        """
        seen: list[str] = []
        for tok in cls._LEX_TOKEN_RE.findall(query.lower()):
            if tok not in seen and tok not in cls._LEXICAL_STOPLIST:
                seen.append(tok)
        return " | ".join(seen) if seen else None

    def close(self):
        self.conn.close()
