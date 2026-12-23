#!/usr/bin/env python3
"""Run the Makefile's targets without `make` (UTIL-1).

    python tasks.py                  # list the targets
    python tasks.py test             # = make test
    python tasks.py lint typecheck   # several, stopping at the first failure
    python tasks.py restore FILE=backups/x.dump CONFIRM=yes   # NAME=value, as with make

`make` isn't on PATH on the Windows dev machine, so the test lists and pinned
tool versions were copied out of the Makefile by hand for every run. This reads
the Makefile itself: the variables, prerequisites and recipes stay in one place
and a target added there works here at once. Standard library only.

It understands what this Makefile uses: `:=` / `=` / `?=` variables, `$(NAME)`,
prerequisites, and recipes of plain commands joined by `&&`, with `cd DIR` and
leading `NAME=value` assignments. Anything needing a real shell (pipes,
redirects, `;`) or a make function is refused, never guessed at.
"""

import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent
# `reset` drops the database volume, and with it the corpus.
REFUSED = {"reset": "it deletes the database volume, corpus included"}
HIDDEN = {"help"}


class TaskError(Exception):
    """A Makefile construct or target this runner won't handle."""


@dataclass
class Target:
    prerequisites: list[str] = field(default_factory=list)
    recipe: list[str] = field(default_factory=list)


@dataclass
class Command:
    argv: list[str]
    cwd: Path
    env: dict[str, str]


def parse_makefile(text: str) -> tuple[dict[str, str], dict[str, Target]]:
    """(variables, targets), both unexpanded. Backslash-continued lines are joined."""
    text = re.sub(r"[ \t]*\\\r?\n[ \t]*", " ", text)
    variables: dict[str, str] = {}
    targets: dict[str, Target] = {}
    current: Target | None = None
    for line in text.splitlines():
        if line.startswith("\t"):
            if current is not None and line.strip():
                current.recipe.append(line.strip())
            continue
        line = re.sub(r"(^|\s)#.*$", "", line).rstrip()
        if not line:
            continue
        if m := re.match(r"(?:export\s+)?([A-Za-z_]\w*)\s*(:=|\?=|=)\s*(.*)$", line):
            name, op, value = m.groups()
            if op == "?=":
                value = os.environ.get(name, variables.get(name, value))
            variables[name] = value
            current = None
        elif m := re.match(r"([\w.-]+(?:\s+[\w.-]+)*)\s*:(?!=)\s*(.*)$", line):
            for name in m.group(1).split():
                if name.startswith("."):              # .PHONY and friends
                    current = None
                    continue
                current = targets.setdefault(name, Target())
                current.prerequisites += m.group(2).split()
        else:
            current = None
    return variables, targets


def expand(text: str, variables: dict[str, str], _depth: int = 0) -> str:
    if _depth > 20:
        raise TaskError(f"variables refer to each other in a loop: {text[:80]}")

    def value(m: re.Match) -> str:
        if m.group(0) == "$$":
            return "$"
        name = m.group(1) or m.group(2)
        if name not in variables:
            raise TaskError(f"can't expand $({name}): not a variable set in the Makefile")
        return expand(variables[name], variables, _depth + 1)

    return re.sub(r"\$\$|\$\(([^)]*)\)|\$\{([^}]*)\}", value, text)


def parse_recipe_line(line: str, variables: dict[str, str], root: Path = ROOT) -> list[Command]:
    """The commands of one recipe line, with the directory each runs in."""
    line = expand(line.lstrip("@-+ "), variables)
    lexer = shlex.shlex(line, posix=True, punctuation_chars="&|;<>()")
    lexer.whitespace_split = True
    steps: list[list[str]] = [[]]
    for token in lexer:
        if token == "&&":
            steps.append([])
        elif token and set(token) <= set("&|;<>()"):
            raise TaskError(f"needs a shell ({token!r}): {line[:100]}")
        else:
            steps[-1].append(token)
    cwd, commands = root, []
    for tokens in steps:
        env: dict[str, str] = {}
        while tokens and (m := re.match(r"([A-Za-z_]\w*)=(.*)$", tokens[0], re.S)):
            env[m.group(1)] = m.group(2)
            tokens = tokens[1:]
        if not tokens:
            raise TaskError(f"empty command in: {line[:100]}")
        if tokens[0] == "cd":
            if len(tokens) != 2:
                raise TaskError(f"can't follow {' '.join(tokens)!r}")
            cwd = cwd / tokens[1]
        else:
            commands.append(Command(tokens, cwd, env))
    return commands


def run_command(command: Command) -> int:
    if command.argv[0] == "echo":
        print(*command.argv[1:])
        return 0
    exe = shutil.which(command.argv[0])               # resolves npm to npm.cmd on Windows
    if exe is None:
        print(f"tasks.py: {command.argv[0]} is not on PATH", file=sys.stderr)
        return 127
    env = {**os.environ, "PYTHONUTF8": "1", **command.env}
    process = subprocess.Popen([exe, *command.argv[1:]], cwd=command.cwd, env=env)
    while True:
        try:
            return process.wait()
        except KeyboardInterrupt:
            pass                                      # the child got Ctrl-C too; let it shut down


def run_target(name: str, variables: dict[str, str], targets: dict[str, Target], done: set[str],
               root: Path = ROOT, run: Callable[[Command], int] = run_command) -> int:
    """Run a target's prerequisites, then its recipe; stop at the first failure."""
    if name in done:
        return 0
    if name in REFUSED:
        raise TaskError(f"won't run {name!r}: {REFUSED[name]}")
    if name not in targets:
        raise TaskError(f"no target {name!r} in the Makefile")
    done.add(name)
    target = targets[name]
    for prerequisite in target.prerequisites:
        if code := run_target(prerequisite, variables, targets, done, root, run):
            return code
    for line in target.recipe:
        ignore_failure = line.startswith(("-", "@-"))
        for command in parse_recipe_line(line, variables, root):
            code = run(command)
            if code and not ignore_failure:
                print(f"tasks.py: {name} failed (exit {code})", file=sys.stderr)
                return code
            if code:
                break
    return 0


def split_overrides(argv: list[str]) -> tuple[list[str], dict[str, str]]:
    """(targets, {variable: value}) from `restore FILE=x`. A value is taken as it
    is: `$` isn't expanded, and a Windows path keeps its backslashes through shlex."""
    names, overrides = [], {}
    for arg in argv:
        if m := re.match(r"([A-Za-z_]\w*)=(.*)$", arg, re.S):
            overrides[m.group(1)] = m.group(2).replace("$", "$$").replace("\\", "\\\\")
        else:
            names.append(arg)
    return names, overrides


def main(argv: list[str] | None = None) -> int:
    names, overrides = split_overrides(sys.argv[1:] if argv is None else argv)
    variables, targets = parse_makefile((ROOT / "Makefile").read_text(encoding="utf-8"))
    if unknown := [n for n in overrides if n not in variables]:
        print(f"tasks.py: the Makefile has no variable {', '.join(unknown)}", file=sys.stderr)
        return 2
    variables.update(overrides)
    if not names or names[0] in ("-h", "--help", "help"):
        print("usage: python tasks.py TARGET [TARGET ...]\n\ntargets (from the Makefile):")
        print("\n".join(f"  {t}" for t in targets if t not in REFUSED and t not in HIDDEN))
        return 0
    done: set[str] = set()
    try:
        for name in names:
            if code := run_target(name, variables, targets, done):
                return code
    except TaskError as e:
        print(f"tasks.py: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
