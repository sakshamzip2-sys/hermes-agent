from types import SimpleNamespace
from unittest.mock import patch

import pytest


def _block(block_type, **values):
    return SimpleNamespace(type=block_type, **values)


def _usage(*, input_tokens=10, output_tokens=5, iterations=None):
    return SimpleNamespace(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_input_tokens=0,
        cache_creation_input_tokens=0,
        iterations=iterations or [],
    )


def _response(content, *, stop_reason="end_turn", usage=None):
    return SimpleNamespace(
        content=content,
        stop_reason=stop_reason,
        usage=usage or _usage(),
    )


def _native_config(**overrides):
    config = {
        "enabled": True,
        "model": "claude-opus-4-8",
        "max_tokens": 2048,
        "max_uses": 3,
        "caching": None,
    }
    config.update(overrides)
    return config


def test_transport_preserves_native_blocks_metadata_and_usage_iterations():
    from agent.transports import get_transport

    encrypted = {"ciphertext": "opaque-do-not-parse", "key_id": "k1"}
    raw = _response(
        [
            _block("server_tool_use", id="srv_1", name="advisor", input={}),
            _block(
                "advisor_tool_result",
                tool_use_id="srv_1",
                content=_block(
                    "advisor_redacted_result",
                    encrypted_content=encrypted,
                    stop_reason=None,
                ),
            ),
            _block("text", text="final answer"),
        ],
        usage=_usage(
            iterations=[
                {"type": "message", "input_tokens": 4, "output_tokens": 2},
                {
                    "type": "advisor_message",
                    "model": "claude-opus-4-8",
                    "input_tokens": 20,
                    "output_tokens": 8,
                },
            ]
        ),
    )

    normalized = get_transport("anthropic_messages").normalize_response(raw)

    assert normalized.content == "final answer"
    assert [b["type"] for b in normalized.anthropic_content_blocks] == [
        "server_tool_use",
        "advisor_tool_result",
        "text",
    ]
    assert normalized.anthropic_content_blocks[1]["content"]["encrypted_content"] == encrypted
    assert normalized.advisor_turn_info == {
        "consult_count": 1,
        "error_codes": [],
        "truncated": False,
        "pending": False,
    }
    assert normalized.advisor_iterations == [
        {
            "type": "advisor_message",
            "model": "claude-opus-4-8",
            "input_tokens": 20,
            "output_tokens": 8,
        }
    ]
    assert normalized.usage.prompt_tokens == 10
    assert normalized.usage.completion_tokens == 5


def test_native_blocks_round_trip_through_stored_assistant_message():
    from agent.anthropic_adapter import convert_messages_to_anthropic
    from agent.transports import get_transport

    result_content = {
        "type": "advisor_result",
        "text": "Keep this exact.",
        "stop_reason": "max_tokens",
    }
    raw = _response(
        [
            _block("server_tool_use", id="srv_1", name="advisor", input={}),
            _block(
                "advisor_tool_result",
                tool_use_id="srv_1",
                content=result_content,
            ),
            _block("text", text="answer"),
        ]
    )
    normalized = get_transport("anthropic_messages").normalize_response(raw)

    _, replay = convert_messages_to_anthropic(
        [
            {
                "role": "assistant",
                "content": normalized.content,
                "anthropic_content_blocks": normalized.anthropic_content_blocks,
            }
        ]
    )

    assert replay[0]["content"][0] == {
        "type": "server_tool_use",
        "id": "srv_1",
        "name": "advisor",
        "input": {},
    }
    assert replay[0]["content"][1] == {
        "type": "advisor_tool_result",
        "tool_use_id": "srv_1",
        "content": result_content,
    }


@pytest.mark.parametrize(
    "error_code",
    [
        "max_uses_exceeded",
        "too_many_requests",
        "overloaded",
        "prompt_too_long",
        "execution_time_exceeded",
        "unavailable",
    ],
)
def test_every_native_advisor_error_is_a_non_fatal_note(error_code):
    from agent.advisor_native import normalize_advisor_blocks

    info = normalize_advisor_blocks(
        [
            {"type": "server_tool_use", "id": "srv_1", "name": "advisor", "input": {}},
            {
                "type": "advisor_tool_result",
                "tool_use_id": "srv_1",
                "content": {
                    "type": "advisor_tool_result_error",
                    "error_code": error_code,
                },
            },
        ]
    )

    assert info.error_codes == [error_code]
    assert info.pending is False


