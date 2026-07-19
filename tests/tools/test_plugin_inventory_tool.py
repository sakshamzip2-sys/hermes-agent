"""Behavior tests for the model-facing plugin inventory tool."""

import json

from tools.plugin_inventory_tool import plugins_list


class FakePluginManager:
    def list_plugins(self):
        return [
            {
                "name": "alpha",
                "version": "1.2.3",
                "description": "Alpha integration.",
                "source": "user",
                "enabled": True,
                "tools": 2,
                "hooks": 1,
                "middleware": 0,
                "commands": 3,
                "skills": 1,
                "path": "/secret/plugin/path",
                "config": {"TOKEN": "secret"},
                "error": "/secret/plugin/path failed",
            },
            {
                "name": "beta",
                "version": "2.0.0",
                "description": "Beta integration.",
                "source": "bundled",
                "enabled": False,
                "tools": 0,
                "hooks": 0,
                "middleware": 0,
                "commands": 0,
                "skills": 0,
            },
        ]


def test_plugins_list_sanitizes_and_counts_capabilities(monkeypatch):
    monkeypatch.setattr("hermes_cli.plugins.discover_plugins", lambda: None)
    monkeypatch.setattr(
        "hermes_cli.plugins.get_plugin_manager", lambda: FakePluginManager()
    )

    result = json.loads(plugins_list())

    assert result["success"] is True
    assert result["count"] == 2
    alpha = result["plugins"][0]
    assert alpha == {
        "name": "alpha",
        "version": "1.2.3",
        "description": "Alpha integration.",
        "enabled": True,
        "source": "user",
        "capabilities": {
            "tools": 2,
            "hooks": 1,
            "middleware": 0,
            "commands": 3,
            "skills": 1,
        },
    }
    serialized = json.dumps(result)
    assert "/secret/plugin/path" not in serialized
    assert "TOKEN" not in serialized


def test_plugins_list_filters_status_and_source(monkeypatch):
    monkeypatch.setattr("hermes_cli.plugins.discover_plugins", lambda: None)
    monkeypatch.setattr(
        "hermes_cli.plugins.get_plugin_manager", lambda: FakePluginManager()
    )

    result = json.loads(plugins_list(status="disabled", source="bundled"))

    assert [plugin["name"] for plugin in result["plugins"]] == ["beta"]


def test_plugins_list_rejects_unknown_status(monkeypatch):
    monkeypatch.setattr("hermes_cli.plugins.discover_plugins", lambda: None)
    monkeypatch.setattr(
        "hermes_cli.plugins.get_plugin_manager", lambda: FakePluginManager()
    )

    result = json.loads(plugins_list(status="broken"))

    assert result["success"] is False
    assert "status" in result["error"].lower()
