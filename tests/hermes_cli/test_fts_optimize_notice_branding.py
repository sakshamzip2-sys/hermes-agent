"""Regression coverage for OpenComputer-branded storage maintenance copy."""

from types import SimpleNamespace

import hermes_cli.main as main


class _LegacyConnection:
    def execute(self, query):
        if "name = 'messages_fts'" in query:
            return SimpleNamespace(fetchone=lambda: ("CREATE VIRTUAL TABLE messages_fts",))
        return SimpleNamespace(fetchone=lambda: None)


class _LegacySessionDB:
    def __init__(self, *, db_path, read_only):
        assert db_path.name == "state.db"
        assert read_only is True
        self._conn = _LegacyConnection()

    def close(self):
        pass


def test_fts_optimization_notice_uses_opencomputer_command(monkeypatch, tmp_path, capsys):
    state_db = tmp_path / "state.db"
    with state_db.open("wb") as handle:
        handle.truncate(1024**3)

    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr("hermes_state.SessionDB", _LegacySessionDB)
    monkeypatch.setattr(
        "hermes_cli.config.load_config",
        lambda: {"sessions": {"fts_optimize_notice": "advise"}},
    )

    main._print_fts_optimize_available_notice()

    output = capsys.readouterr().out
    assert "opencomputer sessions optimize-storage" in output
    assert "hermes sessions optimize-storage" not in output
