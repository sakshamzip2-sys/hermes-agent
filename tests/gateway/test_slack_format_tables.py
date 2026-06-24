"""Port test: Slack format_message converts GFM tables to code blocks."""
import sys
from unittest.mock import MagicMock
for _n in ["slack_bolt","slack_bolt.async_app","slack_bolt.adapter","slack_bolt.adapter.socket_mode","slack_bolt.adapter.socket_mode.async_handler","slack_sdk","slack_sdk.web","slack_sdk.web.async_client","aiohttp"]:
    sys.modules.setdefault(_n, MagicMock())
from plugins.platforms.slack.adapter import SlackAdapter  # noqa: E402
from gateway.config import PlatformConfig  # noqa: E402

def _a():
    return SlackAdapter(PlatformConfig(enabled=True, token="xoxb-x"))

def test_table_wrapped_in_code_block():
    out = _a().format_message("| Field | Value |\n|---|---|\n| Name | foo |")
    assert "```" in out and "| Field | Value |" in out

def test_non_table_unaffected():
    assert "```" not in _a().format_message("a normal | pipe line")

def test_table_with_surrounding_text():
    out = _a().format_message("Results:\n\n| A | B |\n|---|---|\n| 1 | 2 |\n\nThanks.")
    assert "Results:" in out and "Thanks." in out and "```" in out
