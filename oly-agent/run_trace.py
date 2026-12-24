# oly-agent/run_trace.py
"""
Step timings of one pipeline run (FEAT-36), for the admin trace viewer.

`generation_log` times each LLM attempt of a session. The steps around them —
ASSESS, PLAN, RETRIEVE, the audit, EXPLAIN — have no row there (its week and day
are NOT NULL), so a run records them here and appends one entry to
`generated_programs.generation_params.trace`:

    {"kind": "generate" | "resume" | "regenerate", "started_at": ISO UTC, "duration_ms": n,
     "steps": [{"step": "assess", "start_ms": 0, "duration_ms": 41}, …]}

`start_ms` counts from the run's start. A step that raised carries `failed`;
EXPLAIN also carries its model, provider, tokens and cost. Advisory, like the
audit: saving never fails a run.
"""

import json
import logging
import time
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime

from shared.db import execute

logger = logging.getLogger(__name__)


class RunTrace:
    def __init__(self, kind: str = "generate"):
        self.kind = kind
        self.program_id: int | None = None      # set once the program row exists; nothing is saved before
        self.steps: list[dict] = []
        self._started_at = datetime.now(UTC)
        self._t0 = time.perf_counter()

    def _elapsed_ms(self) -> int:
        return round((time.perf_counter() - self._t0) * 1000)

    @contextmanager
    def step(self, name: str) -> Generator[dict]:
        """Time a step (main thread only). Yields its entry, so the caller can add to it."""
        entry: dict = {"step": name, "start_ms": self._elapsed_ms()}
        self.steps.append(entry)
        try:
            yield entry
        except BaseException:
            entry["failed"] = True
            raise
        finally:
            entry["duration_ms"] = self._elapsed_ms() - entry["start_ms"]

    def to_json(self) -> dict:
        return {"kind": self.kind, "started_at": self._started_at.isoformat(timespec="milliseconds"),
                "duration_ms": self._elapsed_ms(), "steps": self.steps}

    def save(self, conn) -> None:
        """Append the run to its program and commit. Call it last: whatever is
        uncommitted on `conn` is rolled back first."""
        if self.program_id is None:
            return
        try:
            conn.rollback()
            execute(conn, "UPDATE generated_programs SET generation_params = COALESCE(generation_params, '{}'::jsonb) "
                          "|| jsonb_build_object('trace', COALESCE(generation_params->'trace', '[]'::jsonb) "
                          "|| %s::jsonb) WHERE id = %s",
                    (json.dumps([self.to_json()], default=str), self.program_id))
            conn.commit()
        except Exception as e:                  # noqa: BLE001 — the trace is advisory
            logger.warning(f"Could not store the run trace of program {self.program_id}: {e}")
            try:
                conn.rollback()
            except Exception:                   # noqa: BLE001
                pass
