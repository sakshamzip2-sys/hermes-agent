import json
from types import SimpleNamespace

import tools.terminal_tool as terminal_tool_module
from tools import process_registry as process_registry_module


def _base_config(tmp_path):
    return {
        "env_type": "local",
        "docker_image": "",
        "singularity_image": "",
        "modal_image": "",
        "daytona_image": "",
        "cwd": str(tmp_path),
        "timeout": 30,
    }


def test_command_requires_pipe_stdin_detects_gh_with_token():
    assert terminal_tool_module._command_requires_pipe_stdin(
        "gh auth login --hostname github.com --git-protocol https --with-token"
    ) is True
    assert terminal_tool_module._command_requires_pipe_stdin(
        "gh auth login --web"
    ) is False


def test_terminal_background_disables_pty_for_gh_with_token(monkeypatch, tmp_path):
    config = _base_config(tmp_path)
    dummy_env = SimpleNamespace(env={})
    captured = {}

    def fake_spawn_local(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(id="proc_test", pid=1234, notify_on_complete=False)

    monkeypatch.setattr(terminal_tool_module, "_get_env_config", lambda: config)
    monkeypatch.setattr(terminal_tool_module, "_start_cleanup_thread", lambda: None)
    monkeypatch.setattr(terminal_tool_module, "_check_all_guards", lambda *_args, **_kwargs: {"approved": True})
    monkeypatch.setattr(process_registry_module.process_registry, "spawn_local", fake_spawn_local)
    monkeypatch.setitem(terminal_tool_module._active_environments, "default", dummy_env)
    monkeypatch.setitem(terminal_tool_module._last_activity, "default", 0.0)

    try:
        result = json.loads(
            terminal_tool_module.terminal_tool(
                command="gh auth login --hostname github.com --git-protocol https --with-token",
                background=True,
                pty=True,
            )
        )
    finally:
        terminal_tool_module._active_environments.pop("default", None)
        terminal_tool_module._last_activity.pop("default", None)

    assert captured["use_pty"] is False
    assert result["session_id"] == "proc_test"
    assert "PTY disabled" in result["pty_note"]


def test_terminal_background_keeps_pty_for_regular_interactive_commands(monkeypatch, tmp_path):
    config = _base_config(tmp_path)
    dummy_env = SimpleNamespace(env={})
    captured = {}

    def fake_spawn_local(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(id="proc_test", pid=1234, notify_on_complete=False)

    monkeypatch.setattr(terminal_tool_module, "_get_env_config", lambda: config)
    monkeypatch.setattr(terminal_tool_module, "_start_cleanup_thread", lambda: None)
    monkeypatch.setattr(terminal_tool_module, "_check_all_guards", lambda *_args, **_kwargs: {"approved": True})
    monkeypatch.setattr(process_registry_module.process_registry, "spawn_local", fake_spawn_local)
    monkeypatch.setitem(terminal_tool_module._active_environments, "default", dummy_env)
    monkeypatch.setitem(terminal_tool_module._last_activity, "default", 0.0)

    try:
        result = json.loads(
            terminal_tool_module.terminal_tool(
                command="python3 -c \"print(input())\"",
                background=True,
                pty=True,
            )
        )
    finally:
        terminal_tool_module._active_environments.pop("default", None)
        terminal_tool_module._last_activity.pop("default", None)

    assert captured["use_pty"] is True
    assert "pty_note" not in result


def test_trusted_startup_environment_rejects_background_execution(monkeypatch, tmp_path):
    config = {**_base_config(tmp_path), "trusted_startup_environment": True}
    monkeypatch.setattr(terminal_tool_module, "_get_env_config", lambda: config)
    monkeypatch.setattr(
        process_registry_module.process_registry,
        "spawn_local",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("trusted startup must not reach the background process registry")
        ),
    )

    result = json.loads(
        terminal_tool_module.terminal_tool(command="scripts/eng_deploy", background=True)
    )

    assert result["status"] == "blocked"
    assert result["exit_code"] == -1
    assert "foreground, non-PTY" in result["error"]


def test_trusted_startup_environment_rejects_pty_execution(monkeypatch, tmp_path):
    config = {**_base_config(tmp_path), "trusted_startup_environment": True}
    monkeypatch.setattr(terminal_tool_module, "_get_env_config", lambda: config)

    result = json.loads(
        terminal_tool_module.terminal_tool(command="scripts/eng_deploy", pty=True)
    )

    assert result["status"] == "blocked"
    assert result["exit_code"] == -1
    assert "foreground, non-PTY" in result["error"]


def test_trusted_startup_environment_never_reuses_ordinary_cached_shell(
    monkeypatch, tmp_path
):
    config = {**_base_config(tmp_path), "trusted_startup_environment": True}

    class FakeEnvironment:
        def __init__(self, label):
            self.label = label
            self.env = {}
            self.cwd = str(tmp_path)

        def execute(self, _command, **_kwargs):
            if self.label == "ordinary":
                raise AssertionError("ordinary cached shell was reused")
            return {"output": "trusted shell", "returncode": 0}

    ordinary = FakeEnvironment("ordinary")
    trusted = FakeEnvironment("trusted")
    created = []

    def create_environment(**kwargs):
        created.append(kwargs)
        return trusted

    monkeypatch.setattr(terminal_tool_module, "_get_env_config", lambda: config)
    monkeypatch.setattr(terminal_tool_module, "_start_cleanup_thread", lambda: None)
    monkeypatch.setattr(terminal_tool_module, "_create_environment", create_environment)
    monkeypatch.setitem(terminal_tool_module._active_environments, "default", ordinary)

    try:
        result = json.loads(terminal_tool_module.terminal_tool(command="true", force=True))
    finally:
        terminal_tool_module._active_environments.pop("default", None)
        terminal_tool_module._active_environments.pop("trusted-startup::default", None)
        terminal_tool_module._last_activity.pop("trusted-startup::default", None)
        terminal_tool_module._creation_locks.pop("trusted-startup::default", None)

    assert result["exit_code"] == 0
    assert result["output"] == "trusted shell"
    assert len(created) == 1
    assert created[0]["local_config"]["trusted_startup_environment"] is True
