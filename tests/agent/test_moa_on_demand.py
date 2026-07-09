from types import SimpleNamespace

from agent.tool_dispatch_helpers import make_tool_result_message


def _response(content="done", *, finish_reason="stop", tool_calls=None):
    message = SimpleNamespace(content=content, tool_calls=tool_calls or [])
    choice = SimpleNamespace(message=message, finish_reason=finish_reason)
    return SimpleNamespace(choices=[choice], usage=None, model="fake-model")


def _tool_call(name, arguments="{}"):
    return SimpleNamespace(
        id="call_1",
        type="function",
        function=SimpleNamespace(name=name, arguments=arguments),
    )


def _write_config(home, *, fanout="on_demand", extra=""):
    home.mkdir()
    (home / "config.yaml").write_text(
        f"""
moa:
  default_preset: review
  presets:
    review:
      fanout: {fanout}
      reference_max_tokens: 12
      reference_models:
        - provider: openrouter
          model: advisor-a
      aggregator:
        provider: openrouter
        model: anthropic/claude-opus-4.8
{extra}
""".strip(),
        encoding="utf-8",
    )


def _tool_names(tools):
    names = []
    for tool in tools or []:
        fn = tool.get("function") if isinstance(tool, dict) else None
        if isinstance(fn, dict):
            names.append(fn.get("name"))
    return names


def _content_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
        return "\n".join(parts)
    return str(content)


def test_on_demand_skips_automatic_fanout_and_injects_consult_tool(monkeypatch, tmp_path):
    home = tmp_path / ".hermes"
    _write_config(home, fanout="on_demand")
    monkeypatch.setenv("HERMES_HOME", str(home))
    calls = []

    def fake_call_llm(**kwargs):
        calls.append(kwargs)
        return _response("aggregator acted")

    monkeypatch.setattr("agent.moa_loop.call_llm", fake_call_llm)

    from agent.moa_loop import CONSULT_ADVISOR_TOOL_NAME, MoAChatCompletions

    facade = MoAChatCompletions("review")
    facade.create(
        messages=[{"role": "user", "content": "solve this"}],
        tools=[{"type": "function", "function": {"name": "read_file"}}],
    )

    assert [c["task"] for c in calls] == ["moa_aggregator"]
    assert CONSULT_ADVISOR_TOOL_NAME in _tool_names(calls[0]["tools"])
    assert "read_file" in _tool_names(calls[0]["tools"])