def test_pending_detection_matches_tool_ids_not_only_block_counts():
    from agent.advisor_native import normalize_advisor_blocks

    info = normalize_advisor_blocks(
        [
            {"type": "server_tool_use", "id": "srv_unmatched", "name": "advisor", "input": {}},
            {
                "type": "advisor_tool_result",
                "tool_use_id": "srv_other",
                "content": {"type": "advisor_result", "text": "unrelated"},
            },
        ]
    )

    assert info.pending is True


def test_native_route_excludes_openrouter_and_compatible_gateways():
    from agent.advisor_native import is_native_advisor_route

    assert is_native_advisor_route(
        "anthropic",
        "anthropic_messages",
        "https://api.anthropic.com",
    )
    assert not is_native_advisor_route(
        "openrouter",
        "anthropic_messages",
        "https://openrouter.ai/api/v1",
    )
    assert not is_native_advisor_route(
        "minimax",
        "anthropic_messages",
        "https://api.minimax.io/anthropic",
    )


def test_pause_turn_resends_unchanged_assistant_with_same_tool_and_beta():
    from agent.auxiliary_client import _AnthropicCompletionsAdapter

    paused = _response(
        [_block("server_tool_use", id="srv_1", name="advisor", input={})],
        stop_reason="pause_turn",
    )
    completed = _response(
        [
            _block(
                "advisor_tool_result",
                tool_use_id="srv_1",
                content=_block("advisor_result", text="advice", stop_reason=None),
            ),
            _block("text", text="done"),
        ],
        usage=_usage(
            iterations=[
                {
                    "type": "advisor_message",
                    "model": "claude-opus-4-8",
                    "input_tokens": 21,
                    "output_tokens": 9,
                }
            ]
        ),
    )
    captured = []

    def fake_create(_client, kwargs):
        captured.append(kwargs)
        return [paused, completed][len(captured) - 1]

    adapter = _AnthropicCompletionsAdapter(
        SimpleNamespace(),
        "claude-sonnet-4-6",
    )
    with patch(
        "agent.anthropic_adapter.create_anthropic_message",
        side_effect=fake_create,
    ):
        response = adapter.create(
            model="claude-sonnet-4-6",
            messages=[{"role": "user", "content": "solve"}],
            native_advisor=_native_config(),
        )

    assert len(captured) == 2
    assert captured[1]["messages"][-1] == {
        "role": "assistant",
        "content": [
            {"type": "server_tool_use", "id": "srv_1", "name": "advisor", "input": {}}
        ],
    }
    assert captured[1]["tools"] == captured[0]["tools"]
    assert captured[1]["extra_headers"] == captured[0]["extra_headers"]
    assert [b["type"] for b in response.choices[0].message.anthropic_content_blocks] == [
        "server_tool_use",
        "advisor_tool_result",
        "text",
    ]
    assert response.choices[0].message.advisor_turn_info["pending"] is False
    assert response.usage.iterations[0]["type"] == "advisor_message"


def test_mixed_client_tool_use_does_not_auto_resume_pending_advisor():
    from agent.auxiliary_client import _AnthropicCompletionsAdapter

    mixed = _response(
        [
            _block("server_tool_use", id="srv_1", name="advisor", input={}),
            _block("tool_use", id="tool_1", name="read_file", input={"path": "a.py"}),
        ],
        stop_reason="tool_use",
    )
    calls = []

    def fake_create(_client, kwargs):
        calls.append(kwargs)
        return mixed

    adapter = _AnthropicCompletionsAdapter(SimpleNamespace(), "claude-sonnet-4-6")
    with patch(
        "agent.anthropic_adapter.create_anthropic_message",
        side_effect=fake_create,
    ):
        response = adapter.create(
            messages=[{"role": "user", "content": "inspect"}],
            native_advisor=_native_config(),
        )

    assert len(calls) == 1
    assert response.choices[0].finish_reason == "tool_calls"
    assert response.choices[0].message.advisor_turn_info["pending"] is True
    assert response.choices[0].message.tool_calls[0].function.name == "read_file"


