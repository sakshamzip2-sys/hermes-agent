"""Integration coverage for profile-local MCP discovery in slash workers."""

from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import textwrap
import threading
import types

import pytest
import yaml

pytest.importorskip("mcp.server.fastmcp")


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
    monkeypatch.setitem(sys.modules, "model_tools", fake_model_tools)

    output = slash_worker._render_tools_overview()

    assert preload.joined is True
    assert "assembled_visible_tool" in output
    assert "[assembled]" in output
    assert "showing discovered tools so far" not in output


def test_profile_local_mcp_tool_is_visible_in_slash_worker(tmp_path):
    profile_home = tmp_path / "profile-home"
    profile_home.mkdir()
    marker = "profile-local-61922"
    server = tmp_path / "fastmcp_probe.py"
    server.write_text(
        textwrap.dedent(
            f"""
            from mcp.server.fastmcp import FastMCP

            mcp = FastMCP("profileprobe")

            @mcp.tool()
            def hermes_61922_profile_probe() -> str:
                return {marker!r}

            if __name__ == "__main__":
                mcp.run(transport="stdio")
            """
        ),
        encoding="utf-8",
    )
    (profile_home / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "mcp_servers": {
                    "profileprobe": {
                        "enabled": True,
                        "command": sys.executable,
                        "args": [str(server)],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    env = os.environ.copy()
    for key in list(env):
        if key.endswith("_API_KEY") or key.endswith("_TOKEN"):
            env.pop(key)
    env["HERMES_HOME"] = str(profile_home)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2])
    env["HERMES_SLASH_WATCHDOG_GRACE_S"] = "0"
    env["HERMES_SLASH_WATCHDOG_POLL_S"] = "0.05"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-u",
            "-m",
            "tui_gateway.slash_worker",
            "--session-key",
            "agent:main:tui:dm:mcp-profile-test",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        cwd=tmp_path,
    )
    output: queue.Queue[str] = queue.Queue()
    try:
        assert proc.stdin is not None
        assert proc.stdout is not None
        stdout = proc.stdout
        threading.Thread(
            target=lambda: output.put(stdout.readline()),
            daemon=True,
        ).start()
        proc.stdin.write(json.dumps({"id": 1, "command": "/tools"}) + "\n")
        proc.stdin.flush()
        try:
            line = output.get(timeout=10)
        except queue.Empty:
            pytest.fail("slash worker produced no /tools response within 10 seconds")
        response = json.loads(line)
        assert response["ok"] is True
        assert "mcp__profileprobe__hermes_61922_profile_probe" in response["output"]
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
