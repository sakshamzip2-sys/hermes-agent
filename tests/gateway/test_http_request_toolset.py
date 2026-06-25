"""Regression test: http_request is a core tool that lives in every hermes-*
composite, but lacked a configurable key so the platform-toolset resolver's
key round-trip silently dropped it from every gateway. A standalone
`http_request` configurable toolset restores it on the subset-inference path."""
from hermes_cli.tools_config import _get_platform_tools, CONFIGURABLE_TOOLSETS
from toolsets import resolve_toolset, TOOLSETS, _HERMES_CORE_TOOLS


def _resolved_tools(cfg, platform):
    tools = set()
    for key in _get_platform_tools(cfg, platform):
        tools |= set(resolve_toolset(key))
    return tools


def test_http_request_is_a_core_tool_and_has_a_configurable_key():
    assert "http_request" in _HERMES_CORE_TOOLS
    assert "http_request" in TOOLSETS
    assert resolve_toolset("http_request") == ["http_request"]
    assert any(k == "http_request" for k, _, _ in CONFIGURABLE_TOOLSETS)


def test_messaging_gateways_resolve_http_request():
    # A composite-toolset (subset-inference) gateway like telegram.
    cfg = {"platform_toolsets": {"telegram": ["hermes-telegram"]}}
    tools = _resolved_tools(cfg, "telegram")
    assert "http_request" in tools
    # Sanity: the fix did not drop other core tools.
    for t in ("terminal", "web_search", "browser_navigate", "skill_run"):
        assert t in tools


def test_explicit_config_gateway_needs_the_key_listed():
    # Explicit-config path only includes listed keys.
    without = {"platform_toolsets": {"api_server": ["web", "terminal"]}}
    assert "http_request" not in _resolved_tools(without, "api_server")
    with_key = {"platform_toolsets": {"api_server": ["web", "terminal", "http_request"]}}
    assert "http_request" in _resolved_tools(with_key, "api_server")


def test_webhook_safe_does_not_gain_http_request():
    # The webhook-safe toolset is an explicit minimal list and must stay locked
    # down (no arbitrary HTTP) even though http_request is now a key.
    from toolsets import _HERMES_WEBHOOK_SAFE_TOOLS
    assert "http_request" not in _HERMES_WEBHOOK_SAFE_TOOLS
