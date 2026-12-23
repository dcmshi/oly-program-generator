# tests/test_cli_mode.py
"""
UTIL-7: every corpus maintenance script says whether it writes, and the six that
write by default accept an explicit `--apply` that changes nothing. The work
function of each script is faked, so no database or API is reached.
"""

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))


def _dry_run_of(script: str, monkeypatch, argv: list[str]) -> bool:
    """Run `script`'s main(argv) with its work function faked; the `dry_run` it was given."""
    seen: list[bool] = []
    if script == "retag_chunks":
        import retag_chunks as mod
        monkeypatch.setattr(mod, "retag", lambda source_id, dry_run: seen.append(dry_run))
    elif script == "reembed":
        import reembed as mod
        monkeypatch.setattr(mod, "reembed", lambda source_id, dry_run, **kw: seen.append(dry_run))
    elif script == "relabel_chunk_types":
        import relabel_chunk_types as mod
        monkeypatch.setattr(mod, "relabel", lambda source_id, dry_run, *a, **kw: seen.append(dry_run))
    else:
        import backfill_context as mod
        monkeypatch.setattr(mod, "run", lambda args: seen.append(args.dry_run))
    mod.main(argv)
    return seen[0]


@pytest.mark.parametrize("script", ["retag_chunks", "reembed", "relabel_chunk_types", "backfill_context"])
def test_write_by_default_scripts_keep_their_default(script, monkeypatch, capsys):
    for argv, dry_run in (([], False), (["--apply"], False), (["--dry-run"], True)):
        assert _dry_run_of(script, monkeypatch, argv) is dry_run
        assert capsys.readouterr().out.startswith("DRY RUN: " if dry_run else "WRITING: "), argv
    with pytest.raises(SystemExit):
        _dry_run_of(script, monkeypatch, ["--apply", "--dry-run"])


def _db(rows=(), one=(0,)):
    cur = MagicMock(rowcount=0)
    cur.fetchall.return_value = list(rows)
    cur.fetchone.return_value = one
    conn = MagicMock()
    conn.cursor.return_value = cur
    return conn, cur


def _updates(cur) -> list[str]:
    calls = [*cur.execute.call_args_list, *cur.executemany.call_args_list]
    return [c.args[0] for c in calls if c.args[0].lstrip().startswith("UPDATE")]


@pytest.mark.parametrize("flags, writes", [([], True), (["--apply"], True), (["--dry-run"], False)])
def test_quarantine_and_dedupe_release_follow_the_mode(flags, writes, monkeypatch, capsys):
    """`dedupe_principles --release --dry-run` used to clear every link."""
    import dedupe_principles
    import quarantine_chunks

    for mod in (dedupe_principles, quarantine_chunks):
        conn, cur = _db(rows=[(1, "text", True, 0.9)], one=(94,))
        monkeypatch.setattr(mod.psycopg2, "connect", lambda url, conn=conn: conn)
        monkeypatch.setattr(mod, "Settings", lambda: SimpleNamespace(database_url="db"))
        assert mod.main(["--release", *flags]) == 0
        assert bool(_updates(cur)) is writes and conn.commit.called is writes, mod.__name__
        assert capsys.readouterr().out.startswith("WRITING: " if writes else "DRY RUN: ")


def test_apply_scripts_are_dry_by_default_and_say_so(monkeypatch, capsys, tmp_path):
    import mine_accessories
    import normalize_rep_notation
    import principle_audit
    import tag_source_population

    applied: list[bool] = []
    monkeypatch.setattr(normalize_rep_notation, "run", applied.append)
    monkeypatch.setattr(mine_accessories, "mine", lambda **kw: applied.append(kw["apply"]))
    for mod in (normalize_rep_notation, mine_accessories):
        for argv, writes in (([], False), (["--apply"], True)):
            mod.main(argv)
            assert applied.pop() is writes
            assert capsys.readouterr().out.startswith("WRITING: " if writes else "DRY RUN: ")

    conn, cur = _db()
    monkeypatch.setattr(tag_source_population.psycopg2, "connect", lambda url: conn)
    monkeypatch.setattr(tag_source_population, "Settings", lambda: SimpleNamespace(database_url="db"))
    for argv, start in (([], "DRY RUN: "), (["--apply"], "WRITING: ")):
        tag_source_population.main(argv)
        assert capsys.readouterr().out.startswith(start)

    import config
    import web_fetch
    monkeypatch.setattr(config, "Settings", lambda: SimpleNamespace(database_url="db"))
    monkeypatch.setattr(principle_audit, "source_files", lambda: [])
    try:
        for argv, start in ((["--report"], "DRY RUN: "),
                            (["--apply", "--backup", str(tmp_path / "b.json")], "WRITING: ")):
            monkeypatch.setattr(sys, "argv", ["principle_audit.py", *argv])
            principle_audit.main()
            assert capsys.readouterr().out.startswith(start)
    finally:
        web_fetch._policy = web_fetch._WebPolicy()
    assert _updates(cur) == []
