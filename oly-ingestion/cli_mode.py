# cli_mode.py
"""Whether a maintenance script writes, said out loud at the start (UTIL-7).

Six scripts write unless `--dry-run` is passed (quarantine_chunks,
retag_chunks, reembed, relabel_chunk_types, dedupe_principles,
backfill_context); four write only with `--apply` (normalize_rep_notation,
tag_source_population, principle_audit, mine_accessories). The defaults are
unchanged. `add_write_flags` lets the first six take an explicit `--apply` too,
so `--apply` / `--dry-run` mean the same everywhere, and all ten print
`print_mode` first.
"""

import argparse


def add_write_flags(parser: argparse.ArgumentParser, *, dry_run_help: str) -> None:
    """`--dry-run` and `--apply` for a script that writes by default. Passing
    both is an error; passing neither still writes."""
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true", help=dry_run_help)
    group.add_argument("--apply", action="store_true",
                       help="write the changes (already the default; accepted so the command says so)")


def print_mode(writes: bool, target: str, *, how: str = "") -> None:
    """The first line of a run: `WRITING: <target>` or `DRY RUN: <target> will
    not be changed`, with `how` naming the flag that switches it."""
    line = f"WRITING: {target}" if writes else f"DRY RUN: {target} will not be changed"
    print(f"{line} ({how})" if how else line, flush=True)
