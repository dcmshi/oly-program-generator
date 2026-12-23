# tests/test_invariants_static.py
"""
Static checks for the CLAUDE.md rules nothing else enforces: they read the
source, import nothing heavy and need no DB or keys.

  * TEST-31 — nothing reachable from orchestrator.py imports `web`; LLM clients
    are built only in shared/llm.py; no call site hardcodes a model id;
  * TEST-6  — every reader of programming_principles filters duplicate_of;
  * TEST-32 — the profile SQL carries every field the session prompt uses;
  * TEST-16 — passlib stays out (it is incompatible with bcrypt 5).
"""

import ast
import asyncio
import re
from datetime import date
from functools import cache
from pathlib import Path
from unittest.mock import AsyncMock

_REPO = Path(__file__).resolve().parents[2]
_AGENT, _INGESTION, _SHARED = _REPO / "oly-agent", _REPO / "oly-ingestion", _REPO / "shared"
_SKIP_DIRS = {".venv", "tests", "__pycache__", "node_modules", "sources", "logs"}


def _sources(*roots: Path) -> list[Path]:
    """Production .py files under `roots` (no tests, venvs or data folders)."""
    out = [p for root in roots for p in sorted(root.rglob("*.py"))
           if not _SKIP_DIRS & set(p.relative_to(root).parts)]
    assert out, roots
    return out


@cache
def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _rel(path: Path) -> str:
    return path.relative_to(_REPO).as_posix()


# ── TEST-31: module boundaries ───────────────────────────────────────────────

def _imported_names(path: Path, package: str) -> set[str]:
    """Every dotted name `path` may import, function-level imports included
    (`from a import b` gives both a and a.b — b may be a submodule)."""
    names: set[str] = set()
    for node in ast.walk(_tree(path)):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parent = package.split(".")[:len(package.split(".")) - node.level + 1] if package else []
                base = ".".join([*parent, base] if base else parent)
            names.add(base)
            names |= {f"{base}.{a.name}" for a in node.names}
    return names - {""}


def _resolve(name: str) -> Path | None:
    parts = name.split(".")
    for root in (_AGENT, _INGESTION, _REPO):
        base = root.joinpath(*parts)
        if base.with_suffix(".py").is_file():
            return base.with_suffix(".py")
        if (base / "__init__.py").is_file():
            return base / "__init__.py"
    return None


def _reachable(entry: Path) -> dict[Path, tuple[Path | None, set[str]]]:
    """module → (who imported it first, the names it imports)."""
    seen: dict[Path, tuple[Path | None, set[str]]] = {}
    queue: list[tuple[Path, Path | None, str]] = [(entry, None, "")]
    while queue:
        path, parent, package = queue.pop(0)
        if path in seen:
            continue
        names = _imported_names(path, package)
        seen[path] = (parent, names)
        for name in sorted(names):
            target = _resolve(name)
            if target is not None:
                pkg = name if target.name == "__init__.py" else name.rpartition(".")[0]
                queue.append((target, path, pkg))
    return seen


def test_nothing_reachable_from_the_orchestrator_imports_web():
    seen = _reachable(_AGENT / "orchestrator.py")
    # the walk really follows the pipeline, shared/ and the lazy VectorLoader import
    reached = {_rel(p) for p in seen}
    assert {"oly-agent/plan.py", "oly-agent/generate.py", "shared/llm.py",
            "oly-ingestion/loaders/vector_loader.py"} <= reached, sorted(reached)
    offenders = [f"{_rel(p)} (imported by {_rel(parent) if parent else '-'})"
                 for p, (parent, names) in seen.items()
                 if any(n == "web" or n.startswith("web.") for n in names)]
    assert not offenders, f"the pipeline must run without web/: {offenders}"


def _calls(path: Path):
    for node in ast.walk(_tree(path)):
        if isinstance(node, ast.Call):
            f = node.func
            yield node, f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""


def test_llm_clients_are_built_only_in_shared_llm():
    """create_llm_client owns the provider, base URL, routing and retries."""
    hits = [f"{_rel(p)}:{node.lineno}" for p in _sources(_AGENT, _INGESTION, _SHARED)
            if p != _SHARED / "llm.py"
            for node, name in _calls(p) if name in ("Anthropic", "AsyncAnthropic")]
    assert not hits, f"use shared.llm.create_llm_client(settings): {hits}"


def test_no_call_site_hardcodes_a_model_id():
    """Model ids come from Settings; a literal `model=` in a call skips the
    provider rewrite and the role overrides."""
    hits = [f"{_rel(p)}:{node.lineno}" for p in _sources(_AGENT, _INGESTION, _SHARED)
            for node, _ in _calls(p) for kw in node.keywords
            if kw.arg == "model" and isinstance(kw.value, ast.Constant)
            and isinstance(kw.value.value, str) and kw.value.value]
    assert not hits, f"take the model from Settings: {hits}"


# ── TEST-6: duplicates never reach a prompt ──────────────────────────────────

# Maintenance scripts that must see every row, duplicates included.
_PRINCIPLE_READ_ALLOWLIST = {"oly-ingestion/dedupe_principles.py", "oly-ingestion/processors/principle_audit.py"}


