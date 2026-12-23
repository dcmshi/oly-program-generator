#!/usr/bin/env python3
"""Delete tool caches and coverage output (UTIL-18). `--dry-run` only lists them.

Only names no person writes to: Python / pytest / ruff caches and coverage files.
Never a virtualenv, node_modules, sources/ (paid OCR and web caches), logs/ or a dump.
"""

import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CACHE_DIRS = {"__pycache__", ".pytest_cache", ".ruff_cache", "htmlcov"}
KEEP = {".git", ".venv", "venv", "node_modules", ".claude", "sources", "logs", "backups"}


def targets(folder: Path) -> list[Path]:
    out = []
    for path in sorted(folder.iterdir()):
        if path.is_symlink():
            continue
        if path.is_dir():
            if path.name in CACHE_DIRS:
                out.append(path)
            elif path.name not in KEEP:
                out += targets(path)
        elif path.name == ".coverage" or path.name.startswith(".coverage."):
            out.append(path)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--root", type=Path, default=ROOT, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    found = targets(args.root)
    for path in found:
        print(path.relative_to(args.root).as_posix())
        if not args.dry_run:
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)      # a running process may hold a .pyc open
            else:
                path.unlink(missing_ok=True)
    print(f"{len(found)} {'found' if args.dry_run else 'removed'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
