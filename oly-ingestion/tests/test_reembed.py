# tests/test_reembed.py
"""
No-key tests for embedding-model versioning (RAG-M8): the insert records the
model, similarity_search filters on it, `dimensions` is sent only for models
that support it, and reembed.py selects/batches rows correctly.

Run: PYTHONUTF8=1 uv run pytest tests/test_reembed.py -q
"""

import hashlib
import sys
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).parent.parent))

from loaders.vector_loader import VectorLoader
from processors.chunker import Chunk
from reembed import DEFAULT_BATCH_SIZE, batches, select_sql


def _loader(model="text-embedding-3-small", dim=1536):
    vl = VectorLoader.__new__(VectorLoader)
    vl.settings = MagicMock(embedding_model=model, embedding_dim=dim, batch_size=50)
    vl.batch_size = 50
    vl._hnsw_settings_supported = False
    vl.last_skipped_count = 0
    vl.conn = MagicMock()
    cur = MagicMock()
    cur.description = [("id",)]
    cur.fetchall.return_value = []
    cur.fetchone.return_value = (1,)
    vl.conn.cursor.return_value = cur
    return vl, cur


def test_insert_records_embedding_model():
    vl, cur = _loader(model="text-embedding-3-large")
    vl._embed_batch = lambda texts: [[0.0] * 3 for _ in texts]
    cur.fetchall.side_effect = [[], [(1, hashlib.sha256(b"body text").hexdigest())]]   # known hashes, then the new id
    chunk = Chunk(content="[Source: x]\n\nbody text", raw_content="body text")
    vl.load_chunks([chunk], source_id=1)
    insert = next(c for c in cur.execute.call_args_list if "INSERT INTO knowledge_chunks" in c.args[0])
    assert "embedding_model" in insert.args[0]
    assert insert.args[1][-2] == "text-embedding-3-large"  # context_prefix (RAG-M3) is the last param


def test_similarity_search_filters_on_embedding_model():
    vl, cur = _loader(model="text-embedding-3-small")
    vl._embed = lambda _q: [0.0, 0.0]
    vl.similarity_search("q", top_k=3)
    select = next(c for c in cur.execute.call_args_list if "FROM knowledge_chunks" in c.args[0])
    assert "embedding_model = %s" in select.args[0]
    assert select.args[1][1] == "text-embedding-3-small"  # first WHERE param, right after the similarity vector


def test_dimensions_sent_only_for_text_embedding_3_models():
    """The OpenAI provider passes Matryoshka `dimensions` for text-embedding-3-*
    only; every provider then fits the vector to the column width."""
    from loaders.embedders import OpenAIEmbedder

    def _fake(embedder):
        embedder.client = MagicMock()
        embedder.client.embeddings.create.return_value = MagicMock(data=[MagicMock(embedding=[3.0, 4.0])])
        return embedder.client.embeddings.create

    e = OpenAIEmbedder("text-embedding-3-large", 4, api_key="k")
    create = _fake(e)
    vec = e.embed_query("q")
    assert create.call_args.kwargs["dimensions"] == 4
    assert [round(x, 4) for x in vec] == [0.6, 0.8, 0.0, 0.0]   # normalised, zero-padded to dim

    e_old = OpenAIEmbedder("text-embedding-ada-002", 4, api_key="k")
    create = _fake(e_old)
    e_old.embed_query("q")
    assert "dimensions" not in create.call_args.kwargs


