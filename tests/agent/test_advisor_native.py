from types import SimpleNamespace

import pytest


def test_build_advisor_tool_clamps_cap_and_enables_caching():
    from agent.advisor_native import build_advisor_tool

    tool = build_advisor_tool(
        {
            "model": "claude-opus-4-8",
            "max_tokens": 512,
            "max_uses": 2,
            "caching": {"ttl": "5m"},
        }
    )

    assert tool == {
        "type": "advisor_20260301",
        "name": "advisor",
        "model": "claude-opus-4-8",
        "max_tokens": 1024,
        "max_uses": 2,
        "caching": {"type": "ephemeral", "ttl": "5m"},
    }


@pytest.mark.parametrize(
    ("executor", "advisor"),
    [
        ("claude-haiku-4-5-20251001", "claude-sonnet-4-6"),
        ("anthropic/claude-sonnet-4.6", "claude-opus-4-8"),
        ("claude-sonnet-5", "claude-fable-5"),
        ("claude-opus-4-8", "claude-opus-4-7"),
        ("claude-fable-5", "claude-fable-5"),
    ],
)
def test_validate_advisor_pair_accepts_supported_pairs(executor, advisor):
    from agent.advisor_native import validate_advisor_pair

    validate_advisor_pair(executor, advisor)


def test_validate_advisor_pair_rejects_unsupported_pairs():
    from agent.advisor_native import AdvisorPairError, validate_advisor_pair

    with pytest.raises(AdvisorPairError):
        validate_advisor_pair("claude-opus-4-8", "claude-sonnet-4-6")


def test_apply_native_advisor_to_kwargs_adds_tool_and_beta_header():
    from agent.advisor_native import ADVISOR_BETA, apply_native_advisor_to_kwargs

    kwargs = {
        "model": "claude-sonnet-4-6",
        "messages": [],
        "tools": [{"name": "run_bash", "input_schema": {"type": "object"}}],
        "extra_headers": {"anthropic-beta": "fine-grained-tool-streaming-2025-05-14"},
    }

    applied = apply_native_advisor_to_kwargs(
        kwargs,
        executor_model="claude-sonnet-4-6",
        advisor_config={
            "enabled": True,
            "model": "claude-opus-4-8",
            "max_tokens": 2048,
            "max_uses": 3,
        },
    )

    assert applied is True
    assert kwargs["tools"][-1] == {
        "type": "advisor_20260301",
        "name": "advisor",
        "model": "claude-opus-4-8",
        "max_tokens": 2048,
        "max_uses": 3,
    }
    beta_header = kwargs["extra_headers"]["anthropic-beta"]
    assert "fine-grained-tool-streaming-2025-05-14" in beta_header
    assert ADVISOR_BETA in beta_header


def test_apply_native_advisor_default_off_leaves_kwargs_unchanged():
    from agent.advisor_native import apply_native_advisor_to_kwargs

    kwargs = {"model": "claude-sonnet-4-6", "messages": [], "tools": []}
    before = dict(kwargs)

    applied = apply_native_advisor_to_kwargs(
        kwargs,
        executor_model="claude-sonnet-4-6",
        advisor_config={"enabled": False, "model": "claude-opus-4-8"},
    )

    assert applied is False
    assert kwargs == before


def test_build_anthropic_kwargs_applies_native_advisor():
    from agent.anthropic_adapter import build_anthropic_kwargs
    from agent.advisor_native import ADVISOR_BETA

    kwargs = build_anthropic_kwargs(
        model="claude-sonnet-4-6",
        messages=[{"role": "user", "content": "q"}],
        tools=[],
        max_tokens=4096,
        reasoning_config=None,
        native_advisor={
            "enabled": True,
            "model": "claude-opus-4-8",
            "max_tokens": 2048,
            "max_uses": 1,
        },
    )

    assert kwargs["tools"] == [
        {
            "type": "advisor_20260301",
            "name": "advisor",
            "model": "claude-opus-4-8",
            "max_tokens": 2048,
            "max_uses": 1,
        }
    ]
    assert kwargs["extra_headers"]["anthropic-beta"] == ADVISOR_BETA


def test_normalize_advisor_blocks_reports_count_errors_truncation_and_pending():
    from agent.advisor_native import normalize_advisor_blocks

    info = normalize_advisor_blocks(
        [
            {"type": "server_tool_use", "id": "s1", "name": "advisor", "input": {}},
            {
                "type": "advisor_tool_result",
                "tool_use_id": "s1",
                "content": {
                    "type": "advisor_result",
                    "text": "advice",
                    "stop_reason": "max_tokens",
                },
            },
            {"type": "server_tool_use", "id": "s2", "name": "advisor", "input": {}},
            {
                "type": "advisor_tool_result",
                "tool_use_id": "s2",
                "content": {
                    "type": "advisor_tool_result_error",
                    "error_code": "overloaded",
                },
            },
            {"type": "server_tool_use", "id": "s3", "name": "advisor", "input": {}},
        ]
    )

    assert info.consult_count == 3
    assert info.error_codes == ["overloaded"]
    assert info.truncated is True
    assert info.pending is True


def test_advisor_iterations_extracts_billing_breakdown():
    from agent.advisor_native import advisor_iterations

    usage = SimpleNamespace(
        iterations=[
            {"type": "message", "input_tokens": 10},
            SimpleNamespace(type="advisor_message", input_tokens=20, output_tokens=30),
        ]
    )

    assert advisor_iterations(usage) == [
        {"type": "advisor_message", "input_tokens": 20, "output_tokens": 30}
    ]


def test_strip_advisor_history_removes_native_blocks_only():
    from agent.advisor_native import strip_advisor_history

    messages = [
        {"role": "user", "content": "q"},
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "thinking"},
                {"type": "server_tool_use", "id": "s1", "name": "advisor", "input": {}},
                {
                    "type": "advisor_tool_result",
                    "tool_use_id": "s1",
                    "content": {"type": "advisor_result", "text": "advice"},
                },
                {"type": "tool_use", "id": "c1", "name": "run_bash", "input": {}},
            ],
        },
    ]

    stripped = strip_advisor_history(messages)

    assert stripped[1]["content"] == [
        {"type": "text", "text": "thinking"},
        {"type": "tool_use", "id": "c1", "name": "run_bash", "input": {}},
    ]