def test_on_demand_consult_runs_inside_real_agent_loop(monkeypatch, tmp_path):
    home = tmp_path / ".hermes"
    _write_config(
        home,
        fanout="on_demand",
        extra="      max_consults_per_turn: 2",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    calls = []
    aggregator_calls = {"count": 0}

    from agent.moa_loop import CONSULT_ADVISOR_TOOL_NAME

    def fake_call_llm(**kwargs):
        calls.append(kwargs)
        if kwargs["task"] == "moa_reference":
            return _response("advisor says verify the edge case")

        aggregator_calls["count"] += 1
        if aggregator_calls["count"] == 1:
            assert CONSULT_ADVISOR_TOOL_NAME in _tool_names(kwargs["tools"])
            return _response(
                "",
                finish_reason="tool_calls",
                tool_calls=[_tool_call(CONSULT_ADVISOR_TOOL_NAME)],
            )

        tool_results = [
            m
            for m in kwargs["messages"]
            if m.get("role") == "tool"
            and m.get("name") == CONSULT_ADVISOR_TOOL_NAME
        ]
        assert tool_results
        assert "advisor says verify the edge case" in _content_text(
            tool_results[-1]["content"]
        )
        return _response("final answer after advisor consult")

    monkeypatch.setattr("agent.moa_loop.call_llm", fake_call_llm)

    from run_agent import AIAgent

    agent = AIAgent(
        api_key="moa-virtual-provider",
        base_url="moa://local",
        model="review",
        provider="moa",
        quiet_mode=True,
        skip_context_files=True,
        skip_memory=True,
        enabled_toolsets=["file"],
        max_iterations=3,
    )

    result = agent.run_conversation("solve this with a second opinion")

    assert result["final_response"] == "final answer after advisor consult"
    assert [c["task"] for c in calls] == [
        "moa_aggregator",
        "moa_reference",
        "moa_aggregator",
    ]


def test_existing_fanout_modes_do_not_expose_consult_tool(monkeypatch, tmp_path):
    home = tmp_path / ".hermes"
    _write_config(home, fanout="per_iteration")
    monkeypatch.setenv("HERMES_HOME", str(home))
    calls = []

    def fake_call_llm(**kwargs):
        calls.append(kwargs)
        if kwargs["task"] == "moa_reference":
            return _response("advisor advice")
        return _response("aggregator acted")

    monkeypatch.setattr("agent.moa_loop.call_llm", fake_call_llm)

    from agent.moa_loop import CONSULT_ADVISOR_TOOL_NAME, MoAChatCompletions

    facade = MoAChatCompletions("review")
    facade.create(messages=[{"role": "user", "content": "solve this"}], tools=[])

    assert [c["task"] for c in calls] == ["moa_reference", "moa_aggregator"]
    assert CONSULT_ADVISOR_TOOL_NAME not in _tool_names(calls[-1].get("tools"))
    assert facade.virtual_tool_names() == set()


def test_handle_consult_advisor_runs_references_and_enforces_turn_cap(monkeypatch, tmp_path):
    home = tmp_path / ".hermes"
    _write_config(
        home,
        fanout="on_demand",
        extra="      max_consults_per_turn: 1",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    calls = []
    events = []

    def fake_call_llm(**kwargs):
        calls.append(kwargs)
        return _response("advisor advice")

    monkeypatch.setattr("agent.moa_loop.call_llm", fake_call_llm)

    from agent.moa_loop import CONSULT_ADVISOR_TOOL_NAME, MoAChatCompletions

    facade = MoAChatCompletions(
        "review",
        reference_callback=lambda ev, **kw: events.append((ev, kw)),
    )
    messages = [
        {"role": "user", "content": "solve this"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "c1",
                    "function": {"name": CONSULT_ADVISOR_TOOL_NAME, "arguments": "{}"},
                }
            ],
        },
    ]

    guidance = facade.handle_consult_advisor(messages)
    capped = facade.handle_consult_advisor(messages)

    assert "advisor advice" in guidance
    assert capped == "[advisor cap reached - proceed with your own judgment]"
    assert [c["task"] for c in calls] == ["moa_reference"]
    assert [ev for ev, _kw in events] == ["moa.reference", "moa.aggregating"]
    assert events[0][1]["source"] == CONSULT_ADVISOR_TOOL_NAME


