"""Unit coverage for slash worker /tools rendering semantics."""

from __future__ import annotations

import sys
import types


def test_tools_overview_waits_for_preload_and_uses_model_tool_defs(monkeypatch):
    from hermes_cli import mcp_startup
    from tui_gateway import slash_worker

    class FakePreloadThread:
        def __init__(self):
            self.joined = False
            self._alive = True

        def is_alive(self):
            return self._alive

        def join(self):
            self.joined = True
            self._alive = False

    preload = FakePreloadThread()
    fake_model_tools = types.SimpleNamespace(
        get_tool_definitions=lambda quiet_mode=True: [
            {
                "function": {
                    "name": "assembled_visible_tool",
                    "description": "Visible through model_tools.",
                }
            }
        ],
        get_toolset_for_tool=lambda name: "assembled",
    )

    monkeypatch.setattr(mcp_startup, "join_mcp_discovery", lambda timeout: True)
    monkeypatch.setattr(slash_worker, "_tool_registry_preload_thread", preload)
    monkeypatch.setattr(slash_worker, "_preloaded_tool_definitions", None)
    monkeypatch.setitem(sys.modules, "model_tools", fake_model_tools)

    output = slash_worker._render_tools_overview()

    assert preload.joined is True
    assert "assembled_visible_tool" in output
    assert "[assembled]" in output
    assert "showing discovered tools so far" not in output
