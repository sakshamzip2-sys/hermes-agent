"""Tests for two Slack config-bridge gaps closed to match slack.md:
- ``slack.home_channel`` in config.yaml -> SLACK_HOME_CHANNEL env (cron delivery).
- ``platforms.slack.reply_to_mode: "off"`` actually disables threading.
"""
import os

import pytest
import yaml

from gateway.config import Platform, load_gateway_config


@pytest.fixture(autouse=True)
def _restore_environ():
    saved = dict(os.environ)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


def _write_cfg(tmp_path, monkeypatch, cfg: dict):
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    (hermes_home / "config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))


def test_home_channel_string_bridges_to_env(tmp_path, monkeypatch):
    monkeypatch.delenv("SLACK_HOME_CHANNEL", raising=False)
    _write_cfg(tmp_path, monkeypatch, {"slack": {"home_channel": "C0HOME123"}})
    load_gateway_config()
    assert os.environ["SLACK_HOME_CHANNEL"] == "C0HOME123"


def test_home_channel_dict_bridges_id_and_name(tmp_path, monkeypatch):
    monkeypatch.delenv("SLACK_HOME_CHANNEL", raising=False)
    monkeypatch.delenv("SLACK_HOME_CHANNEL_NAME", raising=False)
    _write_cfg(
        tmp_path, monkeypatch,
        {"slack": {"home_channel": {"id": "C0HOME999", "name": "oc-home"}}},
    )
    load_gateway_config()
    assert os.environ["SLACK_HOME_CHANNEL"] == "C0HOME999"
    assert os.environ["SLACK_HOME_CHANNEL_NAME"] == "oc-home"


def test_home_channel_env_takes_precedence(tmp_path, monkeypatch):
    monkeypatch.setenv("SLACK_HOME_CHANNEL", "C0ENVWINS")
    _write_cfg(tmp_path, monkeypatch, {"slack": {"home_channel": "C0CONFIG"}})
    load_gateway_config()
    assert os.environ["SLACK_HOME_CHANNEL"] == "C0ENVWINS"


def test_reply_to_mode_bridges_to_extra(tmp_path, monkeypatch):
    _write_cfg(
        tmp_path, monkeypatch,
        {"platforms": {"slack": {"reply_to_mode": "off"}}},
    )
    config = load_gateway_config()
    extra = config.platforms[Platform.SLACK].extra
    assert extra.get("reply_to_mode") == "off"


def _make_adapter_with_extra(extra: dict):
    """Build a SlackAdapter shell with the given config.extra without starting
    any network connection (slack-bolt is mocked in the test env)."""
    import sys
    from unittest.mock import MagicMock
    if "slack_bolt" not in sys.modules:
        sb = MagicMock()
        sys.modules["slack_bolt"] = sb
        sys.modules["slack_bolt.async_app"] = sb.async_app
        sys.modules["slack_bolt.adapter.socket_mode.async_handler"] = MagicMock()
        sys.modules["slack_sdk"] = MagicMock()
        sys.modules["slack_sdk.web.async_client"] = MagicMock()
    from gateway.platforms.slack import SlackAdapter
    from gateway.config import PlatformConfig

    adapter = SlackAdapter.__new__(SlackAdapter)
    adapter.config = PlatformConfig(enabled=True, extra=dict(extra))
    return adapter


def test_reply_to_mode_off_disables_top_level_threading():
    adapter = _make_adapter_with_extra({"reply_to_mode": "off"})
    # Top-level channel message: metadata.thread_id == reply_to (synthetic
    # thread) -> "off" must reply directly in the channel (None thread_ts).
    ts = adapter._resolve_thread_ts(reply_to="123.45", metadata={"thread_id": "123.45"})
    assert ts is None


def test_reply_to_mode_off_keeps_real_thread():
    adapter = _make_adapter_with_extra({"reply_to_mode": "off"})
    # A message inside a real existing thread (thread_id != reply_to) stays
    # in-thread even with "off".
    ts = adapter._resolve_thread_ts(reply_to="999.99", metadata={"thread_id": "111.11"})
    assert ts == "111.11"


def test_reply_to_mode_first_keeps_default_threading():
    adapter = _make_adapter_with_extra({"reply_to_mode": "first"})
    # "first" (default-ish) must NOT disable threading.
    ts = adapter._resolve_thread_ts(reply_to="123.45", metadata={"thread_id": "123.45"})
    assert ts == "123.45"