def _sql_strings(path: Path) -> list[tuple[int, str]]:
    """Whole string literals (adjacent parts already joined by the parser);
    an f-string is its constant parts."""
    out, inside = [], set()
    for node in ast.walk(_tree(path)):
        if isinstance(node, ast.JoinedStr):
            inside |= {id(v) for v in node.values}
            out.append((node.lineno, "{}".join(str(v.value) for v in node.values if isinstance(v, ast.Constant))))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in inside:
            out.append((node.lineno, node.value))
    return out


def test_every_principle_reader_skips_duplicates():
    readers, missing = set(), []
    for p in _sources(_AGENT, _INGESTION, _SHARED):
        if "migrations" in p.parts:
            continue
        for line, sql in _sql_strings(p):
            if not re.search(r"\b(FROM|JOIN)\s+programming_principles\b", sql) or "DELETE FROM" in sql:
                continue
            readers.add(_rel(p))
            if _rel(p) not in _PRINCIPLE_READ_ALLOWLIST and not re.search(r"duplicate_of\s+IS\s+NULL", sql):
                missing.append(f"{_rel(p)}:{line}")
    assert "oly-agent/plan.py" in readers, "the scan no longer sees plan._load_principles"
    assert not missing, f"add `duplicate_of IS NULL` (CLAUDE.md, duplicate principles): {missing}"
    assert _PRINCIPLE_READ_ALLOWLIST <= readers, "stale allowlist entry"


# ── TEST-32: the profile SQL carries what the prompt reads ───────────────────

_PROMPT_FED = {"lift_emphasis", "strength_limiters", "competition_experience", "olympic_lifting_experience",
               "biological_sex", "date_of_birth", "bodyweight_kg", "weight_class", "timezone"}
_PROFILE_DATA = {
    "name": "N", "level": "advanced", "username": "u",
    "lift_emphasis": "snatch_biased", "strength_limiters": ["squat_limited"],
    "competition_experience": "national", "olympic_lifting_experience": True,
    "biological_sex": "female", "date_of_birth": "1990-02-03", "bodyweight_kg": "64.5",
    "weight_class": "64", "timezone": "Europe/Paris",
}


def _stored(value):
    return {"1990-02-03": date(1990, 2, 3), "64.5": 64.5}.get(value, value) \
        if isinstance(value, str) else value


def test_profile_statements_carry_every_prompt_field():
    checked = 0
    for name in ("profile.py", "setup.py"):
        for line, sql in _sql_strings(_AGENT / "web" / "queries" / name):
            if not re.search(r"\b(FROM|UPDATE|INTO)\s+athletes\b", sql):
                continue
            words = set(re.findall(r"\w+", sql))
            assert "age" not in words, f"{name}:{line}: `age` is dead — use date_of_birth"
            if words & _PROMPT_FED:          # a profile statement, not a password / username one
                checked += 1
                assert words >= _PROMPT_FED, f"{name}:{line} misses {sorted(_PROMPT_FED - words)}"
    assert checked == 3, "expected the profile SELECT, the profile UPDATE and the setup INSERT"


def test_profile_update_binds_each_field_to_its_own_placeholder():
    from web.queries.profile import update_profile

    conn = AsyncMock()
    asyncio.run(update_profile(conn, 7, dict(_PROFILE_DATA)))
    sql, *args = conn.execute.await_args.args
    bound = {col: args[int(n) - 1] for col, n in re.findall(r"(\w+)\s*=\s*\$(\d+)", sql)}
    for field in _PROMPT_FED:
        assert bound[field] == _stored(_PROFILE_DATA[field]), field
    assert bound["id"] == 7


def test_setup_insert_binds_each_field_to_its_own_placeholder():
    from web.queries.setup import create_athlete

    conn = AsyncMock()
    asyncio.run(create_athlete(conn, dict(_PROFILE_DATA), "hash"))
    sql, *args = conn.fetchval.await_args.args
    m = re.search(r"INSERT INTO athletes\s*\((.*?)\)\s*VALUES\s*\((.*?)\)", sql, re.S)
    assert m, sql
    cols = [c.strip() for c in m.group(1).split(",")]
    nums = [int(n) for n in re.findall(r"\$(\d+)", m.group(2))]
    assert len(cols) == len(nums) == len(args)
    bound = {c: args[n - 1] for c, n in zip(cols, nums, strict=True)}
    for field in _PROMPT_FED:
        assert bound[field] == _stored(_PROFILE_DATA[field]), field


# ── TEST-16: no passlib ──────────────────────────────────────────────────────

def test_passlib_is_neither_a_dependency_nor_imported():
    for sub in (_AGENT, _INGESTION, _SHARED):
        for name in ("pyproject.toml", "uv.lock"):
            f = sub / name
            if f.is_file():
                assert not re.search(r'^\s*(name = )?"passlib\b', f.read_text(encoding="utf-8"), re.M), _rel(f)
    hits = [_rel(p) for p in _sources(_AGENT, _INGESTION, _SHARED)
            if any(n.split(".")[0] == "passlib" for n in _imported_names(p, ""))]
    assert not hits, f"passlib 1.7.4 breaks on bcrypt 5 — use web/auth.py: {hits}"
