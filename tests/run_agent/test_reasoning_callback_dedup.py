"""The reasoning callback must receive each thinking trace exactly once.

The agent streams from the provider internally even when the HTTP caller is
non-streaming, so structured reasoning deltas fire _fire_reasoning_delta into
reasoning_callback. build_assistant_message then re-fired the assembled
reasoning_text into the SAME callback (its guard only checked
stream_delta_callback), so the gateway's non-stream accumulator collected the
whole trace twice and /v1/chat/completions returned reasoning_content with the
thinking text exactly doubled. The _reasoning_delta_fired flag (set on
successful delta delivery, reset at each API-call wrapper entry) suppresses
the re-fire; calls whose reasoning never streamed still get the final fire.
"""

from unittest.mock import patch

from run_agent import AIAgent


def _make_agent(captured):
    with (
        patch("run_agent.get_tool_definitions", return_value=[]),
        patch("run_agent.check_toolset_requirements", return_value={}),
        patch("run_agent.OpenAI"),
    ):
        agent = AIAgent(
            api_key="test-key-1234567890",
            base_url="https://openrouter.ai/api/v1",
            quiet_mode=True,
            reasoning_callback=lambda text: captured.append(text),
        )
    return agent


class _Msg:
    def __init__(self, content, reasoning_content):
        self.content = content
        self.reasoning_content = reasoning_content
        self.tool_calls = None


def test_streamed_reasoning_not_refired_on_final_message():
    """Deltas already delivered the trace -> the final rebuild must not re-fire."""
    captured = []
    agent = _make_agent(captured)

    # Simulate the internal provider stream delivering the trace as deltas
    # (what interruptible_streaming_api_call does for a non-stream caller).
    agent._reasoning_delta_fired = False
    agent._fire_reasoning_delta("thinking ")
    agent._fire_reasoning_delta("hard")
    assert captured == ["thinking ", "hard"]

    # The reconstructed final message carries the same assembled trace.
    result = agent._build_assistant_message(_Msg("answer", "thinking hard"), "stop")

    assert result["reasoning"] == "thinking hard"
    # No duplicate delivery: the accumulator would have shown the trace twice.
    assert "".join(captured) == "thinking hard"


def test_unstreamed_reasoning_still_fires_final_callback():
    """A response whose reasoning never streamed keeps the final fire."""
    captured = []
    agent = _make_agent(captured)

    agent._reasoning_delta_fired = False  # wrapper reset, no deltas fired
    result = agent._build_assistant_message(_Msg("answer", "quiet thoughts"), "stop")

    assert result["reasoning"] == "quiet thoughts"
    assert captured == ["quiet thoughts"]


def test_flag_resets_per_api_call_so_later_turns_fire():
    """The suppression must not leak into a later call with no deltas."""
    captured = []
    agent = _make_agent(captured)

    agent._reasoning_delta_fired = False
    agent._fire_reasoning_delta("turn one")
    agent._build_assistant_message(_Msg("a1", "turn one"), "stop")
    assert "".join(captured) == "turn one"

    # Next API call: wrapper resets the flag; this response never streams.
    agent._reasoning_delta_fired = False
    agent._build_assistant_message(_Msg("a2", "turn two"), "stop")
    assert captured == ["turn one", "turn two"]
