# tests/test_tools.py
"""
The scripts under tools/ and what calls them: the repo checks behind the commit
hooks (UTIL-16), the dump and clean targets (UTIL-18), NAME=value in tasks.py, and
that CI and the hooks name no tool version of their own (UTIL-15).

No Docker: the dump commands get a fake runner.
"""

import importlib.util
import re
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


check_repo = _load("oly_check_repo", ROOT / "tools" / "check_repo.py")
db_dump = _load("oly_db_dump", ROOT / "tools" / "db_dump.py")
clean = _load("oly_clean", ROOT / "tools" / "clean.py")
tasks = _load("oly_tasks_tools", ROOT / "tasks.py")
MAKEFILE = (ROOT / "Makefile").read_text(encoding="utf-8")


def _file(root: Path, rel: str, text: str = "") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ── check_repo ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("check", ["sys-path", "llm-client"])
def test_the_repo_keeps_its_own_rules(check):
    assert check_repo.CHECKS[check](ROOT) == []


@pytest.mark.parametrize(("rel", "line", "caught"), [
    ("oly-agent/x.py", "sys.path.insert(0, str(Path(__file__).parent.parent))", True),
    ("oly-agent/x.py", "sys.path.insert(0, str(Path(__file__).parent))", False),              # its own directory
    ("oly-agent/web/x.py", "sys.path.append(str(Path(__file__).resolve().parents[2]))", True),
    ("oly-agent/web/x.py", "sys.path.insert(0, str(Path(__file__).resolve().parents[1]))", False),
    ("oly-agent/x.py", "REPO = Path(__file__).resolve().parents[1]\nsys.path.insert(0, str(REPO))", True),
    ("oly-agent/x.py", "REPO = Path(__file__).parents[1]\nsys.path.insert(0, str(REPO / 'oly-ingestion'))", False),
    ("shared/x.py", "sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))", True),
    ("oly-agent/x.py", "# sys.path.insert(0, str(Path(__file__).parent.parent))", False),
    ("oly-agent/x.py", "sys.path.insert(0, some_argument)", False),
])
def test_only_a_repo_root_insert_is_refused(tmp_path, rel, line, caught):
    _file(tmp_path, rel, line)
    assert bool(check_repo.check_sys_path(tmp_path)) is caught


def test_llm_clients_belong_to_the_shared_modules(tmp_path):
    for rel in ("shared/llm.py", "shared/llm_client.py", "shared/llm/client.py", "oly-agent/tests/test_x.py"):
        _file(tmp_path, rel, "anthropic.Anthropic(api_key=k)")
    assert check_repo.check_llm_client(tmp_path) == []
    _file(tmp_path, "oly-agent/a.py", "import anthropic\nc = anthropic.Anthropic(api_key=k)")
    _file(tmp_path, "shared/other.py", "c = AsyncAnthropic()")
    _file(tmp_path, "oly-agent/.venv/lib/b.py", "Anthropic()")                               # not ours
    found = check_repo.check_llm_client(tmp_path)
    assert [f.split(": ")[0] for f in found] == ["oly-agent/a.py:2", "shared/other.py:1"]


def test_a_test_file_outside_the_lists_is_named(tmp_path):
    _file(tmp_path, "Makefile", "AGENT_TESTS := \\\n\ttests/test_a.py \\\n\ttests/test_gone.py\n\n"
                                "INGESTION_TESTS := \\\n\ttests/test_b.py\n")
    for rel in ("oly-agent/tests/test_a.py", "oly-agent/tests/test_new.py", "oly-agent/tests/conftest.py",
                "oly-ingestion/tests/test_b.py", "oly-ingestion/tests/test_live.py"):
        _file(tmp_path, rel)
    _file(tmp_path, "oly-ingestion/tests/conftest.py", '_LIVE_SUITES = {\n    "test_live.py": ("live_db",),\n}\n')
    new, gone = check_repo.check_makefile(tmp_path)
    assert "test_new.py" in new and "AGENT_TESTS" in new and "test_gone.py" in gone


def test_the_css_check_is_skipped_without_the_build_tool(tmp_path, capsys):
    assert check_repo.check_tailwind(tmp_path) == [] and "skipped" in capsys.readouterr().out


