# shared/jsonio.py
"""Reading and writing JSON state files without losing them (UTIL-2).

The OCR cache, the web page cache and the URL progress files hold results
that were paid for or fetched slowly. Rewriting one in place truncates it
first, so a kill between the truncate and the last byte lost the whole file.
`write_json_atomic` writes a temporary file beside the target and renames it
over the target: a reader, or the next run, sees the old file or the new one.

`JsonlAppender` is the other shape: one record per line, flushed as it lands,
which starts on a fresh line when a killed run left half a record behind
(BUG-21). `read_jsonl` skips such a line.
"""

import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Windows refuses to rename over a file another process has open (a virus
# scanner, an editor, a concurrent reader); those handles close in moments.
_REPLACE_ATTEMPTS = 6
_REPLACE_DELAY_S = 0.05


def read_json(path: Path, default: Any = None) -> Any:
    """The parsed file, or `default` when it doesn't exist. A file that exists
    but doesn't parse raises ValueError: the caller decides what that costs."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return default
    return json.loads(text)


def write_json_atomic(path: Path, data: Any, *, indent: int | None = None, ensure_ascii: bool = False,
                      default=None) -> None:
    """Write `data` as UTF-8 JSON, replacing `path` in one step.

    Safe against a crash or a kill at any point, and against two threads
    writing the same path (each has its own temporary file; the last rename
    wins). The data is serialised before anything touches the disk, so an
    unserialisable value leaves the old file alone. Creates the directory.
    """
    text = json.dumps(data, indent=indent, ensure_ascii=ensure_ascii, default=default)
    target = Path(os.path.realpath(path))          # through a symlink, not over it
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name[:40]}.{uuid.uuid4().hex}.tmp")
    try:
        with open(tmp, "x", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        _replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _replace(tmp: Path, target: Path) -> None:
    for attempt in range(1, _REPLACE_ATTEMPTS + 1):
        try:
            os.replace(tmp, target)
            return
        except PermissionError:
            if attempt == _REPLACE_ATTEMPTS:
                raise
            time.sleep(_REPLACE_DELAY_S * attempt)


def ends_with_newline(path: Path) -> bool:
    """True for a missing or empty file, or one whose last byte is a newline."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            if f.tell() == 0:
                return True
            f.seek(-1, os.SEEK_END)
            return f.read(1) == b"\n"
    except FileNotFoundError:
        return True


class JsonlAppender:
    """Append records to a JSONL file, each on disk before `append` returns.

    The file is opened per record, so nothing needs closing. Thread-safe within
    one appender."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def append(self, record: Any) -> None:
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # A killed run can leave half a line; appending straight after it
            # would glue this record onto it and lose both.
            prefix = "" if ends_with_newline(self.path) else "\n"
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(prefix + line)
                f.flush()
                os.fsync(f.fileno())


def read_jsonl(path: Path) -> Iterator[Any]:
    """The records of a JSONL file, in order; none when it doesn't exist. A line
    that doesn't parse (cut off mid-write) is skipped with a warning."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return
    # Not splitlines(): it also breaks on U+2028 / U+0085, which ensure_ascii=False leaves in a string.
    for n, line in enumerate(text.split("\n"), 1):
        if not line.strip():
            continue
        try:
            yield json.loads(line)
        except ValueError:
            logger.warning(f"{path}:{n}: unreadable line skipped (cut off mid-write?)")
