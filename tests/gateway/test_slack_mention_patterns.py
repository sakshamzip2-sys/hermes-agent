"""Tests for Slack text-mention triggers ("@oc" / "@OpenComputer" + phrases).

The native Slack mention (``<@bot_id>``) already activates the bot; these cover
the documented ``mention_patterns`` layer that also treats an @-prefixed tag or a
free-text phrase as a mention, plus the config reader that controls the list.
"""

import sys
from unittest.mock import MagicMock

import pytest


# ---------------------------------------------------------------------------
# Mock slack-bolt so the adapter module imports without the real library.
# ---------------------------------------------------------------------------

def _ensure_slack_mock():
    if "slack_bolt" in sys.modules and hasattr(sys.modules["slack_bolt"], "__file__"):
        return
    slack_bolt = MagicMock()
    slack_bolt.async_app.AsyncApp = MagicMock
    slack_bolt.adapter.socket_mode.async_handler.AsyncSocketModeHandler = MagicMock
    slack_sdk = MagicMock()
    slack_sdk.web.async_client.AsyncWebClient = MagicMock
    for name, mod in [
        ("slack_bolt", slack_bolt),
        ("slack_bolt.async_app", slack_bolt.async_app),
        ("slack_bolt.adapter", slack_bolt.adapter),
        ("slack_bolt.adapter.socket_mode", slack_bolt.adapter.socket_mode),
        ("slack_bolt.adapter.socket_mode.async_handler", slack_bolt.adapter.socket_mode.async_handler),
        ("slack_sdk", slack_sdk),
        ("slack_sdk.web", slack_sdk.web),
        ("slack_sdk.web.async_client", slack_sdk.web.async_client),
    ]:
        sys.modules.setdefault(name, mod)
    sys.modules.setdefault("aiohttp", MagicMock())


_ensure_slack_mock()

from gateway.platforms import slack as slack_mod  # noqa: E402


# ---------------------------------------------------------------------------
# _compile_mention_triggers — detection
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "text",
    [
        "@oc what's the revenue?",
        "hey @oc can you help",
        "@OpenComputer summarize this",
        "@opencomputer please draft an NDA",
        "ping @OC now",  # case-insensitive
    ],
)
def test_tag_triggers_detected(text):
    detect, _ = slack_mod._compile_mention_triggers(["@oc", "@opencomputer"])
    assert detect is not None
    assert detect.search(text) is not None


@pytest.mark.parametrize(
    "text",
    [
        "the oc team shipped it",       # bare word, no @
        "look at doc.oc later",          # not @-prefixed
        "email me at bob@oc.com",        # email-like, lookbehind blocks it
        "<@U12345> hello",               # real slack mention encoding, not a tag
        "@oceanography is cool",         # word boundary blocks partial match
    ],
)
def test_tag_triggers_do_not_overfire(text):
    detect, _ = slack_mod._compile_mention_triggers(["@oc", "@opencomputer"])
    assert detect is not None
    assert detect.search(text) is None


def test_phrase_trigger_detected_as_substring():
    detect, strip = slack_mod._compile_mention_triggers(["hey opencomputer"])
    assert detect is not None
    assert detect.search("well hey opencomputer, do this") is not None
    # Phrases are not stripped (natural language), so strip_re is None here.
    assert strip is None


def test_mixed_tags_and_phrases():
    detect, strip = slack_mod._compile_mention_triggers(["@oc", "hey opencomputer"])
    assert detect.search("@oc hi") is not None
    assert detect.search("hey opencomputer hi") is not None
    assert detect.search("nothing here") is None
    # strip only removes the tag form.
    assert strip is not None and strip.search("@oc") is not None
    assert strip.search("hey opencomputer") is None


def test_empty_disables():
    detect, strip = slack_mod._compile_mention_triggers([])
    assert detect is None and strip is None
    detect, strip = slack_mod._compile_mention_triggers(["", "  ", "@"])
    assert detect is None and strip is None


def test_tag_strip_is_clean():
    _, strip = slack_mod._compile_mention_triggers(["@oc"])
    assert strip.sub("", "@oc summarize the thread").strip() == "summarize the thread"


# ---------------------------------------------------------------------------
# _slack_mention_patterns reader (called with a stub self)
# ---------------------------------------------------------------------------

class _FakeCfg:
    def __init__(self, extra):
        self.extra = extra


class _FakeSelf:
    def __init__(self, extra):
        self.config = _FakeCfg(extra)


def _patterns(extra):
    return slack_mod.SlackAdapter._slack_mention_patterns(_FakeSelf(extra))


def test_patterns_default_when_unset(monkeypatch):
    monkeypatch.delenv("SLACK_MENTION_PATTERNS", raising=False)
    assert _patterns({}) == ["@oc", "@opencomputer"]


def test_patterns_from_config_extra_list(monkeypatch):
    monkeypatch.delenv("SLACK_MENTION_PATTERNS", raising=False)
    assert _patterns({"mention_patterns": ["@bot", "hey assistant"]}) == ["@bot", "hey assistant"]


def test_patterns_empty_list_disables(monkeypatch):
    monkeypatch.delenv("SLACK_MENTION_PATTERNS", raising=False)
    assert _patterns({"mention_patterns": []}) == []


def test_patterns_from_env_csv(monkeypatch):
    monkeypatch.setenv("SLACK_MENTION_PATTERNS", "@oc, @opencomputer, @computer")
    assert _patterns({}) == ["@oc", "@opencomputer", "@computer"]


def test_patterns_config_extra_beats_env(monkeypatch):
    monkeypatch.setenv("SLACK_MENTION_PATTERNS", "@fromenv")
    assert _patterns({"mention_patterns": ["@fromconfig"]}) == ["@fromconfig"]


# ---------------------------------------------------------------------------
# format_message: GFM table -> code block (Slack has no native tables)
# ---------------------------------------------------------------------------

def _adapter():
    from gateway.config import PlatformConfig
    return slack_mod.SlackAdapter(PlatformConfig(enabled=True, token="xoxb-x"))


def test_format_message_wraps_table_in_code_block():
    a = _adapter()
    md = "| Field | Value |\n|---|---|\n| Name | foo |\n| Age | 3 |"
    out = a.format_message(md)
    assert "```" in out                      # wrapped in a code fence
    assert "| Field | Value |" in out        # pipes preserved (monospace alignment)


def test_format_message_non_table_unaffected():
    a = _adapter()
    out = a.format_message("just a normal line with a | pipe in it")
    assert "```" not in out                   # a lone pipe is not a table


def test_format_message_table_with_surrounding_text():
    a = _adapter()
    md = "Results:\n\n| A | B |\n|---|---|\n| 1 | 2 |\n\nThanks."
    out = a.format_message(md)
    assert "Results:" in out and "Thanks." in out
    assert "```" in out
