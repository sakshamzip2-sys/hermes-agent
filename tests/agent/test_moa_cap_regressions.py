from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest


CAP_REACHED = "[advisor cap reached - proceed with your own judgment]"


def _response(content="done", *, finish_reason="stop", stop_reason=None):
    message = SimpleNamespace(content=content, tool_calls=[])
    choice = SimpleNamespace(message=message, finish_reason=finish_reason)
    return SimpleNamespace(
        choices=[choice],
        usage=None,
        model="fake-model",
        stop_reason=stop_reason,
    )


def _write_config(home, *, extra=""):
    home.mkdir()
    (home / "config.yaml").write_text(
        f"""
moa:
  default_preset: review
  presets:
    review:
      fanout: on_demand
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


@pytest.fixture(autouse=True)
def _isolated_session_accounting(monkeypatch):
    from agent.moa_loop import clear_moa_session_accounting
    from gateway.session_context import _UNSET, _VAR_MAP

    session_var = _VAR_MAP["HERMES_SESSION_ID"]
    token = session_var.set(_UNSET)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    clear_moa_session_accounting()
    try:
        yield
    finally:
        clear_moa_session_accounting()
        session_var.reset(token)


def test_session_cap_persists_across_facade_rebuild_without_cross_session_leakage(
    monkeypatch, tmp_path
):
    home = tmp_path / ".hermes"
    _write_config(home, extra="      max_consults_per_session: 1")
    monkeypatch.setenv("HERMES_HOME", str(home))
    calls = []

    def fake_call_llm(**kwargs):
        calls.append(kwargs)
        return _response("advisor advice")

    monkeypatch.setattr("agent.moa_loop.call_llm", fake_call_llm)

    from agent.moa_loop import MoAChatCompletions

    monkeypatch.setenv("HERMES_SESSION_ID", "session-a")
    first = MoAChatCompletions("review").handle_consult_advisor([
        {"role": "user", "content": "first task"}
    ])
    rebuilt = MoAChatCompletions("review").handle_consult_advisor([
        {"role": "user", "content": "same session, rebuilt facade"}
    ])

    monkeypatch.setenv("HERMES_SESSION_ID", "session-b")
    other_session = MoAChatCompletions("review").handle_consult_advisor([
        {"role": "user", "content": "independent task"}
    ])

    assert "advisor advice" in first
    assert rebuilt == CAP_REACHED
    assert "advisor advice" in other_session
    assert len(calls) == 2


def test_session_accounting_can_be_cleared_explicitly(monkeypatch, tmp_path):
    home = tmp_path / ".hermes"
    _write_config(home, extra="      max_consults_per_session: 1")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_SESSION_ID", "clearable-session")
    monkeypatch.setattr(
        "agent.moa_loop.call_llm",
        lambda **_kwargs: _response("advisor advice"),
    )

    from agent.moa_loop import MoAChatCompletions, clear_moa_session_accounting

    assert "advisor advice" in MoAChatCompletions("review").handle_consult_advisor([
        {"role": "user", "content": "first"}
    ])
    assert (
        MoAChatCompletions("review").handle_consult_advisor([
            {"role": "user", "content": "second"}
        ])
        == CAP_REACHED
    )

    clear_moa_session_accounting("clearable-session")

    assert "advisor advice" in MoAChatCompletions("review").handle_consult_advisor([
        {"role": "user", "content": "after clear"}
    ])


def test_session_accounting_registry_evicts_oldest_sessions(monkeypatch, tmp_path):
    home = tmp_path / ".hermes"
    _write_config(home, extra="      max_consults_per_session: 1")
    monkeypatch.setenv("HERMES_HOME", str(home))
    calls = []

    def fake_call_llm(**kwargs):
        calls.append(kwargs)
        return _response("advisor advice")

    monkeypatch.setattr("agent.moa_loop.call_llm", fake_call_llm)
    monkeypatch.setattr("agent.moa_loop._MAX_TRACKED_CONSULT_SESSIONS", 2)

    from agent.moa_loop import MoAChatCompletions

    for session_id in ("bounded-a", "bounded-b", "bounded-c"):
        monkeypatch.setenv("HERMES_SESSION_ID", session_id)
        result = MoAChatCompletions("review").handle_consult_advisor([
            {"role": "user", "content": session_id}
        ])
        assert "advisor advice" in result

    monkeypatch.setenv("HERMES_SESSION_ID", "bounded-a")
    after_eviction = MoAChatCompletions("review").handle_consult_advisor([
        {"role": "user", "content": "oldest was evicted"}
    ])

    assert "advisor advice" in after_eviction
    assert len(calls) == 4


def test_concurrent_facades_reserve_one_session_consult_atomically(
    monkeypatch, tmp_path
):
    home = tmp_path / ".hermes"
    _write_config(home, extra="      max_consults_per_session: 1")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_SESSION_ID", "concurrent-session")
    calls = []

    def fake_call_llm(**kwargs):
        calls.append(kwargs)
        return _response("advisor advice")

    monkeypatch.setattr("agent.moa_loop.call_llm", fake_call_llm)

    from agent.moa_loop import MoAChatCompletions

    facades = [MoAChatCompletions("review"), MoAChatCompletions("review")]
    messages = [{"role": "user", "content": "one logical session"}]
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(
            executor.map(
                lambda facade: facade.handle_consult_advisor(messages), facades
            )
        )

    assert results.count(CAP_REACHED) == 1
    assert sum("advisor advice" in result for result in results) == 1
    assert len(calls) == 1


@pytest.mark.parametrize(
    "synthetic_user",
    [
        pytest.param(
            {
                "role": "user",
                "content": "Please continue after the empty response.",
                "_empty_recovery_synthetic": True,
            },
            id="flagged-empty-recovery",
        ),
        pytest.param(
            {
                "role": "user",
                "content": (
                    "[System: Your previous response was truncated by the output "
                    "length limit. Continue exactly where you left off. Do not "
                    "restart or repeat prior text. Finish the answer directly.]"
                ),
            },
            id="length-continuation",
        ),
        pytest.param(
            {
                "role": "user",
                "content": (
                    "[System: Continue now. Execute the required tool calls and only "
                    "send your final answer after completing the task.]"
                ),
            },
            id="intent-ack-control",
        ),
        pytest.param(
            {
                "role": "user",
                "content": (
                    "[Your active task list was preserved across context compression]\n"
                    "- [>] 1. Finish the task (in_progress)"
                ),
            },
            id="compression-control",
        ),
        pytest.param(
            {
                "role": "user",
                "content": (
                    "You've reached the maximum number of tool-calling iterations "
                    "allowed. Please provide a final response summarizing what you've "
                    "found and accomplished so far, without calling any more tools."
                ),
            },
            id="max-iteration-control",
        ),
    ],
)
def test_per_turn_cap_ignores_synthetic_users_but_resets_for_real_users(
    synthetic_user, monkeypatch, tmp_path
):
    home = tmp_path / ".hermes"
    _write_config(home, extra="      max_consults_per_turn: 1")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_SESSION_ID", "turn-identity-session")
    calls = []

    def fake_call_llm(**kwargs):
        calls.append(kwargs)
        return _response("advisor advice")

    monkeypatch.setattr("agent.moa_loop.call_llm", fake_call_llm)

    from agent.moa_loop import MoAChatCompletions

    facade = MoAChatCompletions("review")
    first_turn = [{"role": "user", "content": "solve this"}]
    same_turn = [
        *first_turn,
        {"role": "assistant", "content": "intermediate"},
        synthetic_user,
    ]
    next_real_turn = [
        *same_turn,
        {"role": "assistant", "content": "recovered"},
        # Identical text is still a real new turn because its ordinal changed.
        {"role": "user", "content": "solve this"},
    ]

    assert "advisor advice" in facade.handle_consult_advisor(first_turn)
    assert facade.handle_consult_advisor(same_turn) == CAP_REACHED
    assert "advisor advice" in facade.handle_consult_advisor(next_real_turn)
    assert len(calls) == 2


def test_one_shot_nudge_counts_synthetic_recovery_as_same_turn(monkeypatch, tmp_path):
    home = tmp_path / ".hermes"
    _write_config(home, extra="      nudge_turn: 2")
    monkeypatch.setenv("HERMES_HOME", str(home))
    calls = []

    def fake_call_llm(**kwargs):
        calls.append(kwargs)
        return _response("aggregator acted")

    monkeypatch.setattr("agent.moa_loop.call_llm", fake_call_llm)

    from agent.moa_loop import MoAChatCompletions

    facade = MoAChatCompletions("review")
    first_turn = [{"role": "user", "content": "solve this"}]
    same_turn = [
        *first_turn,
        {"role": "assistant", "content": "partial answer"},
        {
            "role": "user",
            "content": (
                "[System: The previous response was cut off by a network error "
                "mid-stream. Continue exactly where you left off. Do not restart "
                "or repeat prior text. Finish the answer directly.]"
            ),
        },
    ]

    facade.create(messages=first_turn, tools=[])
    facade.create(messages=same_turn, tools=[])
    facade.create(messages=same_turn, tools=[])

    next_turn = [
        *same_turn,
        {"role": "assistant", "content": "finished"},
        {"role": "user", "content": "a real follow-up"},
    ]
    facade.create(messages=next_turn, tools=[])
    facade.create(messages=next_turn, tools=[])

    nudge_presence = [
        "Advisor nudge" in call["messages"][-1]["content"] for call in calls
    ]
    assert nudge_presence == [False, True, False, False, True]


@pytest.mark.parametrize("reason_source", ["finish_reason", "stop_reason"])
def test_uncapped_provider_truncation_gets_non_numeric_marker(
    reason_source, monkeypatch, tmp_path
):
    home = tmp_path / ".hermes"
    _write_config(home)
    monkeypatch.setenv("HERMES_HOME", str(home))
    captured = {}

    def fake_call_llm(**kwargs):
        captured.update(kwargs)
        if reason_source == "finish_reason":
            return _response("short advice", finish_reason="length")
        return _response("short advice", stop_reason="max_tokens")

    monkeypatch.setattr("agent.moa_loop.call_llm", fake_call_llm)

    from agent.moa_loop import MoAChatCompletions

    guidance = MoAChatCompletions("review").handle_consult_advisor([
        {"role": "user", "content": "question"}
    ])

    assert "short advice" in guidance
    assert "[advisor output truncated by provider]" in guidance
    assert "reference_max_tokens=" not in guidance
    assert "max_tokens" not in captured
