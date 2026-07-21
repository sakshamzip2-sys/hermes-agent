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
    from plugins.platforms.slack.adapter import SlackAdapter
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
    # "first" must NOT disable threading for a real existing thread.
    ts = adapter._resolve_thread_ts(reply_to="999.99", metadata={"thread_id": "111.11"})
    assert ts == "111.11"


# --- per-chunk threading (reply_to_mode first/all) -------------------------

import asyncio
from unittest.mock import AsyncMock, MagicMock


def _capture_chunk_thread_ts(mode_extra: dict, n_chunks: int = 3):
    """Send an n-chunk reply and return the thread_ts each chunk was posted
    with (None = posted to channel, not threaded)."""
    adapter = _make_adapter_with_extra({"reply_in_thread": True, **mode_extra})
    # Force the message to split into n_chunks of trivial content.
    adapter.truncate_message = lambda text, maxlen: [f"part{i}" for i in range(n_chunks)]
    adapter.format_message = lambda text: text
    adapter.stop_typing = AsyncMock()
    adapter._bot_message_ts = set()
    adapter._app = MagicMock()  # send() guards on a truthy _app
    adapter._pop_slash_context = lambda chat_id: None

    posted = []
    client = MagicMock()

    async def _post(**kwargs):
        posted.append(kwargs.get("thread_ts"))
        return {"ts": f"sent.{len(posted)}"}

    client.chat_postMessage = _post
    # NOTE(merge): upstream threads the Events API team_id through _get_client
    # for multi-workspace routing.
    adapter._get_client = lambda chat_id, team_id=None: client
    # A top-level channel message: metadata.thread_id == the message ts, so
    # _resolve_thread_ts threads under the user's message (thread_ts = "100.1").
    asyncio.run(
        adapter.send("C0CHAN", "hello", reply_to="100.1", metadata={"thread_id": "100.1"})
    )
    return posted


def test_reply_to_mode_all_threads_every_chunk():
    posted = _capture_chunk_thread_ts({"reply_to_mode": "all"})
    assert posted == ["100.1", "100.1", "100.1"]


def test_reply_to_mode_first_anchors_only_first_chunk():
    posted = _capture_chunk_thread_ts({"reply_to_mode": "first"})
    # chunk 0 threaded to the user's message; chunks 1+ posted to channel.
    assert posted == ["100.1", None, None]


def test_reply_to_mode_unset_is_backward_compatible_all():
    posted = _capture_chunk_thread_ts({})
    # Unset keeps the original behavior: every chunk threaded.
    assert posted == ["100.1", "100.1", "100.1"]


def _capture_tracked_ts(mode_extra: dict, n_chunks: int = 3):
    """Send an n-chunk reply and return (bot_message_ts set, SendResult)."""
    adapter = _make_adapter_with_extra({"reply_in_thread": True, **mode_extra})
    adapter.truncate_message = lambda text, maxlen: [f"part{i}" for i in range(n_chunks)]
    adapter.format_message = lambda text: text
    adapter.stop_typing = AsyncMock()
    adapter._bot_message_ts = set()
    adapter._BOT_TS_MAX = 5000
    adapter._app = MagicMock()
    adapter._pop_slash_context = lambda chat_id: None

    n = {"i": 0}
    client = MagicMock()

    async def _post(**kwargs):
        # chunk i gets ts "chunk.i"; thread_ts="100.1" when threaded.
        idx = n["i"]; n["i"] += 1
        return {"ts": f"chunk.{idx}"}

    client.chat_postMessage = _post
    # NOTE(merge): upstream threads the Events API team_id through _get_client
    # for multi-workspace routing.
    adapter._get_client = lambda chat_id, team_id=None: client
    res = asyncio.run(
        adapter.send("C0CHAN", "hi", reply_to="100.1", metadata={"thread_id": "100.1"})
    )
    return adapter._bot_message_ts, res


def test_first_mode_tracks_thread_anchor_not_continuation_chunk():
    # The edge-case fix: in "first" mode, the trailing top-level continuation
    # chunks (chunk.1, chunk.2) must NOT be tracked as bot thread messages —
    # only the first (threaded) chunk + the thread root.
    tracked, res = _capture_tracked_ts({"reply_to_mode": "first"})
    assert "chunk.0" in tracked          # the threaded reply IS tracked
    assert "chunk.1" not in tracked      # continuation chunk NOT tracked
    assert "chunk.2" not in tracked
    assert "100.1" in tracked            # thread root tracked
    assert res.message_id == "chunk.0"   # returned id is the anchored reply
