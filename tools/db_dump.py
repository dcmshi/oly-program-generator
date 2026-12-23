#!/usr/bin/env python3
"""Back the database up to backups/, or restore one of those dumps (UTIL-18).

    make backup                                   # backups/oly_programming_<date>.dump
    make restore FILE=backups/x.dump CONFIRM=yes  # REPLACES what the database holds

Runs pg_dump / pg_restore inside the compose stack's Postgres container, custom
format. A backup is written beside its final name and renamed once pg_dump has
succeeded and the file starts like a dump, and never replaces an existing file:
the root's 0-byte oly_backup_20260318.dump is what a shell redirect leaves behind
when pg_dump fails.
"""

import argparse
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONTAINER = "oly-postgres"
MAGIC = b"PGDMP"                       # how every custom-format dump starts


def _database() -> list[str]:
    return ["-U", os.environ.get("POSTGRES_USER") or "oly", "-d", os.environ.get("POSTGRES_DB") or "oly_programming"]


def _is_dump(path: Path) -> bool:
    with open(path, "rb") as f:
        return f.read(len(MAGIC)) == MAGIC


def new_backup_path(folder: Path, now: datetime) -> Path:
    path = folder / f"oly_programming_{now:%Y-%m-%d}.dump"
    return path if not path.exists() else folder / f"oly_programming_{now:%Y-%m-%d_%H%M%S}.dump"


def backup(folder: Path, run=subprocess.run) -> int:
    folder.mkdir(parents=True, exist_ok=True)
    path = new_backup_path(folder, datetime.now())
    partial = path.with_name(path.name + ".partial")
    with open(partial, "wb") as out:
        code = run(["docker", "exec", CONTAINER, "pg_dump", *_database(), "-Fc"], stdout=out).returncode
    if code or not _is_dump(partial):
        partial.unlink()
        print(f"backup failed (pg_dump exit {code}) — nothing written", file=sys.stderr)
        return code or 1
    partial.rename(path)
    print(f"{path} ({path.stat().st_size / 1e6:.1f} MB)")
    return 0


def restore(file: str, confirm: str, run=subprocess.run) -> int:
    path = Path(file) if file else None
    if path is None or not path.is_file():
        print(f"restore: no such file: {file or '(set FILE=backups/….dump)'}", file=sys.stderr)
        return 2
    if not _is_dump(path):
        print(f"restore: {path} is not a pg_dump custom-format file ({path.stat().st_size} bytes)", file=sys.stderr)
        return 2
    if confirm != "yes":
        print(f"restore: this drops and replaces every table with the ones in {path}. Back up first, then add CONFIRM=yes",
              file=sys.stderr)
        return 2
    with open(path, "rb") as dump:
        return run(["docker", "exec", "-i", CONTAINER, "pg_restore", *_database(), "--clean", "--if-exists"],
                   stdin=dump).returncode


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backup")
    b.add_argument("--folder", type=Path, default=ROOT / "backups")
    r = sub.add_parser("restore")
    r.add_argument("--file", default="")
    r.add_argument("--confirm", default="")
    args = ap.parse_args(argv)
    return backup(args.folder) if args.cmd == "backup" else restore(args.file, args.confirm)


if __name__ == "__main__":
    sys.exit(main())