def test_the_exit_code_follows_the_problems(tmp_path, capsys):
    _file(tmp_path, "oly-agent/a.py", "Anthropic()")
    assert check_repo.main(["sys-path", "--root", str(tmp_path)]) == 0
    assert check_repo.main(["sys-path", "llm-client", "--root", str(tmp_path)]) == 1
    assert "oly-agent/a.py:1" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        check_repo.main(["no-such-check"])


# ── db_dump ──────────────────────────────────────────────────────────────────

def _pg_dump(content=b"PGDMP data", code=0, seen=None):
    def run(argv, stdout=None, stdin=None):
        if seen is not None:
            seen.append(argv)
        if stdout is not None:
            stdout.write(content)
        return SimpleNamespace(returncode=code)
    return run


def test_a_backup_never_overwrites_and_leaves_no_partial(tmp_path):
    assert db_dump.backup(tmp_path, _pg_dump(b"PGDMP one")) == 0
    assert db_dump.backup(tmp_path, _pg_dump(b"PGDMP two")) == 0                  # same day
    files = sorted(tmp_path.iterdir(), key=lambda p: len(p.name))
    assert [f.read_bytes() for f in files] == [b"PGDMP one", b"PGDMP two"]
    assert db_dump.new_backup_path(tmp_path / "new", datetime(2026, 3, 1)).name == "oly_programming_2026-03-01.dump"


@pytest.mark.parametrize("run", [_pg_dump(b"", 1), _pg_dump(b"", 0), _pg_dump(b"pg_dump: error", 0)],
                         ids=["failed", "empty", "not-a-dump"])
def test_a_failed_backup_leaves_nothing_behind(tmp_path, run, capsys):
    """The repo root holds a 0-byte dump from a plain `>` redirect."""
    assert db_dump.backup(tmp_path, run) != 0
    assert list(tmp_path.iterdir()) == [] and "nothing written" in capsys.readouterr().err


def test_restore_wants_a_real_dump_and_an_explicit_yes(tmp_path):
    seen: list = []
    run = _pg_dump(seen=seen)
    dump, empty = tmp_path / "x.dump", tmp_path / "empty.dump"
    dump.write_bytes(b"PGDMP data")
    empty.write_bytes(b"")
    for file, confirm in (("", "yes"), (str(tmp_path / "none.dump"), "yes"), (str(empty), "yes"),
                          (str(dump), ""), (str(dump), "y")):
        assert db_dump.restore(file, confirm, run) == 2, (file, confirm)
    assert not seen
    assert db_dump.restore(str(dump), "yes", run) == 0
    assert seen[0][:4] == ["docker", "exec", "-i", "oly-postgres"] and "pg_restore" in seen[0]


# ── clean ────────────────────────────────────────────────────────────────────

def test_clean_takes_caches_only(tmp_path):
    kept = [_file(tmp_path, r) for r in (
        "oly-agent/a.py", "oly-agent/.venv/x/__pycache__/a.pyc", "oly-ingestion/sources/.ocr_cache/a.json",
        "oly-ingestion/sources/__pycache__/a", "backups/a.dump", "a.dump", "logs/a.log", ".coveragerc")]
    gone = [_file(tmp_path, r) for r in (
        "oly-agent/__pycache__/a.pyc", "oly-agent/.pytest_cache/v/x", "oly-agent/.coverage", ".ruff_cache/x")]
    assert clean.main(["--dry-run", "--root", str(tmp_path)]) == 0 and all(p.exists() for p in gone)
    assert clean.main(["--root", str(tmp_path)]) == 0
    assert all(p.exists() for p in kept) and not any(p.exists() for p in gone)


# ── tasks.py NAME=value ──────────────────────────────────────────────────────

def test_overrides_reach_the_recipe_as_typed():
    names, overrides = tasks.split_overrides(["restore", r"FILE=backups\my dump$1.dump", "CONFIRM=yes"])
    assert names == ["restore"]
    variables, targets = tasks.parse_makefile(MAKEFILE)
    variables.update(overrides)
    [command] = tasks.parse_recipe_line(targets["restore"].recipe[0], variables)
    assert command.argv[-2:] == [r"--file=backups\my dump$1.dump", "--confirm=yes"]