def test_embedder_factory_and_compat_provider():
    """make_embedder picks the provider from settings; the OpenAI-compatible
    provider points the OpenAI client at EMBEDDING_BASE_URL and never sends
    `dimensions`; fit_dimension pads, truncates and normalises."""
    from types import SimpleNamespace

    from loaders.embedders import OpenAICompatEmbedder, OpenAIEmbedder, fit_dimension, make_embedder

    assert [round(x, 4) for x in fit_dimension([[3.0, 4.0]], 3)[0]] == [0.6, 0.8, 0.0]      # float32 arithmetic
    assert [round(x, 4) for x in fit_dimension([[1.0, 1.0, 1.0, 1.0]], 2)[0]] == [0.7071, 0.7071]   # truncate + renormalise
    assert fit_dimension([[0.0, 0.0]], 2) == [[0.0, 0.0]]

    s = SimpleNamespace(embedding_provider="openai", embedding_model="text-embedding-3-small", embedding_dim=1536, openai_api_key="k")
    assert isinstance(make_embedder(s), OpenAIEmbedder)
    s = SimpleNamespace(embedding_provider="openai_compat", embedding_model="BAAI/bge-m3", embedding_dim=1536,
                        embedding_base_url="http://localhost:11434/v1", embedding_api_key="")
    e = make_embedder(s)
    assert isinstance(e, OpenAICompatEmbedder) and e.provider == "openai_compat" and not e.send_dimensions
    assert str(e.client.base_url).startswith("http://localhost:11434/v1")
    try:
        make_embedder(SimpleNamespace(embedding_provider="bogus", embedding_model="m", embedding_dim=8))
        raise AssertionError("expected ValueError")
    except ValueError:
        pass


def test_select_sql_skips_rows_already_on_target_model():
    sql, params = select_sql("text-embedding-3-large")
    assert "embedding_model <> %s" in sql and params == ["text-embedding-3-large"]
    sql_all, params_all = select_sql("text-embedding-3-large", include_current=True)
    assert "WHERE" not in sql_all and params_all == []


def test_select_sql_source_and_limit():
    sql, params = select_sql("m", source_id=51, limit=200)
    assert "source_id = %s" in sql and sql.rstrip().endswith("LIMIT %s")
    assert params == ["m", 51, 200]


def _oversized_text() -> str:
    return "snatch " * 10_000           # over EMBED_MAX_TOKENS by tiktoken and by the word fallback


def _assert_capped(sent: list[str], original: str) -> None:
    from processors.tokens import count_tokens

    from shared.constants import EMBED_MAX_TOKENS
    assert len(sent) == 1 and count_tokens(sent[0]) <= EMBED_MAX_TOKENS and len(sent[0]) < len(original)


def test_reembed_caps_oversized_chunks_like_load_chunks():
    """BUG-21: reembed.py embedded content without the EMBED_MAX_TOKENS cap
    load_chunks applies — a model with a smaller input limit would 400."""
    from types import SimpleNamespace
    from unittest.mock import patch

    import reembed

    huge = _oversized_text()
    cur = MagicMock()
    cur.fetchall.return_value = [(1, huge)]
    loader = MagicMock()
    loader.conn.cursor.return_value = cur
    sent: list[str] = []
    loader._embed_batch.side_effect = lambda texts: sent.extend(texts) or [[0.1] * 4 for _ in texts]
    settings = SimpleNamespace(embedding_model="m", embedding_dim=4)
    with patch.object(reembed, "Settings", return_value=settings), \
         patch("loaders.vector_loader.VectorLoader", return_value=loader):
        assert reembed.reembed(None, dry_run=False) == 1
    _assert_capped(sent, huge)