def test_native_request_merges_common_oauth_fast_and_advisor_betas():
    from agent.advisor_native import ADVISOR_BETA
    from agent.anthropic_adapter import (
        _COMMON_BETAS,
        _FAST_MODE_BETA,
        _OAUTH_ONLY_BETAS,
        build_anthropic_kwargs,
    )

    kwargs = build_anthropic_kwargs(
        model="claude-opus-4-6",
        messages=[{"role": "user", "content": "q"}],
        tools=[],
        max_tokens=4096,
        reasoning_config=None,
        is_oauth=True,
        fast_mode=True,
        native_advisor=_native_config(),
    )

    betas = set(kwargs["extra_headers"]["anthropic-beta"].split(","))
    assert set(_COMMON_BETAS) <= betas
    assert set(_OAUTH_ONLY_BETAS) <= betas
    assert _FAST_MODE_BETA in betas
    assert ADVISOR_BETA in betas


def test_invalid_pair_warns_runs_without_advisor_and_strips_history(caplog):
    from agent.anthropic_adapter import build_anthropic_kwargs

    kwargs = build_anthropic_kwargs(
        model="claude-opus-4-8",
        messages=[
            {"role": "user", "content": "q"},
            {
                "role": "assistant",
                "content": "answer",
                "anthropic_content_blocks": [
                    {"type": "server_tool_use", "id": "srv_1", "name": "advisor", "input": {}},
                    {
                        "type": "advisor_tool_result",
                        "tool_use_id": "srv_1",
                        "content": {"type": "advisor_result", "text": "advice"},
                    },
                    {"type": "text", "text": "answer"},
                ],
            },
        ],
        tools=[],
        max_tokens=4096,
        reasoning_config=None,
        native_advisor=_native_config(model="claude-sonnet-4-6"),
    )

    assert "unsupported native advisor pair" in caplog.text
    assert not any(tool.get("type") == "advisor_20260301" for tool in kwargs.get("tools", []))
    assert "advisor-tool-2026-03-01" not in str(kwargs.get("extra_headers", {}))
    assert kwargs["messages"][-1]["content"] == [{"type": "text", "text": "answer"}]


def test_disabled_native_advisor_strips_blocks_from_all_history_channels():
    from agent.advisor_native import strip_advisor_history

    advisor_blocks = [
        {"type": "server_tool_use", "id": "srv_1", "name": "advisor", "input": {}},
        {
            "type": "advisor_tool_result",
            "tool_use_id": "srv_1",
            "content": {"type": "advisor_result", "text": "advice"},
        },
    ]
    stripped = strip_advisor_history(
        [
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "answer"}, *advisor_blocks],
                "anthropic_content_blocks": [
                    {"type": "text", "text": "answer"},
                    *advisor_blocks,
                ],
                "_anthropic_content_blocks": list(advisor_blocks),
            }
        ]
    )

    assert stripped == [
        {
            "role": "assistant",
            "content": [{"type": "text", "text": "answer"}],
            "anthropic_content_blocks": [{"type": "text", "text": "answer"}],
        }
    ]


