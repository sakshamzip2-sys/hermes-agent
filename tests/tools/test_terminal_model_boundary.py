from __future__ import annotations

import importlib


def test_model_facing_terminal_cannot_set_internal_force(monkeypatch):
    terminal = importlib.import_module("tools.terminal_tool")
    properties = terminal.TERMINAL_SCHEMA["parameters"]["properties"]
    assert "force" not in properties

    captured: dict[str, object] = {}

    def fake_terminal_tool(command, **kwargs):
        captured["command"] = command
        captured.update(kwargs)
        return "ok"

    monkeypatch.setattr(terminal, "terminal_tool", fake_terminal_tool)
    result = terminal._handle_terminal(
        {"command": "dangerous-command", "force": True},
        task_id="task-1",
        session_id="session-1",
    )

    assert result == "ok"
    assert captured["command"] == "dangerous-command"
    assert "force" not in captured
