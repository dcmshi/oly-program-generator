# loaders/structured_loader.py
"""
Loads structured data into Postgres tables.

Handles: sources, exercises, percentage_schemes, programming_principles,
program_templates, exercise_substitutions, exercise_complexes.
"""

import hashlib
import json
import logging
from contextlib import closing
from pathlib import Path

import psycopg2
from processors.source_profiles import infer_source_population
from psycopg2.extras import Json

from shared.exercise_mapping import is_olympic_lift_work

logger = logging.getLogger(__name__)


def _exercise_names(node):
    """Every exercise `name` anywhere in a parsed program structure."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "name" and isinstance(value, str):
                yield value
            else:
                yield from _exercise_names(value)
    elif isinstance(node, list):
        for value in node:
            yield from _exercise_names(value)


def is_weightlifting_program(structure) -> bool:
    """True when a parsed template prescribes any snatch, clean or jerk work.
    The corpus holds general strength books, so the template parser also
    returns programs for jumpers, rowers, tennis players or powerlifters
    (Verkhoshansky's *Special Strength Training*, a taper study on strength
    athletes); program_templates is for weightlifting programming only."""
    return any(is_olympic_lift_work(name) for name in _exercise_names(structure))


def _json_safe(obj):
    """Stats dicts carry ints, floats, lists and dicts with int keys (OCR verdicts) — JSONB wants str keys."""
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    return obj


class StructuredLoader:
    def __init__(self, settings):
        self.conn = psycopg2.connect(settings.database_url)

    # ── Sources ───────────────────────────────────────────────

    def upsert_source(self, title: str, author: str, source_type: str, url: str | None = None) -> int:
        """Insert or retrieve a source record. Returns the source ID.

        Returns the existing ID if the source already exists, or the new ID
        after insertion. `url` is the identity for web articles (audit2-M3):
        the curator author is constant, so two distinct pages with the same
        extracted title would otherwise merge into one source via
        UNIQUE(title, author). URL-first lookup keeps them apart; on a
        title+author collision with a DIFFERENT url, the title is
        disambiguated with the URL slug before insert.
        """
        # ING-M6: sources.title is VARCHAR(300), author 200, url 500 — an EPUB
        # with a paragraph-length <title> used to fail the INSERT after extraction.
        if len(title) > 300:
            logger.warning(f"Source title truncated to 300 chars: {title[:60]!r}…")
            title = title[:300]
        author = (author or "")[:200]
        if url and len(url) > 500:
            logger.warning(f"Source url truncated to 500 chars: {url[:60]!r}…")
            url = url[:500]
        with closing(self.conn.cursor()) as cursor:
            if url:
                cursor.execute("SELECT id FROM sources WHERE url = %s", (url,))
                by_url = cursor.fetchone()
                if by_url:
                    return by_url[0]

            cursor.execute(
                "SELECT id, url FROM sources WHERE title = %s AND author = %s",
                (title, author),
            )
            existing = cursor.fetchone()
            if existing:
                existing_id, existing_url = existing
                if url and existing_url and existing_url != url:
                    # Same extracted title, different page — disambiguate and fall
                    # through to INSERT so the second page gets its own source row.
                    slug = url.rstrip("/").rsplit("/", 1)[-1]
                    candidate = f"{title} [{slug}]"[:300]
                    # The slug can repeat across years (/2016/foo/, /2017/foo/) and
                    # a 300-char title truncates back to itself — either way the
                    # disambiguated title would STILL violate UNIQUE(title, author)
                    # and abort the run (audit3-M1). Fall back to a deterministic
                    # url-hash suffix, re-checked before INSERT.
                    cursor.execute(
                        "SELECT 1 FROM sources WHERE title = %s AND author = %s",
                        (candidate, author),
                    )
                    if candidate == title or cursor.fetchone():
                        suffix = f" [{hashlib.md5(url.encode()).hexdigest()[:8]}]"
                        candidate = title[: 300 - len(suffix)] + suffix
                    title = candidate
                else:
                    if url:
                        cursor.execute(
                            "UPDATE sources SET url = %s WHERE id = %s AND url IS NULL",
                            (url, existing_id),
                        )
                        self.conn.commit()
                    return existing_id

            # Map doc_type string to source_type enum
            type_map = {
                "book": "book",
                "article": "article",
                "program": "manual",
                "structured": "manual",
                "website": "website",
            }
            db_type = type_map.get(source_type, "book")

            # RAGX-7: the population the source is written for, from its title
            cursor.execute(
                """
                INSERT INTO sources (title, author, source_type, url, population)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING id
                """,
                (title, author, db_type, url, infer_source_population(title)),
            )
            source_id = cursor.fetchone()[0]
            self.conn.commit()
            return source_id

    # ── Principles ────────────────────────────────────────────

    def load_principles(self, principles: list, source_id: int) -> int:
        """Load extracted principles into programming_principles table."""
        with closing(self.conn.cursor()) as cursor:
            loaded = 0

            for p in principles:
                # SAVEPOINT per row: a plain rollback on one bad row (e.g. priority 0
                # violates the CHECK) discarded ALL earlier uncommitted inserts of
                # this call while still counting them (audit5-M3)
                try:
                    cursor.execute("SAVEPOINT p_row")
                    cursor.execute(
                        """
                        INSERT INTO programming_principles
                            (principle_name, source_id, category, rule_type,
                             condition, recommendation, rationale, priority)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (source_id, principle_name) DO NOTHING
                        """,
                        (
                            p.principle_name,
                            source_id,
                            p.category,
                            p.rule_type,
                            Json(p.condition),
                            Json(p.recommendation),
                            p.rationale,
                            p.priority,
                        ),
                    )
                    # rowcount is 1 on insert, 0 when the conflict target skipped a
                    # duplicate — count only real inserts (I-L2).
                    loaded += cursor.rowcount
                    cursor.execute("RELEASE SAVEPOINT p_row")
                except Exception as e:
                    logger.error(f"Failed to load principle '{p.principle_name}': {e}")
                    cursor.execute("ROLLBACK TO SAVEPOINT p_row")
                    continue

            self.conn.commit()
            logger.info(f"  Loaded {loaded} principles")
            return loaded

    # ── Programs ──────────────────────────────────────────────

    # program_templates.goal has a CHECK constraint; anything else rolls the
    # INSERT back and silently drops the template (ING-M5).
    _ALLOWED_PROGRAM_GOALS = frozenset({
        "general_strength", "competition_prep", "technique_focus",
        "hypertrophy", "work_capacity", "peaking", "return_to_sport",
    })
    # Phase-like labels older parse prompts asked for, mapped onto the CHECK
    # vocabulary so already-parsed output still loads.
    _GOAL_SYNONYMS = {
        "technique": "technique_focus",
        "accumulation": "general_strength",
        "intensification": "peaking",
        "strength": "general_strength",
    }

    def load_program(self, program: dict) -> int | None:
        """Load a program template into program_templates table.

        Returns the new id, or None when skipped (invalid dimensions, or an
        exact duplicate — ING-M6). Dedup identity is (source_id, name,
        md5(program_structure)): names are auto-generated per source so name
        alone would collapse distinct templates (audit2-H1).
        """
        # LLM output can carry explicit nulls — the comparisons below must not
        # TypeError past the guard into the generic handler (audit2-L6)
        try:
            duration_weeks = int(program.get("duration_weeks") or 0)
            sessions_per_week = int(program.get("sessions_per_week") or 0)
        except (TypeError, ValueError):
            duration_weeks = sessions_per_week = 0
        if duration_weeks < 1 or not (1 <= sessions_per_week <= 14):
            logger.warning(
                f"Skipping program '{program.get('name')}': "
                f"duration_weeks={duration_weeks}, sessions_per_week={sessions_per_week} "
                f"(must have duration_weeks>=1 and sessions_per_week 1-14)"
            )
            return None
        if not is_weightlifting_program(program.get("program_structure")):
            logger.warning(f"Skipping program '{program.get('name')}': no snatch, clean or jerk work "
                           "— not a weightlifting program")
            return None

        goal = str(program.get("goal") or "general_strength").strip().lower()
        goal = self._GOAL_SYNONYMS.get(goal, goal)
        if goal not in self._ALLOWED_PROGRAM_GOALS:
            logger.warning(
                f"Unknown program goal '{program.get('goal')}' for "
                f"'{program.get('name')}' — storing as general_strength"
            )
            goal = "general_strength"

        # athlete_level has the same CHECK-violation → silent-rollback failure
        # mode ING-M5 fixed for goal (audit2-L3)
        athlete_level = str(program.get("athlete_level") or "any").strip().lower()
        if athlete_level not in ("beginner", "intermediate", "advanced", "elite", "any"):
            logger.warning(
                f"Unknown athlete_level '{program.get('athlete_level')}' for "
                f"'{program.get('name')}' — storing as any"
            )
            athlete_level = "any"

        with closing(self.conn.cursor()) as cursor:
            try:
                cursor.execute(
                    """
                    INSERT INTO program_templates
                        (name, source_id, athlete_level, goal,
                         duration_weeks, sessions_per_week, program_structure)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (source_id, name, md5(program_structure::text)) DO NOTHING
                    RETURNING id
                    """,
                    (
                        program["name"],
                        program["source_id"],
                        athlete_level,
                        goal,
                        duration_weeks,
                        sessions_per_week,
                        Json(program["program_structure"]),
                    ),
                )
                row = cursor.fetchone()
                self.conn.commit()
                if row is None:
                    logger.info(f"  Program template already loaded, skipped: {program['name']}")
                    return None
                program_id = row[0]
                logger.info(f"  Loaded program template: {program['name']} (id={program_id})")
                return program_id
            except Exception as e:
                logger.error(f"Failed to load program '{program.get('name')}': {e}")
                self.conn.rollback()
                return None

    # ── Exercises ─────────────────────────────────────────────

    # exercises.category is an enum; the heuristic parser emits 'variation',
    # which isn't a valid label → INSERT fails and the variant is lost (audit5-M1)
    _EXERCISE_CATEGORY_SYNONYMS = {"variation": "competition_variant"}
    _ALLOWED_EXERCISE_CATEGORIES = frozenset({
        "competition", "competition_variant", "strength", "pull",
        "accessory", "positional", "complex",
    })

    def load_exercise(self, exercise: dict) -> int | None:
        """Load an exercise into the exercises table.

        On a name conflict, curated fields are preserved: the heuristic book
        parser always emits `faults_addressed=[]` and a first-sentence purpose,
        which must NOT overwrite a curated seed row (audit5-H1). COALESCE keeps
        the existing non-empty value; a genuinely new richer parse still fills
        a NULL/empty seed field.
        """
        category = str(exercise.get("category") or "competition_variant").strip().lower()
        category = self._EXERCISE_CATEGORY_SYNONYMS.get(category, category)
        if category not in self._ALLOWED_EXERCISE_CATEGORIES:
            logger.warning(
                f"Unknown exercise category '{exercise.get('category')}' for "
                f"'{exercise.get('name')}' — storing as competition_variant"
            )
            category = "competition_variant"

        with closing(self.conn.cursor()) as cursor:
            try:
                cursor.execute(
                    """
                    INSERT INTO exercises
                        (name, category, movement_family, primary_purpose,
                         faults_addressed, source_id)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (name) DO UPDATE
                        SET primary_purpose = COALESCE(NULLIF(exercises.primary_purpose, ''),
                                                       EXCLUDED.primary_purpose),
                            faults_addressed = CASE
                                WHEN COALESCE(array_length(exercises.faults_addressed, 1), 0) > 0
                                    THEN exercises.faults_addressed
                                ELSE EXCLUDED.faults_addressed
                            END
                    RETURNING id
                    """,
                    (
                        exercise["name"],
                        category,
                        exercise.get("movement_family", "snatch"),
                        exercise.get("primary_purpose", ""),
                        exercise.get("faults_addressed", []),
                        exercise.get("source_id"),
                    ),
                )
                exercise_id = cursor.fetchone()[0]
                self.conn.commit()
                return exercise_id
            except Exception as e:
                logger.error(f"Failed to load exercise '{exercise.get('name')}': {e}")
                self.conn.rollback()
                return None

    # ── Percentage Schemes ────────────────────────────────────

    def load_percentage_schemes(self, rows: list[dict], source_id: int) -> int:
        """Load percentage scheme rows parsed from tables."""
        with closing(self.conn.cursor()) as cursor:
            loaded = 0
            for row in rows:
                # SAVEPOINT per row — a bad row must not discard earlier inserts of
                # this call (audit5-M3)
                try:
                    cursor.execute("SAVEPOINT s_row")
                    cursor.execute(
                        """
                        INSERT INTO percentage_schemes
                            (scheme_name, source_id, phase, week_number, day_number,
                             exercise_order, sets, reps, intensity_pct, intensity_reference)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT DO NOTHING
                        """,
                        (
                            row.get("scheme_name", "Unknown"),
                            source_id,
                            row.get("phase", "accumulation"),
                            row.get("week_number", 1),
                            row.get("day_number", 1),
                            row.get("exercise_order", 1),
                            row["sets"],
                            row["reps"],
                            row["intensity_pct"],
                            row.get("intensity_reference", "competition_lift"),
                        ),
                    )
                    # rowcount is 0 when ON CONFLICT skipped the row — a skip must
                    # not count as loaded (ING-L3, same class as the fixed I-L2)
                    loaded += cursor.rowcount
                    cursor.execute("RELEASE SAVEPOINT s_row")
                except Exception as e:
                    logger.error(f"Failed to load percentage scheme row: {e}")
                    cursor.execute("ROLLBACK TO SAVEPOINT s_row")
                    continue
            self.conn.commit()
            return loaded

    def load_prilepin_rows(self, rows: list[dict]) -> int:
        """Load rows into prilepin_chart table."""
        with closing(self.conn.cursor()) as cursor:
            loaded = 0
            for row in rows:
                # SAVEPOINT per row — a plain rollback here discarded every earlier
                # uncommitted row of this call while `loaded` still counted them
                # (ING-L7; same class as audit5-M3 in the two loaders above)
                try:
                    cursor.execute("SAVEPOINT pr_row")
                    cursor.execute(
                        """
                        INSERT INTO prilepin_chart
                            (intensity_range_low, intensity_range_high,
                             reps_per_set_low, reps_per_set_high,
                             optimal_total_reps, total_reps_range_low, total_reps_range_high,
                             movement_type, notes)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            row["intensity_range_low"],
                            row["intensity_range_high"],
                            row["reps_per_set_low"],
                            row["reps_per_set_high"],
                            row["optimal_total_reps"],
                            row["total_reps_range_low"],
                            row["total_reps_range_high"],
                            row.get("movement_type", "competition_lifts"),
                            row.get("notes", ""),
                        ),
                    )
                    loaded += 1
                    cursor.execute("RELEASE SAVEPOINT pr_row")
                except Exception as e:
                    logger.error(f"Failed to load Prilepin row: {e}")
                    cursor.execute("ROLLBACK TO SAVEPOINT pr_row")
                    continue
            self.conn.commit()
            return loaded

    # ── JSON import (for pre-structured seed data) ────────────

    def load_json(self, path: Path, source_id: int) -> int:
        """Load pre-structured JSON data.

        Expected JSON format:
        {
            "target_table": "exercises" | "percentage_schemes" | "prilepin_chart",
            "records": [ { ... }, { ... } ]
        }

        Returns the rows stored, not the records read: one that failed or that a
        conflict skipped is not counted (REFAC-10).
        """
        # Explicit UTF-8 so non-ASCII exercise names/notes don't mojibake or
        # raise under cp1252 when PYTHONUTF8 isn't set (I-L5).
        with open(path, encoding="utf-8") as f:
            data = json.load(f)

        target = data.get("target_table", "")
        records = data.get("records", [])

        if target == "exercises":
            loaded = sum(self.load_exercise({**rec, "source_id": source_id}) is not None for rec in records)
        elif target == "percentage_schemes":
            loaded = self.load_percentage_schemes(records, source_id)
        elif target == "prilepin_chart":
            loaded = self.load_prilepin_rows(records)
        else:
            logger.warning(f"Unknown target_table in JSON: {target}")
            return 0
        if loaded < len(records):
            logger.warning(f"{path.name}: {loaded} of {len(records)} {target} record(s) stored")
        return loaded

    # ── Ingestion run tracking ────────────────────────────────

    def create_run(
        self,
        source_id: int,
        file_path: str,
        file_hash: str | None,
        config_snapshot: dict | None = None,
    ) -> int:
        """Create an ingestion_runs row. Returns the run ID."""
        with closing(self.conn.cursor()) as cursor:
            cursor.execute(
                """
                INSERT INTO ingestion_runs
                    (source_id, status, file_path, file_hash, config_snapshot)
                VALUES (%s, 'started', %s, %s, %s)
                RETURNING id
                """,
                (source_id, file_path, file_hash, Json(config_snapshot or {})),
            )
            run_id = cursor.fetchone()[0]
            self.conn.commit()
            logger.info(f"  Created ingestion run #{run_id} for source_id={source_id}")
            return run_id

    def update_run_status(self, run_id: int, status: str) -> None:
        """Update the status field of an ingestion run."""
        with closing(self.conn.cursor()) as cursor:
            cursor.execute(
                "UPDATE ingestion_runs SET status = %s WHERE id = %s",
                (status, run_id),
            )
            self.conn.commit()

    def update_run_progress(
        self, run_id: int, pages_processed: int, last_processed_page: int,
        counters: dict | None = None,
    ) -> None:
        """Checkpoint progress so a failed run can be resumed, with a heartbeat
        (`checkpoint_data.heartbeat_at`): it is how a later run tells a crashed
        `processing` run from a live one (BUG-4, `latest_unfinished_run`).

        `counters`, when given, is what the sections before `last_processed_page`
        produced (chunks, principles, …). It is kept as `checkpoint_data.counters`
        so a resumed run starts its stats there and the completed run's totals
        cover the whole file (BUG-53, `run_counters`)."""
        extra = {} if counters is None else {"counters": _json_safe(counters)}
        with closing(self.conn.cursor()) as cursor:
            cursor.execute(
                """
                UPDATE ingestion_runs
                   SET pages_processed = %s,
                       last_processed_page = %s,
                       status = 'processing',
                       checkpoint_data = COALESCE(checkpoint_data, '{}'::jsonb)
                                         || jsonb_build_object('heartbeat_at', LOCALTIMESTAMP)
                                         || %s::jsonb
                 WHERE id = %s
                """,
                (pages_processed, last_processed_page, Json(extra), run_id),
            )
            self.conn.commit()

    def run_counters(self, run_id: int) -> dict:
        """The counters a run's last checkpoint recorded (`update_run_progress`),
        for a resume to start from (BUG-53). A run checkpointed before counters
        were kept falls back to the stats its `fail_run` stored
        (`error_details.result`) — those include sections past the checkpoint,
        which the resume repeats, so they can run slightly high. `{}` when the
        run recorded neither."""
        with closing(self.conn.cursor()) as cursor:
            cursor.execute(
                """
                SELECT COALESCE(checkpoint_data->'counters', error_details->'result')
                  FROM ingestion_runs
                 WHERE id = %s
                """,
                (run_id,),
            )
            row = cursor.fetchone()
        return row[0] if row and isinstance(row[0], dict) else {}

    def complete_run(self, run_id: int, stats: dict) -> None:
        """Mark a run as completed and record final stats + duration."""
        with closing(self.conn.cursor()) as cursor:
            cursor.execute(
                """
                UPDATE ingestion_runs
                   SET status = 'completed',
                       completed_at = NOW(),
                       duration_seconds = EXTRACT(EPOCH FROM (NOW() - started_at)),
                       chunks_created          = %s,
                       chunks_skipped_dedup    = %s,
                       chunks_quarantined      = %s,
                       principles_extracted    = %s,
                       programs_parsed         = %s,
                       exercises_created       = %s,
                       tables_parsed           = %s,
                       result                  = %s
                 WHERE id = %s
                """,
                (
                    stats.get("chunks_loaded", stats.get("prose_chunks_valid", 0)),
                    stats.get("chunks_skipped_dedup", 0),
                    stats.get("prose_chunks_quarantined", 0),
                    stats.get("principles", 0),
                    stats.get("programs", 0),
                    stats.get("exercises", 0),
                    stats.get("tables_parsed", 0),
                    Json(_json_safe(stats)),
                    run_id,
                ),
            )
            self.conn.commit()
            logger.info(f"  Ingestion run #{run_id} marked completed")

    def fail_run(self, run_id: int, error_message: str, error_details: dict | None = None) -> None:
        """Mark a run as failed, storing the error for debugging."""
        with closing(self.conn.cursor()) as cursor:
            cursor.execute(
                """
                UPDATE ingestion_runs
                   SET status = 'failed',
                       completed_at = NOW(),
                       duration_seconds = EXTRACT(EPOCH FROM (NOW() - started_at)),
                       error_message = %s,
                       error_details = %s
                 WHERE id = %s
                """,
                (error_message, Json(error_details or {}), run_id),
            )
            self.conn.commit()
            logger.error(f"  Ingestion run #{run_id} marked failed: {error_message}")

    def latest_unfinished_run(self, file_hash: str | None, stale_minutes: int,
                              source_id: int | None = None) -> dict | None:
        """The newest `failed`, `started` or `processing` run of this file, as
        `{id, status, last_processed_page, config_snapshot, stale}`, else None.
        `stale` is True when nothing — neither the start nor a checkpoint's
        heartbeat — happened in the last `stale_minutes`: a crash or kill that
        never reached `fail_run` (BUG-4). Whether to resume it is the caller's
        call (`pipeline.resume_decision`).

        BUG-55: with `source_id`, only that source's runs count — the same file
        ingested under another title is another source, and its checkpoint says
        nothing about this one. And an unfinished run made before a completed
        run of the same file and source is never returned: the file has been
        ingested whole since, so that checkpoint is history, not a place to
        resume (a run abandoned for its settings used to come back when the
        settings did)."""
        if not file_hash:
            return None
        source_filter = "AND r.source_id = %s" if source_id is not None else ""
        params = (stale_minutes, file_hash) + ((source_id,) if source_id is not None else ())
        with closing(self.conn.cursor()) as cursor:
            cursor.execute(
                f"""
                SELECT r.id, r.status::text, r.last_processed_page, r.config_snapshot,
                       LOCALTIMESTAMP - GREATEST(r.started_at, COALESCE(
                           (r.checkpoint_data->>'heartbeat_at')::timestamp, r.started_at))
                           > make_interval(mins => %s) AS stale
                  FROM ingestion_runs r
                 WHERE r.file_hash = %s AND r.status IN ('failed', 'started', 'processing')
                   {source_filter}
                   AND NOT EXISTS (
                       SELECT 1 FROM ingestion_runs done
                        WHERE done.file_hash = r.file_hash AND done.source_id = r.source_id
                          AND done.status = 'completed' AND done.id > r.id)
                 ORDER BY r.started_at DESC, r.id DESC
                 LIMIT 1
                """,
                params,
            )
            row = cursor.fetchone()
        if not row:
            return None
        return dict(zip(("id", "status", "last_processed_page", "config_snapshot", "stale"), row, strict=True))

    def log_chunk(self, run_id: int, chunk_id: int, page_number: int | None,
                  section_title: str | None, classification: str | None) -> None:
        """Link a chunk to its ingestion run for rollback support."""
        self.log_chunks(run_id, [(chunk_id, page_number, section_title, classification)])

    def log_chunks(self, run_id: int,
                   entries: list[tuple[int, int | None, str | None, str | None]]) -> None:
        """Link many chunks to their ingestion run in one statement and one
        commit (PERF-24). `entries` are (chunk_id, page_number, section_title,
        classification)."""
        if not entries:
            return
        rows = ", ".join(["(%s, %s, %s, %s, %s)"] * len(entries))
        with closing(self.conn.cursor()) as cursor:
            cursor.execute(
                f"""
                INSERT INTO ingestion_chunk_log
                    (ingestion_run_id, chunk_id, page_number, section_title, classification)
                VALUES {rows}
                """,
                tuple(value for entry in entries for value in (run_id, *entry)),
            )
            self.conn.commit()

    def close(self):
        self.conn.close()
