"""Regression tests for malformed platform YAML sections."""

import json
import logging

import pytest

from gateway.config import Platform, load_gateway_config


@pytest.fixture
def gateway_home(tmp_path, monkeypatch):
    home = tmp_path / "gateway-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


@pytest.mark.parametrize("malformed_extra", ["null", "disabled", "[]"])
def test_malformed_yaml_extra_preserves_platform_fields_and_defaults(
    gateway_home,
    caplog,
    malformed_extra,
):
    (gateway_home / "gateway.json").write_text(
        json.dumps({
            "platforms": {
                "telegram": {
                    "enabled": False,
                    "token": "legacy-token",
                    "extra": {"legacy_default": "kept"},
                }
            }
        }),
        encoding="utf-8",
    )
    (gateway_home / "config.yaml").write_text(
        "platforms:\n"
        "  telegram:\n"
        "    enabled: true\n"
        "    token: yaml-token\n"
        "    reply_to_mode: all\n"
        f"    extra: {malformed_extra}\n"
        "  webhook:\n"
        "    enabled: false\n",
        encoding="utf-8",
    )
    caplog.set_level(logging.WARNING, logger="gateway.config")

    config = load_gateway_config()

    telegram = config.platforms[Platform.TELEGRAM]
    assert telegram.enabled is True
    assert telegram.token == "yaml-token"
    assert telegram.reply_to_mode == "all"
    assert telegram.extra["legacy_default"] == "kept"
    assert Platform.WEBHOOK in config.platforms
    assert any(
        "Ignoring invalid platforms.telegram.extra" in record.message
        for record in caplog.records
    )


@pytest.mark.parametrize("legacy_extra", [None, "disabled", ["unexpected"]])
def test_malformed_legacy_extra_does_not_block_valid_yaml_extra(
    gateway_home,
    caplog,
    legacy_extra,
):
    (gateway_home / "gateway.json").write_text(
        json.dumps({
            "platforms": {
                "telegram": {
                    "enabled": False,
                    "extra": legacy_extra,
                }
            }
        }),
        encoding="utf-8",
    )
    (gateway_home / "config.yaml").write_text(
        "platforms:\n"
        "  telegram:\n"
        "    enabled: true\n"
        "    token: yaml-token\n"
        "    extra:\n"
        "      require_mention: false\n",
        encoding="utf-8",
    )
    caplog.set_level(logging.WARNING, logger="gateway.config")

    config = load_gateway_config()

    telegram = config.platforms[Platform.TELEGRAM]
    assert telegram.enabled is True
    assert telegram.token == "yaml-token"
    assert telegram.extra["require_mention"] is False
    assert any(
        "Ignoring invalid platforms.telegram.extra" in record.message
        for record in caplog.records
    )


@pytest.mark.parametrize("legacy_platform", [None, "disabled", ["unexpected"]])
def test_malformed_platform_entry_does_not_break_require_mention_bridge(
    gateway_home,
    legacy_platform,
):
    (gateway_home / "gateway.json").write_text(
        json.dumps({"platforms": {"telegram": legacy_platform}}),
        encoding="utf-8",
    )
    (gateway_home / "config.yaml").write_text(
        "require_mention: true\ntelegram: 1\n",
        encoding="utf-8",
    )

    config = load_gateway_config()

    assert config.platforms[Platform.TELEGRAM].extra["require_mention"] is True
