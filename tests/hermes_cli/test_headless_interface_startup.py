"""Regression coverage for interface-aware MCP startup discovery."""

from __future__ import annotations

from argparse import Namespace
import sys
import types

import pytest

from hermes_cli import main as main_mod
from hermes_cli import mcp_startup


def _agent_args(**overrides) -> Namespace:
    values = {
        "accept_hooks": False,
        "cli": False,
        "command": "chat",
        "cron_command": None,
        "gateway_command": None,
        "mcp_action": None,
        "safe_mode": False,
        "tui": False,
        "yolo": False,
    }
    values.update(overrides)
    return Namespace(**values)


def _set_tty(monkeypatch, interactive: bool) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: interactive, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: interactive, raising=False)


@pytest.fixture
def startup_calls(monkeypatch):
    calls = {"background": 0, "inline": 0}

    monkeypatch.setitem(
        sys.modules,
        "hermes_cli.plugins",
        types.SimpleNamespace(discover_plugins=lambda: None),
    )
    monkeypatch.setitem(
        sys.modules,
        "hermes_cli.config",
        types.SimpleNamespace(load_config=lambda: {"display": {"interface": "cli"}}),
    )
    monkeypatch.setitem(
        sys.modules,
        "agent.shell_hooks",
        types.SimpleNamespace(register_from_config=lambda *_args, **_kwargs: None),
    )
    monkeypatch.setitem(
        sys.modules,
        "tools.mcp_tool",
        types.SimpleNamespace(
            discover_mcp_tools=lambda: calls.__setitem__("inline", calls["inline"] + 1)
        ),
    )
    monkeypatch.setattr(
        mcp_startup,
        "start_background_mcp_discovery",
        lambda **_kwargs: calls.__setitem__("background", calls["background"] + 1),
    )
    return calls


def test_headless_env_tui_preference_uses_cli_mcp_startup(monkeypatch, startup_calls):
    monkeypatch.setenv("HERMES_TUI", "1")
    _set_tty(monkeypatch, False)

    main_mod._prepare_agent_startup(_agent_args())

    assert startup_calls == {"background": 1, "inline": 0}


def test_tty_env_tui_preference_keeps_tui_mcp_startup(monkeypatch, startup_calls):
    monkeypatch.setenv("HERMES_TUI", "1")
    _set_tty(monkeypatch, True)

    main_mod._prepare_agent_startup(_agent_args())

    assert startup_calls == {"background": 0, "inline": 0}


def test_explicit_tui_keeps_tui_mcp_startup_without_a_tty(monkeypatch, startup_calls):
    monkeypatch.delenv("HERMES_TUI", raising=False)
    _set_tty(monkeypatch, False)

    main_mod._prepare_agent_startup(_agent_args(tui=True))

    assert startup_calls == {"background": 0, "inline": 0}