def test_restore_without_arguments_passes_blanks(monkeypatch):
    monkeypatch.delenv("FILE", raising=False)
    monkeypatch.delenv("CONFIRM", raising=False)
    variables, targets = tasks.parse_makefile(MAKEFILE)
    [command] = tasks.parse_recipe_line(targets["restore"].recipe[0], variables)
    assert command.argv[-2:] == ["--file=", "--confirm="]           # which db_dump refuses


def test_an_unknown_variable_is_refused(capsys):
    assert tasks.main(["lint", "FIEL=x"]) == 2 and "FIEL" in capsys.readouterr().err


# ── CI and the hooks ─────────────────────────────────────────────────────────

CI = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
HOOKS = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))


def _steps():
    return [(job, step) for job, spec in CI["jobs"].items() for step in spec["steps"]]


def test_tool_versions_are_written_in_the_makefile_only():
    assert re.search(r"^RUFF_VERSION := \d", MAKEFILE, re.M) and re.search(r"^TY_VERSION := \d", MAKEFILE, re.M)
    for name in (".github/workflows/ci.yml", ".pre-commit-config.yaml", "tasks.py"):
        assert not re.search(r"\b(ruff|ty)@", (ROOT / name).read_text(encoding="utf-8")), name


def test_every_make_target_ci_runs_exists():
    _, targets = tasks.parse_makefile(MAKEFILE)
    used = {t for _, step in _steps() for line in step.get("run", "").splitlines()
            if line.strip().startswith("make ") for t in line.split()[1:] if "=" not in t}
    assert {"lint", "check", "coverage-agent", "coverage-ingestion", "typecheck-agent", "typecheck-ingestion",
            "test-integration"} <= used <= set(targets)
    # the coverage targets run the same lists as `make test`
    for subsystem, variable in (("agent", "AGENT_TESTS"), ("ingestion", "INGESTION_TESTS")):
        assert all(f"$({variable})" in targets[f"{t}-{subsystem}"].recipe[0] for t in ("test", "coverage"))


def test_the_coverage_floors_name_real_modules():
    """A renamed module would drop out of the floor without a word."""
    import configparser
    for subsystem in ("oly-agent", "oly-ingestion"):
        ini = configparser.ConfigParser()
        ini.read(ROOT / subsystem / "coverage-floor.ini", encoding="utf-8")
        patterns = ini["report"]["include"].split()
        assert int(ini["report"]["fail_under"]) >= 90 and patterns
        gone = [p for p in patterns if not list(ROOT.glob(p.removeprefix("*/")))]
        assert not gone, f"{subsystem}/coverage-floor.ini: {gone}"


def test_ci_installs_from_the_lockfiles():
    syncs = [(job, step["run"]) for job, step in _steps() if "uv sync" in step.get("run", "")]
    assert syncs and all("--locked" in line for _, run in syncs for line in run.splitlines() if "uv sync" in line)


def test_the_db_job_matches_the_compose_stack():
    compose = yaml.safe_load((ROOT / "oly-ingestion" / "docker-compose.yml").read_text(encoding="utf-8"))
    job = CI["jobs"]["integration-db"]
    assert job["services"]["postgres"]["image"] == compose["services"]["db"]["image"]
    env = job["env"]
    # migrations/db_url.py would send a localhost:5432 URL to the compose stack's 5433
    assert env["ALEMBIC_DATABASE_URL"] == env["DATABASE_URL"]
    assert not [k for k in env if k.endswith("_API_KEY")] and "INTEGRATION_TESTS" not in env
    order = [s.get("run", "") for s in job["steps"]]
    trip = next(i for i, r in enumerate(order) if "downgrade base" in r)
    assert order[trip].count("alembic upgrade head") == 2
    assert trip < next(i for i, r in enumerate(order) if "make test-integration" in r)


def test_every_hook_runs_a_script_of_the_repo():
    hooks = [h for repo in HOOKS["repos"] for h in repo["hooks"]]
    assert all(repo["repo"] == "local" for repo in HOOKS["repos"]) and len(hooks) >= 5
    checks = set()
    for hook in hooks:
        python, script, *args = hook["entry"].split()
        assert python == "python" and (ROOT / script).is_file() and hook["language"] == "system"
        if script == "tools/check_repo.py":
            checks |= set(args)
        for key in ("files",):
            if key in hook:
                re.compile(hook[key])
    assert checks == set(check_repo.CHECKS)
