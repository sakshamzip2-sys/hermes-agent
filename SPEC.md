# WS-2 Spec

## End State
`fanout: on_demand` skips automatic reference fan-out and instead exposes a
temporary `consult_advisor` tool to the acting aggregator. Existing
`per_iteration` and `user_turn` behavior stays unchanged.

## Tasks
1. Add `_CONSULT_ADVISOR_TOOL` and virtual-tool helpers to `agent/moa_loop.py`.
2. Factor the reference fan-out/accounting/event/trace path so both automatic
   cadences and `handle_consult_advisor(api_messages)` use the same code.
3. Add consult caps, one-shot nudge support, brevity hint in the advisory view,
   truncation marker on length/max_tokens reference stops, and prompt wording
   upgrade while keeping the "NOT the acting agent" core.
4. Add a minimal `agent/conversation_loop.py` seam so virtual MoA tools pass
   validation.
5. Add `agent/tool_executor.py` interception so `consult_advisor` returns a
   normal tool result without entering core tool dispatch.
6. Add tests in `tests/agent/test_moa_on_demand.py` and append only to existing
   MoA tests if needed.

## Acceptance
`uv run pytest tests/agent/test_moa_on_demand.py -q`
`uv run pytest tests/run_agent/test_moa_loop_mode.py -q`
`uv run pytest tests/hermes_cli/test_moa_config.py -q`

## Out Of Scope
Native Anthropic advisor path; default preset cadence/model changes; docs/harness.
