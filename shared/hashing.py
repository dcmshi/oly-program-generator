# shared/hashing.py
"""SHA-256 helpers (UTIL-10).

`content_hash` is the corpus dedup key: `knowledge_chunks.content_hash` holds
its value for every stored chunk, so its output must never change. A different
encoding, normalisation or digest would make every re-ingest embed the book
again. `test_hashing.py` pins it against known digests.
"""

import hashlib
from pathlib import Path


def text_sha256(text: str) -> str:
    """Hex SHA-256 of the text's UTF-8 bytes."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def content_hash(raw_content: str) -> str:
    """The dedup key of a chunk: the hash of its `raw_content`, exactly as is."""
    return text_sha256(raw_content)


def short_hash(text: str, n: int = 12) -> str:
    """The first `n` hex digits of `text_sha256`, for cache keys and version tags."""
    return text_sha256(text)[:n]


def file_sha256(path: Path) -> str:
    """Hex SHA-256 of a file's bytes, read in blocks."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 16), b""):
            h.update(block)
    return h.hexdigest()