def test_on_demand_nudge_is_appended_once_at_configured_turn(monkeypatch, tmp_path):
    home = tmp_path / ".hermes"
    _write_config(
        home,
        fanout="on_demand",
        extra="      nudge_turn: 2",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    calls = []

    def fake_call_llm(**kwargs):
        calls.append(kwargs)
        return _response("aggregator acted")

    monkeypatch.setattr("agent.moa_loop.call_llm", fake_call_llm)

    from agent.moa_loop import MoAChatCompletions

    facade = MoAChatCompletions("review")
    messages = [{"role": "user", "content": "solve this"}]
    facade.create(messages=messages, tools=[])
    facade.create(messages=messages, tools=[])
    facade.create(messages=messages, tools=[])

    assert "Advisor nudge" not in calls[0]["messages"][-1]["content"]
    assert "Advisor nudge" in calls[1]["messages"][-1]["content"]
    assert "Advisor nudge" not in calls[2]["messages"][-1]["content"]


def test_consult_advisor_marks_truncated_reference_output(monkeypatch, tmp_path):
    home = tmp_path / ".hermes"
    _write_config(home, fanout="on_demand")
    monkeypatch.setenv("HERMES_HOME", str(home))

    def fake_call_llm(**kwargs):
        return _response("short advice", finish_reason="length")

    monkeypatch.setattr("agent.moa_loop.call_llm", fake_call_llm)

    from agent.moa_loop import MoAChatCompletions

    facade = MoAChatCompletions("review")
    guidance = facade.handle_consult_advisor([{"role": "user", "content": "q"}])

    assert "short advice" in guidance
    assert "[advisor output truncated at reference_max_tokens=12]" in guidance


def test_consult_advisor_appends_brevity_hint_to_advisory_view(monkeypatch, tmp_path):
    home = tmp_path / ".hermes"
    _write_config(
        home,
        fanout="on_demand",
        extra='      advisor_brevity_hint: "Answer in three bullets."',
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    captured = {}

    def fake_call_llm(**kwargs):
        captured.update(kwargs)
        return _response("advisor advice")

    monkeypatch.setattr("agent.moa_loop.call_llm", fake_call_llm)

    from agent.moa_loop import CONSULT_ADVISOR_TOOL_NAME, MoAChatCompletions

    facade = MoAChatCompletions("review")
    facade.handle_consult_advisor(
        [
            {"role": "user", "content": "q"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c1",
                        "function": {
                            "name": CONSULT_ADVISOR_TOOL_NAME,
                            "arguments": "{}",
                        },
                    }
                ],
            },
        ]
    )

    assert captured["messages"][-1]["role"] == "user"
    assert "Answer in three bullets." in captured["messages"][-1]["content"]


def test_virtual_consult_tool_is_accepted_by_validation_seam():
    from agent.conversation_loop import _valid_tool_names_for_agent
    from agent.moa_loop import CONSULT_ADVISOR_TOOL_NAME

    agent = SimpleNamespace(
        valid_tool_names={"read_file"},
        client=SimpleNamespace(
            virtual_tool_names=lambda: {CONSULT_ADVISOR_TOOL_NAME},
        ),
    )

    assert _valid_tool_names_for_agent(agent) == {
        "read_file",
        CONSULT_ADVISOR_TOOL_NAME,
    }


def test_tool_executor_intercepts_virtual_consult_tool(monkeypatch):
    from agent.moa_loop import CONSULT_ADVISOR_TOOL_NAME
    from agent.tool_executor import execute_tool_calls_sequential

    captured = {}
    def handle_consult(messages):
        captured["seen_messages"] = list(messages)
        return "advisor result"

    client = SimpleNamespace(
        virtual_tool_names=lambda: {CONSULT_ADVISOR_TOOL_NAME},
        handle_consult_advisor=handle_consult,
    )
    agent = SimpleNamespace(
        client=client,
        _interrupt_requested=False,
        quiet_mode=True,
        tool_progress_mode="off",
        context_compressor=None,
        _flush_messages_to_session_db=lambda messages: None,
        _apply_pending_steer_to_tool_results=lambda messages, count: None,
        log_prefix="",
    )
    tool_call = SimpleNamespace(
        id="call_1",
        function=SimpleNamespace(name=CONSULT_ADVISOR_TOOL_NAME, arguments="{}"),
    )
    assistant_message = SimpleNamespace(tool_calls=[tool_call])
    messages = [
        {"role": "user", "content": "q"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "function": {"name": CONSULT_ADVISOR_TOOL_NAME, "arguments": "{}"},
                }
            ],
        },
    ]

    execute_tool_calls_sequential(agent, assistant_message, messages, "task")

    assert captured["seen_messages"] == messages[:-1]
    assert messages[-1] == make_tool_result_message(
        CONSULT_ADVISOR_TOOL_NAME,
        "advisor result",
        "call_1",
    )
