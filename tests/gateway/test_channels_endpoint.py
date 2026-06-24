"""GET /api/channels - delivery targets for the Schedule "deliver to" dropdown.

Always exposes the two infrastructure targets (reply-where-created + web/desktop)
so the dropdown is never empty, plus any connected messaging channel. Auth is the
standard Bearer check.
"""
from __future__ import annotations

import json

import pytest
from aiohttp.test_utils import make_mocked_request

from gateway.config import PlatformConfig
from gateway.platforms.api_server import APIServerAdapter


def _adapter(api_key: str = "") -> APIServerAdapter:
    extra = {"key": api_key} if api_key else {}
    return APIServerAdapter(PlatformConfig(enabled=True, extra=extra))


async def _channels(resp) -> list:
    return json.loads(resp.body.decode())["channels"]


@pytest.mark.asyncio
async def test_channels_always_includes_web_and_origin_defaults():
    adapter = _adapter()
    resp = await adapter._handle_list_channels(make_mocked_request("GET", "/api/channels"))
    assert resp.status == 200
    channels = await _channels(resp)
    ids = {c["id"] for c in channels}
    # The two infrastructure targets are always present, even if config fails.
    assert "origin" in ids
    assert "local" in ids
    web = next(c for c in channels if c["id"] == "local")
    assert web["group"] == "default"


@pytest.mark.asyncio
async def test_channels_requires_auth_when_key_set():
    adapter = _adapter(api_key="sk-secret")
    # No Authorization header -> 401 from _check_auth.
    resp = await adapter._handle_list_channels(make_mocked_request("GET", "/api/channels"))
    assert resp.status == 401


@pytest.mark.asyncio
async def test_channels_connected_entries_are_well_formed_if_present():
    adapter = _adapter()
    resp = await adapter._handle_list_channels(make_mocked_request("GET", "/api/channels"))
    channels = await _channels(resp)
    for c in channels:
        assert "id" in c and "label" in c and "group" in c
        if c["group"] == "connected":
            assert "platform" in c and "has_home" in c


class _FakeConfig:
    """Minimal stand-in for GatewayConfig that drives the handler's enumeration."""

    def __init__(self, homes):
        # homes: dict[Platform, Optional[HomeChannel]]
        self._homes = homes

    def get_connected_platforms(self):
        return list(self._homes.keys())

    def get_home_channel(self, platform):
        return self._homes.get(platform)


@pytest.mark.asyncio
async def test_channels_lists_a_connected_platform_with_its_home(monkeypatch):
    # The core requirement: ONLY connected channels appear, labelled by their home
    # channel. Inject a connected Telegram + a connected Slack with no home set.
    import gateway.config as gconfig
    from gateway.config import HomeChannel, Platform

    homes = {
        Platform.TELEGRAM: HomeChannel(platform=Platform.TELEGRAM, chat_id="123", name="My Telegram"),
        Platform.SLACK: None,  # connected but no /sethome run yet
    }
    # The handler does `from gateway.config import load_gateway_config` (the OBJECT
    # loader, not gateway.run._load_gateway_config which returns a raw dict).
    monkeypatch.setattr(gconfig, "load_gateway_config", lambda: _FakeConfig(homes))

    adapter = _adapter()
    resp = await adapter._handle_list_channels(make_mocked_request("GET", "/api/channels"))
    channels = await _channels(resp)
    by_id = {c["id"]: c for c in channels}

    # web/desktop defaults still present.
    assert "origin" in by_id and "local" in by_id
    # Telegram appears, labelled by its home channel, flagged has_home.
    assert by_id["telegram"]["group"] == "connected"
    assert by_id["telegram"]["label"] == "My Telegram"
    assert by_id["telegram"]["has_home"] is True
    assert by_id["telegram"]["chat_id"] == "123"
    # Slack appears but is flagged as having no home channel (UI warns, doesn't hide).
    assert by_id["slack"]["group"] == "connected"
    assert by_id["slack"]["has_home"] is False
