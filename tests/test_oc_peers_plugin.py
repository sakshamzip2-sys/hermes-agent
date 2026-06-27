"""Tests for the oc_peers plugin (minimal, opt-in remote peer delegation).

Stdlib + pytest only, no network. Each test runs against an isolated
``HERMES_HOME`` (a tmp dir) so the real ``config.yaml`` read/write pipeline is
exercised end-to-end without touching the user's home.

Covers:
  * ``peers add`` -> ``peers list`` round-trips through config.yaml.
  * config stores ``token_env`` (the env var NAME), never the token value.
  * ``delegate_remote`` POSTs to the peer's ``/v1/chat/completions`` endpoint
    with a ``Bearer`` header from the named env var, and returns the result.
  * the ``delegate_remote`` tool is ABSENT (filtered by check_fn) when no peers
    are configured, and PRESENT once a peer is added.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_home(tmp_path, monkeypatch):
    """Point HERMES_HOME at a fresh tmp dir and drop config caches."""
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.delenv("HERMES_MANAGED", raising=False)

    # Clear the module-level raw-config cache so prior tests/state can't leak in.
    from hermes_cli import config as cfg
    cfg._RAW_CONFIG_CACHE.clear()
    yield hermes_home
    cfg._RAW_CONFIG_CACHE.clear()


def _parse(argv):
    """Build the real ``oc peers ...`` argparse surface and parse *argv*."""
    from plugins.oc_peers import cli

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    peers_parser = sub.add_parser("peers")
    cli.setup(peers_parser)
    return parser.parse_args(argv)


# ---------------------------------------------------------------------------
# CLI <-> config.yaml round-trip
# ---------------------------------------------------------------------------

def test_add_then_list_roundtrips_through_config(_isolate_home, capsys):
    from plugins.oc_peers import cli, store

    rc = cli.handle(_parse([
        "peers", "add", "worker-a",
        "--base-url", "http://10.0.0.5:8642",
        "--token-env", "WORKER_A_TOKEN",
        "--capabilities", "coding, research",
    ]))
    assert rc == 0

    # Persisted to config.yaml under federation.peers.
    config_path = _isolate_home / "config.yaml"
    assert config_path.exists(), "config.yaml should be written"
    import yaml
    raw = yaml.safe_load(config_path.read_text())
    peers_on_disk = raw["federation"]["peers"]
    assert peers_on_disk == [{
        "name": "worker-a",
        "base_url": "http://10.0.0.5:8642",
        "token_env": "WORKER_A_TOKEN",
        "capabilities": ["coding", "research"],
    }]

    # Visible through the store and the list command.
    peers = store.list_peers()
    assert len(peers) == 1
    assert store.get_peer("worker-a")["base_url"] == "http://10.0.0.5:8642"

    capsys.readouterr()  # drain
    assert cli.handle(_parse(["peers", "list"])) == 0
    out = capsys.readouterr().out
    assert "worker-a" in out
    assert "http://10.0.0.5:8642" in out
    assert "WORKER_A_TOKEN" in out


def test_config_stores_token_env_not_the_token(_isolate_home, monkeypatch):
    from plugins.oc_peers import cli

    # Even if the real token is present in the environment, only its NAME is stored.
    monkeypatch.setenv("WORKER_A_TOKEN", "super-secret-bearer-value")
    cli.handle(_parse([
        "peers", "add", "worker-a",
        "--base-url", "http://10.0.0.5:8642",
        "--token-env", "WORKER_A_TOKEN",
    ]))
    text = (_isolate_home / "config.yaml").read_text()
    assert "WORKER_A_TOKEN" in text
    assert "super-secret-bearer-value" not in text


def test_add_replaces_same_name_and_remove(_isolate_home):
    from plugins.oc_peers import cli, store

    cli.handle(_parse(["peers", "add", "w", "--base-url", "http://a:8642",
                       "--token-env", "W_TOKEN"]))
    cli.handle(_parse(["peers", "add", "w", "--base-url", "http://b:8642",
                       "--token-env", "W_TOKEN"]))
    peers = store.list_peers()
    assert len(peers) == 1, "same-name add should replace, not duplicate"
    assert peers[0]["base_url"] == "http://b:8642"

    assert cli.handle(_parse(["peers", "remove", "w"])) == 0
    assert store.list_peers() == []
    # removing a missing peer is a non-zero, non-crashing error
    assert cli.handle(_parse(["peers", "remove", "nope"])) == 2


def test_add_rejects_missing_fields(_isolate_home):
    from plugins.oc_peers import store

    with pytest.raises(ValueError):
        store.add_peer(name="", base_url="http://x", token_env="X")
    with pytest.raises(ValueError):
        store.add_peer(name="x", base_url="", token_env="X")
    with pytest.raises(ValueError):
        store.add_peer(name="x", base_url="http://x", token_env="")


# ---------------------------------------------------------------------------
# Service gate: peers_configured()
# ---------------------------------------------------------------------------

def test_peers_configured_gate(_isolate_home):
    from plugins.oc_peers import store
    import plugins.oc_peers as plugin

    assert store.peers_configured() is False
    assert plugin._peers_configured() is False

    store.add_peer("w", "http://a:8642", "W_TOKEN")
    assert store.peers_configured() is True
    assert plugin._peers_configured() is True


# ---------------------------------------------------------------------------
# delegate_remote — endpoint, bearer header, result extraction
# ---------------------------------------------------------------------------

def test_resolve_endpoint_variants():
    from plugins.oc_peers.delegate import _resolve_endpoint

    assert _resolve_endpoint("http://h:8642") == "http://h:8642/v1/chat/completions"
    assert _resolve_endpoint("http://h:8642/") == "http://h:8642/v1/chat/completions"
    assert _resolve_endpoint("http://h:8642/v1") == "http://h:8642/v1/chat/completions"
    assert (_resolve_endpoint("http://h:8642/v1/chat/completions")
            == "http://h:8642/v1/chat/completions")


def test_delegate_remote_posts_with_bearer_and_returns_result(_isolate_home, monkeypatch):
    from plugins.oc_peers import store, delegate

    store.add_peer("worker-a", "http://10.0.0.5:8642", "WORKER_A_TOKEN",
                   capabilities=["research"])
    monkeypatch.setenv("WORKER_A_TOKEN", "tok-abc-123")

    captured = {}

    class _FakeResp:
        def __init__(self, payload):
            self._data = json.dumps(payload).encode("utf-8")

        def read(self):
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["auth"] = req.get_header("Authorization")
        captured["method"] = req.get_method()
        captured["body"] = json.loads(req.data.decode("utf-8"))
        captured["timeout"] = timeout
        return _FakeResp({
            "choices": [{"message": {"role": "assistant", "content": "remote answer"}}]
        })

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    result = delegate.delegate_remote("worker-a", "summarize the report")

    # Right URL, right bearer header sourced from the NAMED env var, real POST.
    assert captured["url"] == "http://10.0.0.5:8642/v1/chat/completions"
    assert captured["auth"] == "Bearer tok-abc-123"
    assert captured["method"] == "POST"
    assert captured["body"]["messages"] == [
        {"role": "user", "content": "summarize the report"}
    ]
    assert captured["body"]["stream"] is False

    # The remote result is returned to the caller.
    assert result == {"peer": "worker-a", "ok": True, "result": "remote answer"}


def test_delegate_remote_accepts_peer_dict(monkeypatch):
    from plugins.oc_peers import delegate

    monkeypatch.setenv("P_TOKEN", "tok-zzz")
    monkeypatch.setattr(
        delegate, "_post_json",
        lambda url, payload, token, timeout: {
            "url": url, "token": token,
            "choices": [{"message": {"content": "ok-from-dict"}}],
        },
    )
    peer = {"name": "p", "base_url": "http://h:9000/v1", "token_env": "P_TOKEN"}
    result = delegate.delegate_remote(peer, "do x")
    assert result["ok"] is True
    assert result["result"] == "ok-from-dict"


def test_delegate_remote_unknown_peer(_isolate_home):
    from plugins.oc_peers import delegate

    result = delegate.delegate_remote("ghost", "do x")
    assert result["ok"] is False
    assert "unknown peer" in result["error"]


def test_delegate_remote_unset_token_env(_isolate_home, monkeypatch):
    from plugins.oc_peers import store, delegate

    store.add_peer("w", "http://a:8642", "MISSING_TOKEN_ENV")
    monkeypatch.delenv("MISSING_TOKEN_ENV", raising=False)
    result = delegate.delegate_remote("w", "do x")
    assert result["ok"] is False
    assert "MISSING_TOKEN_ENV" in result["error"]


def test_delegate_remote_empty_task(monkeypatch):
    from plugins.oc_peers import delegate

    monkeypatch.setenv("T", "x")
    peer = {"name": "p", "base_url": "http://h", "token_env": "T"}
    result = delegate.delegate_remote(peer, "   ")
    assert result["ok"] is False
    assert "task is required" in result["error"]


# ---------------------------------------------------------------------------
# Narrow-waist gating: the tool is ABSENT until a peer exists
# ---------------------------------------------------------------------------

def test_tool_absent_until_a_peer_is_configured(_isolate_home):
    from tools.registry import ToolRegistry, invalidate_check_fn_cache
    from plugins.oc_peers import store
    import plugins.oc_peers as plugin

    reg = ToolRegistry()
    reg.register(
        name="delegate_remote",
        toolset="remote_delegation",
        schema=plugin.DELEGATE_REMOTE_SCHEMA,
        handler=plugin._delegate_remote_handler,
        check_fn=plugin._peers_configured,
    )

    # No peers -> tool filtered out of the model's definitions (ABSENT).
    invalidate_check_fn_cache()
    assert reg.get_definitions({"delegate_remote"}) == []

    # Add a peer -> tool now present.
    store.add_peer("w", "http://a:8642", "W_TOKEN")
    invalidate_check_fn_cache()
    defs = reg.get_definitions({"delegate_remote"})
    assert len(defs) == 1
    assert defs[0]["function"]["name"] == "delegate_remote"


def test_register_wires_cli_and_gated_tool(_isolate_home):
    """register(ctx) registers the peers CLI and the gated delegate_remote tool."""
    import plugins.oc_peers as plugin

    cli_cmds = {}
    tools = {}

    class _FakeCtx:
        def register_cli_command(self, name, help, setup_fn, handler_fn=None,
                                 description=""):
            cli_cmds[name] = {"setup_fn": setup_fn, "handler_fn": handler_fn}

        def register_tool(self, name, toolset, schema, handler, check_fn=None,
                          description="", emoji="", **kw):
            tools[name] = {"toolset": toolset, "check_fn": check_fn,
                           "schema": schema}

    plugin.register(_FakeCtx())

    assert "peers" in cli_cmds
    assert "delegate_remote" in tools
    # The tool is registered WITH the service gate, and that gate is OFF by default.
    assert tools["delegate_remote"]["check_fn"] is plugin._peers_configured
    assert tools["delegate_remote"]["check_fn"]() is False


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
