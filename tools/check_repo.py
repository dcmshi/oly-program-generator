#!/usr/bin/env python3
"""Repo rules that were prose only, as commands (UTIL-16). Standard library only.

    python tools/check_repo.py                    # every check
    python tools/check_repo.py sys-path llm-client

    sys-path    no `sys.path.insert(<repo root>)`: `shared` is an installed package (CLEAN-5)
    llm-client  the Anthropic SDK client is built only in shared/llm*.py
    makefile    every tests/test_*.py is in a Makefile list or a declared live suite (TEST-3)
    tailwind    web/static/tailwind.css is what the templates compile to; needs the
                build tool that `make css` installs, and is skipped without it

Exit code 1 when a rule is broken. `.pre-commit-config.yaml` and `make check` run these.
"""

import argparse
import ast
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SUBSYSTEMS = (("oly-agent", "AGENT_TESTS"), ("oly-ingestion", "INGESTION_TESTS"))
_SKIP_DIRS = {".venv", "venv", "node_modules", "__pycache__", ".git", ".claude", "sources", "logs", "backups"}


def python_files(root: Path) -> list[Path]:
    out = []
    for path in sorted(root.iterdir()):
        if path.is_dir():
            if path.name not in _SKIP_DIRS:
                out += python_files(path)
        elif path.suffix == ".py":
            out.append(path)
    return out


# ── sys-path ─────────────────────────────────────────────────────────────────

def _resolve(node: ast.AST, file: Path, names: dict[str, ast.AST], depth: int = 0) -> Path | None:
    """The directory an expression like `str(Path(__file__).resolve().parents[1])`
    names, for a file at `file`; None when it can't be told from the source."""
    if depth > 20:
        return None

    def go(n: ast.AST) -> Path | None:
        return _resolve(n, file, names, depth + 1)
    if isinstance(node, ast.Name):
        if node.id == "__file__":
            return file
        return go(names[node.id]) if node.id in names else None
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in ("resolve", "absolute"):
            return go(func.value)
        called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if called in ("str", "Path", "abspath", "realpath", "fspath") and len(node.args) == 1:
            return go(node.args[0])
        if called == "dirname" and node.args:
            base = go(node.args[0])
            return base.parent if base else None
        return None
    if isinstance(node, ast.Attribute) and node.attr == "parent":
        base = go(node.value)
        return base.parent if base else None
    if (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute) and node.value.attr == "parents"
            and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, int)):
        base = go(node.value.value)
        return base.parents[node.slice.value] if base and node.slice.value < len(base.parents) else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) and isinstance(node.right, ast.Constant):
        base = go(node.left)
        return base / str(node.right.value) if base else None
    return None


def check_sys_path(root: Path) -> list[str]:
    problems = []
    for file in python_files(root):
        tree = ast.parse(file.read_text(encoding="utf-8"), filename=str(file))
        names = {t.id: n.value for n in ast.walk(tree) if isinstance(n, ast.Assign)
                 for t in n.targets if isinstance(t, ast.Name)}
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and node.args and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ("insert", "append") and ast.unparse(node.func.value) == "sys.path"):
                continue
            if _resolve(node.args[-1], file, names) == root:
                problems.append(f"{file.relative_to(root).as_posix()}:{node.lineno}: puts the repo root on sys.path — "
                                "`shared` is installed in both venvs, import it directly")
    return problems


# ── llm-client ───────────────────────────────────────────────────────────────

_CLIENTS = {"Anthropic", "AsyncAnthropic", "AnthropicBedrock", "AnthropicVertex"}


def check_llm_client(root: Path) -> list[str]:
    problems = []
    for file in python_files(root):
        rel = file.relative_to(root).as_posix()
        if re.match(r"shared/llm(\w*\.py$|/)", rel) or "/tests/" in rel:
            continue
        for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"), filename=str(file))):
            if isinstance(node, ast.Call):
                name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                if name in _CLIENTS:
                    problems.append(f"{rel}:{node.lineno}: builds {name}() itself — use "
                                    "shared.llm.create_llm_client(settings), which owns provider, routing and retries")
    return problems


# ── makefile ─────────────────────────────────────────────────────────────────

def check_makefile(root: Path) -> list[str]:
    makefile = (root / "Makefile").read_text(encoding="utf-8")
    problems = []
    for subsystem, variable in SUBSYSTEMS:
        tests = root / subsystem / "tests"
        m = re.search(rf"^{variable} := \\\r?\n((?:\t.*\r?\n?)+)", makefile, re.M)
        listed = re.findall(r"tests/(test_\w+\.py)", m.group(1)) if m else []
        conftest = (tests / "conftest.py").read_text(encoding="utf-8")
        live = re.search(r"_LIVE_SUITES\s*=\s*\{(.*?)\n\}", conftest, re.S)
        declared = set(re.findall(r'"(test_\w+\.py)"', live.group(1))) if live else set()
        on_disk = {p.name for p in tests.glob("test_*.py")}
        problems += [f"{subsystem}/tests/{n}: not in the Makefile's {variable}, so CI never runs it"
                     for n in sorted(on_disk - set(listed) - declared)]
        problems += [f"Makefile: {variable} lists {n}, which doesn't exist" for n in sorted(set(listed) - on_disk)]
    return problems


# ── tailwind ─────────────────────────────────────────────────────────────────

def check_tailwind(root: Path) -> list[str]:
    source = root / "oly-agent" / "web" / "tailwind"
    committed = root / "oly-agent" / "web" / "static" / "tailwind.css"
    cli = source / "node_modules" / "tailwindcss" / "lib" / "cli.js"
    node = shutil.which("node")
    if node is None or not cli.is_file():
        print("tailwind: skipped — the build tool isn't installed (`make css` installs it)")
        return []
    with tempfile.TemporaryDirectory() as tmp:
        built = Path(tmp) / "tailwind.css"
        run = subprocess.run([node, str(cli), "-c", "tailwind.config.js", "-i", "input.css", "-o", str(built), "--minify"],
                             cwd=source, capture_output=True, text=True, encoding="utf-8")
        if run.returncode or not built.is_file():
            return [f"tailwind: the build failed: {run.stderr.strip()[-400:]}"]
        # git may check the committed file out with CRLF
        same = built.read_bytes().replace(b"\r\n", b"\n").strip() == \
            committed.read_bytes().replace(b"\r\n", b"\n").strip()
    return [] if same else ["oly-agent/web/static/tailwind.css is not what the templates compile to — "
                            "run `make css` and commit the result"]


CHECKS = {"sys-path": check_sys_path, "llm-client": check_llm_client, "makefile": check_makefile,
          "tailwind": check_tailwind}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("checks", nargs="*", metavar="CHECK", help=f"{', '.join(CHECKS)} (default: all)")
    ap.add_argument("--root", type=Path, default=ROOT, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if unknown := [c for c in args.checks if c not in CHECKS]:
        ap.error(f"unknown check(s): {', '.join(unknown)}")
    problems = [p for name in (args.checks or CHECKS) for p in CHECKS[name](args.root.resolve())]
    print("\n".join(problems) if problems else "ok")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