def test_native_moa_replaces_client_fanout_accounts_usage_and_enforces_session_cap(monkeypatch):
    from agent.moa_loop import MoAChatCompletions, clear_moa_session_accounting

    preset = {
        "enabled": True,
        "fanout": "on_demand",
        "reference_models": [{"provider": "openrouter", "model": "advisor-a"}],
        "aggregator": {"provider": "anthropic", "model": "claude-sonnet-4-6"},
        "max_consults_per_turn": 3,
        "max_consults_per_session": 2,
        "native_advisor": _native_config(max_uses=3),
    }
    calls = []

    def fake_call_llm(**kwargs):
        calls.append(kwargs)
        enabled = bool((kwargs.get("native_advisor") or {}).get("enabled"))
        consult_count = 2 if enabled else 0
        iterations = (
            [
                {
                    "type": "advisor_message",
                    "model": "claude-opus-4-8",
                    "input_tokens": 30,
                    "output_tokens": 12,
                }
            ]
            if enabled
            else []
        )
        message = SimpleNamespace(
            content="done",
            tool_calls=[],
            advisor_turn_info={
                "consult_count": consult_count,
                "error_codes": [],
                "truncated": False,
                "pending": False,
            },
        )
        return SimpleNamespace(
            choices=[SimpleNamespace(message=message, finish_reason="stop")],
            usage=SimpleNamespace(iterations=iterations),
        )

    clear_moa_session_accounting()
    monkeypatch.setattr(MoAChatCompletions, "_current_preset", lambda self: preset)
    monkeypatch.setattr(
        "agent.moa_loop._slot_runtime",
        lambda slot: {
            "provider": "anthropic",
            "model": slot["model"],
            "base_url": "https://api.anthropic.com",
            "api_mode": "anthropic_messages",
        },
    )
    monkeypatch.setattr("agent.moa_loop._current_logical_session_id", lambda: "sess-native")
    monkeypatch.setattr("agent.moa_loop.call_llm", fake_call_llm)
    monkeypatch.setattr(
        "agent.usage_pricing.estimate_usage_cost",
        lambda *args, **kwargs: SimpleNamespace(
            amount_usd=0.25,
            status="estimated",
            source="table",
        ),
    )

    first = MoAChatCompletions("review")
    first.create(messages=[{"role": "user", "content": "solve"}], tools=[])
    usage, cost = first.consume_reference_usage()

    assert [call["task"] for call in calls] == ["moa_aggregator"]
    assert calls[0]["native_advisor"]["max_uses"] == 2
    assert all(
        tool.get("function", {}).get("name") != "consult_advisor"
        for tool in calls[0].get("tools", [])
    )
    assert usage.input_tokens == 30
    assert usage.output_tokens == 12
    assert float(cost) == 0.25

    second = MoAChatCompletions("review")
    second.create(messages=[{"role": "user", "content": "continue"}], tools=[])

    assert calls[1]["native_advisor"]["enabled"] is False
    clear_moa_session_accounting()


def test_session_cap_does_not_drop_a_mixed_turn_pending_advisor(monkeypatch):
    from agent.moa_loop import MoAChatCompletions, clear_moa_session_accounting

    preset = {
        "enabled": True,
        "fanout": "on_demand",
        "reference_models": [],
        "aggregator": {"provider": "anthropic", "model": "claude-sonnet-4-6"},
        "max_consults_per_session": 1,
        "native_advisor": _native_config(max_uses=1),
    }
    calls = []

    def fake_call_llm(**kwargs):
        calls.append(kwargs)
        index = len(calls)
        if index == 1:
            info = {
                "consult_count": 1,
                "error_codes": [],
                "truncated": False,
                "pending": True,
            }
        else:
            info = {
                "consult_count": 0,
                "error_codes": [],
                "truncated": False,
                "pending": False,
            }
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content="done",
                        tool_calls=[],
                        advisor_turn_info=info,
                    ),
                    finish_reason="tool_calls" if index == 1 else "stop",
                )
            ],
            usage=SimpleNamespace(iterations=[]),
        )

    clear_moa_session_accounting()
    monkeypatch.setattr(MoAChatCompletions, "_current_preset", lambda self: preset)
    monkeypatch.setattr(
        "agent.moa_loop._slot_runtime",
        lambda slot: {
            "provider": "anthropic",
            "model": slot["model"],
            "base_url": "https://api.anthropic.com",
            "api_mode": "anthropic_messages",
        },
    )
    monkeypatch.setattr("agent.moa_loop._current_logical_session_id", lambda: "sess-pending")
    monkeypatch.setattr("agent.moa_loop.call_llm", fake_call_llm)

    facade = MoAChatCompletions("review")
    facade.create(messages=[{"role": "user", "content": "inspect"}], tools=[])
    facade.create(
        messages=[
            {"role": "user", "content": "inspect"},
            {
                "role": "assistant",
                "content": "",
                "anthropic_content_blocks": [
                    {
                        "type": "server_tool_use",
                        "id": "srv_1",
                        "name": "advisor",
                        "input": {},
                    },
                    {
                        "type": "tool_use",
                        "id": "tool_1",
                        "name": "read_file",
                        "input": {"path": "a.py"},
                    },
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "tool_1",
                "content": "file contents",
            },
        ],
        tools=[],
    )

    assert calls[1]["native_advisor"]["enabled"] is True
    assert calls[1]["native_advisor"]["max_uses"] == 1
    clear_moa_session_accounting()
