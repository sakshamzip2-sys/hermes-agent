"""Tests for Channel Access Bundles: the resolver (gateway/bundle_resolver.py)
AND the config.py materialization into the existing channel_prompts /
channel_skill_bindings paths."""
import os

import pytest
import yaml

from gateway.bundle_resolver import (
    ChannelAccessBundle,
    load_bundles,
    resolve_bundle,
    effective_toolsets_for_channel,
    bundle_channel_prompts,
    bundle_skill_bindings,
)
from gateway.config import Platform, load_gateway_config


@pytest.fixture(autouse=True)
def _restore_environ():
    # load_gateway_config() writes SLACK_* into os.environ; isolate it.
    saved = dict(os.environ)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


CFG = {
    "channel_access_bundles": [
        {
            "name": "engineering",
            "channel_ids": ["C0ENG01", "C0ENG02"],
            "system_prompt": "You are the engineering assistant.",
            "allowed_skills": ["git-basics", "code-review"],
            "allowed_toolsets": ["web", "vision"],
            "profile_slug": "coding",
        },
        {
            "name": "public-help",
            "channel_ids": "C0HELP",  # bare string accepted
            "system_prompt": "  Friendly help.  ",
            "allowed_toolsets": ["web"],
        },
    ]
}


def test_load_bundles_parses_all_fields():
    bundles = load_bundles(CFG)
    assert len(bundles) == 2
    eng = bundles[0]
    assert isinstance(eng, ChannelAccessBundle)
    assert eng.name == "engineering"
    assert eng.channel_ids == ["C0ENG01", "C0ENG02"]
    assert eng.allowed_skills == ["git-basics", "code-review"]
    assert eng.allowed_toolsets == ["web", "vision"]
    assert eng.profile_slug == "coding"
    assert eng.memory_isolated is True
    assert bundles[1].channel_ids == ["C0HELP"]
    assert bundles[1].system_prompt == "Friendly help."  # trimmed
    assert bundles[1].allowed_skills is None  # passthrough


def test_load_bundles_failopen():
    assert load_bundles(None) == []
    assert load_bundles({}) == []
    assert load_bundles({"channel_access_bundles": "nope"}) == []
    mixed = {
        "channel_access_bundles": [
            "junk",
            {"name": "no-channels"},  # skipped: no channel_ids
            {"channel_ids": ["C1"], "name": "ok"},
        ]
    }
    assert [b.name for b in load_bundles(mixed)] == ["ok"]


def test_resolve_bundle_match_and_miss():
    assert resolve_bundle("C0ENG02", CFG).name == "engineering"
    assert resolve_bundle("C0HELP", CFG).name == "public-help"
    assert resolve_bundle("C0NONE", CFG) is None
    assert resolve_bundle("", CFG) is None


def test_effective_toolsets_intersection_and_passthrough():
    plat_keys = {"web", "vision", "terminal", "memory"}
    assert effective_toolsets_for_channel("C0ENG01", plat_keys, CFG) == {"web", "vision"}
    # no bundle -> passthrough
    assert effective_toolsets_for_channel("C0NONE", plat_keys, CFG) == plat_keys
    # bundle with no allowed_toolsets -> passthrough
    cfg2 = {"channel_access_bundles": [{"name": "n", "channel_ids": ["C0X"]}]}
    assert effective_toolsets_for_channel("C0X", plat_keys, cfg2) == plat_keys


def test_bundle_derived_maps():
    prompts = bundle_channel_prompts(CFG)
    assert prompts["C0ENG01"] == "You are the engineering assistant."
    assert prompts["C0HELP"] == "Friendly help."
    binds = bundle_skill_bindings(CFG)
    eng = next(b for b in binds if b["id"] == "C0ENG01")
    assert eng["skills"] == ["git-basics", "code-review"]


def test_config_materializes_bundles_into_slack(tmp_path, monkeypatch):
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    cfg_yaml = {
        "slack": {"require_mention": True},
        "channel_access_bundles": [
            {
                "name": "eng",
                "channel_ids": ["C0ENG01"],
                "system_prompt": "Eng channel prompt.",
                "allowed_skills": ["git-basics"],
            }
        ],
    }
    (hermes_home / "config.yaml").write_text(yaml.safe_dump(cfg_yaml), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))

    config = load_gateway_config()
    extra = config.platforms[Platform.SLACK].extra
    assert extra.get("channel_prompts", {}).get("C0ENG01") == "Eng channel prompt."
    binds = extra.get("channel_skill_bindings", [])
    eng = next((b for b in binds if b.get("id") == "C0ENG01"), None)
    assert eng is not None and eng.get("skills") == ["git-basics"]


def test_explicit_channel_prompt_wins_over_bundle(tmp_path, monkeypatch):
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    cfg_yaml = {
        "slack": {"channel_prompts": {"C0ENG01": "EXPLICIT WINS"}},
        "channel_access_bundles": [
            {"name": "eng", "channel_ids": ["C0ENG01"], "system_prompt": "bundle prompt"}
        ],
    }
    (hermes_home / "config.yaml").write_text(yaml.safe_dump(cfg_yaml), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))

    config = load_gateway_config()
    extra = config.platforms[Platform.SLACK].extra
    assert extra.get("channel_prompts", {}).get("C0ENG01") == "EXPLICIT WINS"
