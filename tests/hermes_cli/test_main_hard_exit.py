from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import hermes_cli.main as cli_main


class ExitCalled(Exception):
    def __init__(self, code: int):
        super().__init__(code)
        self.code = code


def raise_exit(code: int) -> None:
    raise ExitCalled(code)


def test_non_gateway_cli_uses_hard_exit(monkeypatch):
    stdout = SimpleNamespace(flush=Mock())
    stderr = SimpleNamespace(flush=Mock(), write=Mock())

    monkeypatch.setattr(cli_main, "_main_impl", lambda: 17)
    monkeypatch.setattr(cli_main.os, "_exit", raise_exit)
    monkeypatch.setattr(cli_main.sys, "argv", ["oc", "model", "list"])
    monkeypatch.setattr(cli_main.sys, "stdout", stdout)
    monkeypatch.setattr(cli_main.sys, "stderr", stderr)

    with pytest.raises(ExitCalled) as exc_info:
        cli_main.main()

    assert exc_info.value.code == 17
    stdout.flush.assert_called_once_with()
    stderr.flush.assert_called_once_with()
    stderr.write.assert_not_called()


def test_non_gateway_systemexit_string_maps_to_exit_one(monkeypatch):
    stderr = SimpleNamespace(flush=Mock(), write=Mock())

    def boom():
        raise SystemExit("fatal")

    monkeypatch.setattr(cli_main, "_main_impl", boom)
    monkeypatch.setattr(cli_main.os, "_exit", raise_exit)
    monkeypatch.setattr(cli_main.sys, "argv", ["oc", "tools"])
    monkeypatch.setattr(cli_main.sys, "stdout", SimpleNamespace(flush=Mock()))
    monkeypatch.setattr(cli_main.sys, "stderr", stderr)

    with pytest.raises(ExitCalled) as exc_info:
        cli_main.main()

    assert exc_info.value.code == 1
    stderr.write.assert_called_once_with("fatal\n")


def test_gateway_command_preserves_clean_shutdown_path(monkeypatch):
    exit_mock = Mock()
    monkeypatch.setattr(cli_main, "_main_impl", lambda: 75)
    monkeypatch.setattr(cli_main.os, "_exit", exit_mock)
    monkeypatch.setattr(cli_main.sys, "argv", ["oc", "gateway", "run"])

    assert cli_main.main() == 75
    exit_mock.assert_not_called()