def test_normalize_rep_notation_caps_oversized_chunks(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import patch

    import normalize_rep_notation as nrn

    huge = _oversized_text()
    cur = MagicMock()
    cur.fetchall.side_effect = [[(7, "old content", "old raw")], []]     # candidates, then no hash clash
    cur.fetchone.return_value = ("oldhash", "m")
    loader = MagicMock()
    loader.conn.cursor.return_value = cur
    sent: list[str] = []
    loader._embed_batch.side_effect = lambda texts: sent.extend(texts) or [[0.1] * 4 for _ in texts]
    with patch.object(nrn, "Settings", return_value=SimpleNamespace(embedding_model="m")), \
         patch("loaders.vector_loader.VectorLoader", return_value=loader), \
         patch.object(nrn, "rewrite", return_value=(huge, "new raw")), \
         patch.object(nrn, "BACKUP", tmp_path / "backup.jsonl"):
        assert nrn.run(apply=True) == 1
    _assert_capped(sent, huge)


def test_batches_split_evenly():
    rows = list(range(250))
    chunks = list(batches(rows, DEFAULT_BATCH_SIZE))
    assert [len(c) for c in chunks] == [100, 100, 50]
    assert sum(chunks, []) == rows


# ── REFAC-19: our loop owns every embedding retry ────────────────────────────

def _status_error(cls, status, headers=None):
    import httpx2

    response = httpx2.Response(status, headers=headers or {}, request=httpx2.Request("POST", "https://x/v1/embeddings"))
    return cls("nope", response=response, body=None)


def _retrying(monkeypatch, outcomes):
    from loaders import embedders

    waits: list[float] = []
    monkeypatch.setattr(embedders.time, "sleep", waits.append)
    client = MagicMock()
    client.embeddings.create.side_effect = outcomes
    return embedders._OpenAIStyleEmbedder("text-embedding-3-large", 2, client, send_dimensions=False), client, waits


def test_embedding_clients_have_a_timeout_and_no_sdk_retries():
    from loaders.embedders import OpenAICompatEmbedder, OpenAIEmbedder

    from shared.constants import EMBED_COMPAT_REQUEST_TIMEOUT_S, EMBED_REQUEST_TIMEOUT_S

    openai = OpenAIEmbedder("text-embedding-3-large", 4, api_key="k").client
    compat = OpenAICompatEmbedder("bge", 4, base_url="http://localhost:11434/v1").client
    assert (openai.max_retries, openai.timeout) == (0, EMBED_REQUEST_TIMEOUT_S)
    assert (compat.max_retries, compat.timeout) == (0, EMBED_COMPAT_REQUEST_TIMEOUT_S)


def test_embedding_retry_honours_retry_after(monkeypatch):
    from openai import InternalServerError, RateLimitError

    ok = MagicMock(data=[MagicMock(embedding=[1.0, 0.0])], usage=None)
    emb, client, waits = _retrying(monkeypatch, [
        _status_error(RateLimitError, 429, {"retry-after": "20"}),
        _status_error(InternalServerError, 500),
        _status_error(RateLimitError, 429, {"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"}), ok])
    assert emb.embed_documents(["a"]) == [[1.0, 0.0]]
    assert waits == [20.0, 2.0, 4.0]             # the header when longer, else the backoff


def test_embedding_retry_gives_up_on_a_long_retry_after_or_after_the_last_attempt(monkeypatch):
    import pytest
    from openai import RateLimitError

    from shared.constants import EMBED_REQUEST_ATTEMPTS, EMBED_RETRY_AFTER_MAX_S

    too_long = _status_error(RateLimitError, 429, {"retry-after": str(EMBED_RETRY_AFTER_MAX_S + 1)})
    emb, client, waits = _retrying(monkeypatch, [too_long])
    with pytest.raises(RateLimitError):
        emb.embed_documents(["a"])
    assert waits == [] and client.embeddings.create.call_count == 1

    emb, client, waits = _retrying(monkeypatch, [_status_error(RateLimitError, 429)] * EMBED_REQUEST_ATTEMPTS)
    with pytest.raises(RateLimitError):
        emb.embed_documents(["a"])
    assert waits == [1.0, 2.0, 4.0, 8.0] and client.embeddings.create.call_count == EMBED_REQUEST_ATTEMPTS


def test_embedding_batches_use_the_shared_batch_size(monkeypatch):
    from shared.constants import EMBED_BATCH_SIZE

    emb, client, _waits = _retrying(monkeypatch, None)
    client.embeddings.create.side_effect = lambda model, input: MagicMock(
        data=[MagicMock(embedding=[1.0, 0.0]) for _ in input], usage=None)
    assert len(emb.embed_documents(["t"] * (EMBED_BATCH_SIZE + 1))) == EMBED_BATCH_SIZE + 1
    assert [len(c.kwargs["input"]) for c in client.embeddings.create.call_args_list] == [EMBED_BATCH_SIZE, 1]
    assert DEFAULT_BATCH_SIZE == EMBED_BATCH_SIZE
