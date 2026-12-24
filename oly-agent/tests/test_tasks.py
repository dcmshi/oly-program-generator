"""tasks.py — the Makefile runner for machines without make (UTIL-1). Runs no command."""
import importlib.util
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("oly_tasks", ROOT / "tasks.py")
tasks = importlib.util.module_from_spec(_spec)
sys.modules["oly_tasks"] = tasks          # dataclasses looks the module up by name
_spec.loader.exec_module(tasks)

MAKEFILE = """\
export PYTHONUTF8 := 1
.PHONY: test lint
# a comment
LIST := \\
\ttests/a.py \\
\ttests/b.py
VERSION := 1.2   # pinned
test: one two
one:
\tcd sub && tool run $(LIST) -q && tool report
two:
\t@FOO=1 tool two@$(VERSION)
reset:
\ttool wipe
"""


def _run(name, text=MAKEFILE, codes=None):
    ran = []

    def fake(command):
        ran.append(command)
        return (codes or {}).get(command.argv[1], 0)
    code = tasks.run_target(name, *tasks.parse_makefile(text), set(), Path("/r"), fake)
    return code, ran


def test_prerequisites_run_in_order_with_lists_expanded():
    code, ran = _run("test")
    assert code == 0
    assert [c.argv for c in ran] == [["tool", "run", "tests/a.py", "tests/b.py", "-q"], ["tool", "report"],
                                     ["tool", "two@1.2"]]
    assert ran[0].cwd == ran[1].cwd == Path("/r/sub") and ran[2].cwd == Path("/r")
    assert ran[2].env == {"FOO": "1"}


def test_the_first_failure_stops_the_run():
    code, ran = _run("test", codes={"run": 5})
    assert code == 5 and len(ran) == 1


def test_reset_and_unknown_targets_are_refused():
    for name in ("reset", "nope"):
        with pytest.raises(tasks.TaskError):
            _run(name)


@pytest.mark.parametrize("recipe", ["a | b", "a; b", "a > f", "a $(shell b)", "a $(MISSING)"])
def test_what_needs_a_shell_is_refused(recipe):
    with pytest.raises(tasks.TaskError):
        _run("t", f"t:\n\t{recipe}\n")


def test_every_target_of_the_real_makefile_parses():
    variables, targets = tasks.parse_makefile((ROOT / "Makefile").read_text(encoding="utf-8"))
    assert {"test", "lint", "typecheck", "up", "migrate", "web", "worker", "css"} <= set(targets)
    for name, target in targets.items():
        if name not in tasks.HIDDEN:
            for line in target.recipe:
                tasks.parse_recipe_line(line, variables)
    for var, target in (("AGENT_TESTS", "test-agent"), ("INGESTION_TESTS", "test-ingestion")):
        listed = variables[var].split()
        assert len(listed) > 20 and all(re.fullmatch(r"tests/test_\w+\.py", t) for t in listed)
        [command] = tasks.parse_recipe_line(targets[target].recipe[0], variables)
        assert [a for a in command.argv if a.startswith("tests/")] == listed
