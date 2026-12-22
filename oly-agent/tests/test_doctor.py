"""shared/doctor.py — the environment preflight (UTIL-8). No DB, Redis or network."""
import io
import socket
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from shared import doctor
from shared.doctor import FAIL, OK, WARN, Check

SECRET = "sk-or-v1-abcdef123456"


def _settings(**over):
    return SimpleNamespace(**{
        "llm_provider": "openrouter", "openrouter_api_key": SECRET, "anthropic_api_key": "",
        "embedding_provider": "openai", "openai_api_key": SECRET, "embedding_api_key": "",
        "secret_key": SECRET, "database_url": "postgresql://u:hunter2@localhost:5432/d", "redis_url": "", **over})


def _by_name(checks):
    return {c.name: c.status for c in checks}


# ── keys ─────────────────────────────────────────────────────────

def test_keys_follow_the_provider_and_are_never_printed(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", SECRET)
    monkeypatch.setenv("SECRET_KEY", SECRET)
    checks = doctor.check_keys(_settings())
    assert _by_name(checks) == {"OPENROUTER_API_KEY": OK, "OPENAI_API_KEY": OK, "TYPESAFE_API_KEY": OK, "SECRET_KEY": OK}
    assert SECRET not in doctor.render(checks)
    assert _by_name(doctor.check_keys(_settings(llm_provider="anthropic")))["ANTHROPIC_API_KEY"] == FAIL
    assert "OPENAI_API_KEY" not in _by_name(doctor.check_keys(_settings(embedding_provider="local")))


def test_missing_and_placeholder_keys(monkeypatch):
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.setenv("SECRET_KEY", "change_me_to_a_random_64_char_hex_string")
    got = _by_name(doctor.check_keys(_settings(openrouter_api_key="sk-or-v1-...", openai_api_key="", secret_key="")))
    assert got == {"OPENROUTER_API_KEY": FAIL, "OPENAI_API_KEY": FAIL, "TYPESAFE_API_KEY": WARN, "SECRET_KEY": FAIL}
    monkeypatch.delenv("SECRET_KEY")
    assert _by_name(doctor.check_keys(_settings(secret_key="")))["SECRET_KEY"] == WARN


# ── imports ──────────────────────────────────────────────────────

def test_missing_packages_are_named_per_venv(monkeypatch):
    monkeypatch.setattr(doctor, "_installed", lambda m: m not in ("tiktoken", "arq", "typesafe_sdk"))
    assert _by_name(doctor.check_imports(venv="oly-agent")) == {"import tiktoken": FAIL, "import arq": WARN}
    assert _by_name(doctor.check_imports(venv="oly-ingestion")) == {"import tiktoken": FAIL, "import typesafe_sdk": WARN}
    monkeypatch.setattr(doctor, "_installed", lambda m: True)
    assert _by_name(doctor.check_imports(venv="oly-agent")) == {"imports": OK}


# ── Postgres ─────────────────────────────────────────────────────

def _versions(tmp_path):
    (tmp_path / "1.py").write_text('revision = "0001_a"\ndown_revision = None\n', encoding="utf-8")
    (tmp_path / "2.py").write_text('revision: str = "0002_b"\ndown_revision: str = "0001_a"\n', encoding="utf-8")
    return tmp_path


def test_migration_heads(tmp_path):
    assert doctor.migration_heads(_versions(tmp_path)) == ["0002_b"]
    assert len(doctor.migration_heads()) == 1                # the real history has one head


@pytest.mark.parametrize("version, vector, expected", [
    ("0002_b", "0.8.2", (OK, OK)), ("0001_a", "0.7.4", (FAIL, WARN)), (None, None, (FAIL, FAIL)),
])
def test_schema_check(tmp_path, monkeypatch, version, vector, expected):
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchone.side_effect = [(version is not None,), (vector,) if vector else None]
    cur.fetchall.return_value = [(version,)]
    monkeypatch.setattr(doctor, "_connect", lambda url: conn)
    got = _by_name(doctor.check_schema("postgresql://u:hunter2@h:5433/d", _versions(tmp_path)))
    assert (got["migrations"], got["pgvector"]) == expected and got["database (direct)"] == OK
    conn.set_session.assert_called_once_with(readonly=True)
    conn.close.assert_called_once()


# ── Redis ────────────────────────────────────────────────────────

class _Stream(io.BytesIO):
    def __init__(self, replies):
        super().__init__(replies)
        self.sent = b""

    def write(self, data):
        self.sent += data
        return len(data)


def _redis(monkeypatch, replies):
    stream, sock = _Stream(replies), MagicMock()
    sock.__enter__.return_value = sock
    sock.makefile.return_value = stream
    addresses = []
    monkeypatch.setattr(socket, "create_connection", lambda addr, timeout: addresses.append(addr) or sock)
    return stream, addresses


def test_redis_and_worker(monkeypatch):
    _stream, addresses = _redis(monkeypatch, b"+PONG\r\n:1\r\n")
    assert _by_name(doctor.check_redis("redis://localhost:6380")) == {"redis": OK, "worker": OK}
    assert addresses == [("127.0.0.1", 6380)]
    _redis(monkeypatch, b"+PONG\r\n:0\r\n")
    assert _by_name(doctor.check_redis("")) == {"redis": OK, "worker": WARN}


def test_redis_password(monkeypatch):
    stream, _ = _redis(monkeypatch, b"-WRONGPASS\r\n")
    checks = doctor.check_redis("redis://:p%40ss@h:6379/0")
    assert _by_name(checks) == {"redis": FAIL} and "p@ss" not in checks[0].detail
    assert stream.closed or b"p@ss" in stream.sent           # sent decoded
    _redis(monkeypatch, b"-NOAUTH Authentication required.\r\n")
    assert _by_name(doctor.check_redis("redis://h")) == {"redis": FAIL}


# ── the whole run ────────────────────────────────────────────────

def test_services_down_are_fail_lines_without_passwords(monkeypatch, capsys):
    def down(*_a, **_k):
        raise OSError("connection to postgresql://u:hunter2@localhost:5432/d password=hunter2 refused\nIs it running?")
    monkeypatch.setattr(doctor, "load_settings", lambda: (_settings(), Check(OK, "settings")))
    monkeypatch.setattr(doctor, "direct_database_url", lambda: "postgresql://u:hunter2@localhost:5433/d")
    monkeypatch.setattr(doctor, "_connect", down)
    monkeypatch.setattr(socket, "create_connection", down)
    assert doctor.main() == 1
    out = capsys.readouterr().out
    for name in ("database (app)", "database (direct)", "redis"):
        assert any(line.startswith("FAIL") and name in line and "tasks.py up" in line for line in out.splitlines()), name
    assert "hunter2" not in out and "Traceback" not in out


def test_warnings_alone_exit_zero(monkeypatch, capsys):
    monkeypatch.setattr(doctor, "run_checks", lambda: [Check(OK, "a"), Check(WARN, "b", "x")])
    assert doctor.main() == 0
    assert "0 failed, 1 warning(s)" in capsys.readouterr().out


def test_bad_settings_are_reported(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "nonsense")
    settings, check = doctor.load_settings()
    assert settings is None and check.status == FAIL and "LLM_PROVIDER" in check.detail
