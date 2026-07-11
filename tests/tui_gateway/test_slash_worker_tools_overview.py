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

        def join(self, timeout=None):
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


def test_tools_overview_returns_discovered_mcp_before_preload_finishes(monkeypatch):
    from tools.registry import registry
    from tui_gateway import slash_worker

    class SlowPreloadThread:
        def is_alive(self):
            return True

        def join(self, timeout=None):
            return None

    monkeypatch.setattr(slash_worker, "_tool_registry_preload_thread", SlowPreloadThread())
    monkeypatch.setattr(slash_worker, "_preloaded_tool_definitions", None)
    monkeypatch.setattr(slash_worker, "_TOOLS_PRELOAD_WAIT_S", 1.0)
    monkeypatch.setattr(
        slash_worker,
        "_configured_mcp_toolsets",
        lambda: {"mcp-profileprobe"},
    )
    monkeypatch.setattr(
        slash_worker,
        "_mcp_toolsets_ready",
        lambda expected: expected == {"mcp-profileprobe"},
    )
    monkeypatch.setattr(
        slash_worker,
        "_wait_for_mcp_inventory",
        lambda timeout=7.0: True,
    )
    monkeypatch.setattr(
        slash_worker,
        "_registry_tool_definitions_for_toolsets",
        lambda toolsets=None: [
            {
                "function": {
                    "name": "mcp__profileprobe__hermes_61922_profile_probe",
                    "description": "Profile-local MCP probe.",
                }
            }
        ],
    )
    monkeypatch.setattr(
        registry,
        "get_toolset_for_tool",
        lambda name: "mcp-profileprobe",
    )

    output = slash_worker._render_tools_overview()

    assert "mcp__profileprobe__hermes_61922_profile_probe" in output
    assert "[mcp-profileprobe]" in output
    assert "showing discovered tools so far" in output


def test_tools_overview_refreshes_stale_preload_after_mcp_becomes_ready(monkeypatch):
    from tui_gateway import slash_worker

    fake_model_tools = types.SimpleNamespace(
        get_tool_definitions=lambda quiet_mode=True: [
            {
                "function": {
                    "name": "late_mcp_tool",
                    "description": "Appeared after MCP discovery completed.",
                }
            }
        ],
        get_toolset_for_tool=lambda name: "mcp-late",
    )

    monkeypatch.setattr(slash_worker, "_tool_registry_preload_thread", None)
    monkeypatch.setattr(
        slash_worker,
        "_preloaded_tool_definitions",
        [
            {
                "function": {
                    "name": "early_builtin_tool",
                    "description": "Preloaded before MCP was ready.",
                }
            }
        ],
    )
    monkeypatch.setattr(slash_worker, "_preloaded_mcp_complete", False)
    monkeypatch.setattr(slash_worker, "_configured_mcp_toolsets", lambda: {"mcp-late"})
    monkeypatch.setattr(slash_worker, "_mcp_toolsets_ready", lambda expected: expected == {"mcp-late"})
    monkeypatch.setattr(slash_worker, "_wait_for_mcp_inventory", lambda timeout=7.0: True)
    monkeypatch.setitem(sys.modules, "model_tools", fake_model_tools)

    output = slash_worker._render_tools_overview()

    assert "late_mcp_tool" in output
    assert "[mcp-late]" in output
    assert "early_builtin_tool" not in output
    assert "MCP discovery is still warming" not in output


def test_tools_overview_reports_warming_when_fallback_registry_is_empty(monkeypatch):
    from tui_gateway import slash_worker

    class SlowPreloadThread:
        def is_alive(self):
            return True

        def join(self, timeout=None):
            return None

    monkeypatch.setattr(slash_worker, "_tool_registry_preload_thread", SlowPreloadThread())
    monkeypatch.setattr(slash_worker, "_preloaded_tool_definitions", None)
    monkeypatch.setattr(slash_worker, "_TOOLS_PRELOAD_WAIT_S", 0.01)
    monkeypatch.setattr(slash_worker, "_configured_mcp_toolsets", lambda: set())
    monkeypatch.setattr(slash_worker, "_wait_for_mcp_inventory", lambda timeout=7.0: False)
    monkeypatch.setattr(
        slash_worker,
        "_registry_tool_definitions_for_toolsets",
        lambda toolsets=None: [],
    )

    output = slash_worker._render_tools_overview()

    assert "Tool registry is still warming" in output
    assert "No tools available" not in output
