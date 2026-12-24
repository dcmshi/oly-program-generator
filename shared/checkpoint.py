# shared/checkpoint.py
"""
Append-only progress file for runs that pay per item (RESUME-1).

The model-comparison and eval harnesses used to hold every result in memory
and write one JSON at the end, so an abort — Ctrl-C, a crash, a 402, a
declined standard-tier fallback (`FlexUnavailable`) — lost every paid call
(2026-10-12: an OCR comparison held $2.85 of results through an 8-hour
stall). A `Checkpoint` sits beside the result file as
`<out>.partial.jsonl`: one JSON line per finished item, flushed and fsynced
as it lands. Re-running with `--resume` reads it back and the harness skips
the items already done; the final write calls `finish()`, which removes it.

Only successful items should be `put` — a failed item is simply re-run on
resume; report it with `failed` so `finish` keeps the file for that resume. Keys are strings the caller builds from whatever identifies the work
(model, reasoning mode, item label). `put` is thread-safe.
"""

import json
import logging
import threading
from pathlib import Path

from shared.jsonio import JsonlAppender, read_jsonl

logger = logging.getLogger(__name__)


class CheckpointMismatch(SystemExit):
    """--resume against a partial file written for different settings."""


class Checkpoint:
    def __init__(self, out: Path, *, resume: bool, signature: dict | None = None):
        self.path = Path(out).with_name(Path(out).name + ".partial.jsonl")
        self.signature = signature or {}
        self._lock = threading.Lock()
        self._file = JsonlAppender(self.path)
        self._done: dict[str, object] = {}
        self._partial: dict[str, object] = {}
        self._failed: list[str] = []
        if resume and self.path.exists():
            self._load()
            logger.info(f"Resuming: {len(self._done)} item(s) already done in {self.path}")
        else:
            if self.path.exists():
                logger.warning(f"Discarding the previous partial run {self.path} (pass --resume to continue it)")
            elif resume:
                logger.info(f"--resume: no partial run at {self.path} — starting fresh")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "w", encoding="utf-8") as f:
                f.write(json.dumps({"_signature": self.signature}, ensure_ascii=False) + "\n")

    def _load(self) -> None:
        for row in read_jsonl(self.path):      # skips a line cut off by the abort
            if "_signature" in row:
                if row["_signature"] != self.signature:
                    raise CheckpointMismatch(
                        f"{self.path} was written with {row['_signature']}, this run is {self.signature} — "
                        f"re-run without --resume (or with the same settings)")
                continue
            if row.get("partial"):
                self._partial[row["key"]] = row["value"]
            else:
                self._done[row["key"]] = row["value"]

    def __contains__(self, key: str) -> bool:
        return key in self._done

    def __len__(self) -> int:
        return len(self._done)

    def get(self, key: str, default=None):
        return self._done.get(key, default)

    def put(self, key: str, value) -> None:
        record = {"key": key, "value": value}
        with self._lock:
            self._done[key] = value
            self._file.append(record)      # flushed, fsynced, never glued to a torn line (BUG-21)

    def partial(self, key: str, default=None):
        """What `failed(key, value)` kept of an item that is not done (BUG-81)."""
        return self._partial.get(key, default)

    def failed(self, key: str, value=None) -> None:
        """The item is not done: tried and incomplete, or never reached. `value`
        is the part that was paid for and did land; `partial(key)` returns it on
        --resume, so only the rest is asked for."""
        with self._lock:
            self._failed.append(key)
            if value:
                self._partial[key] = value
                self._file.append({"key": key, "value": value, "partial": True})

    def finish(self) -> bool:
        """The final result is written — the partial file is no longer needed,
        unless an item `failed`: then it stays, so --resume asks only for those.
        True when everything was done."""
        if self._failed:
            logger.warning(f"{len(self._failed)} item(s) got no result ({', '.join(self._failed[:5])}"
                           f"{', …' if len(self._failed) > 5 else ''}) — re-run with --resume to ask again")
            return False
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
        return True
