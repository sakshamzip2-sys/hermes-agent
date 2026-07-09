# Advisor Completion Loop State

## Objective
Close the remaining honesty gaps for Advisor Layer v2 until the local
integration branch is truly release-ready, excluding production-impacting
actions.

## End State
- Targeted advisor/MoA tests pass.
- Broad local conversation verifier either passes or is blocked only by a
  documented, unrelated pre-existing issue with exact evidence.
- A deterministic end-to-end on-demand consult smoke proves the real agent loop
  can call `consult_advisor`, receive advisor guidance as a tool result, and
  continue to a final answer.
- Docs and handback record exact commands, results, and remaining gates.

## Scope
In bounds:
- `/Users/saksham/OpenComputerV2/wt-adv-integration`.
- Advisor-layer code, tests, docs, harness, and low-risk local test-environment
  fixes needed to verify the branch.

Out of bounds:
- Pushes, deploys, Maya, service restarts, schema migrations, VM provisioning,
  production changes, or edits to `/Users/saksham/OpenComputerV2/OpenComputerV2`
  pre-existing dirty files.

## Metrics
- `targeted_pass`: true
- `conversation_pass`: true
- `e2e_smoke_pass`: true
- `blocked_reason`: none
- `stall_key`: {"blocked": "none", "conversation": true, "e2e": true, "failed": [], "targeted": true}
- `unchanged_iterations`: 0
- `iteration`: 1

## Last Iteration
```json
{
  "targeted_pass": true,
  "conversation_pass": true,
  "e2e_smoke_pass": true,
  "blocked_reason": "none",
  "elapsed_seconds": 64.5,
  "results": [
    {
      "cmd": "python -m compileall agent/moa_loop.py agent/conversation_loop.py agent/tool_executor.py agent/advisor_native.py agent/anthropic_adapter.py agent/auxiliary_client.py agent/transports/anthropic.py scripts/moa_ab.py",
      "rc": 0,
      "seconds": 0.06,
      "output_tail": ""
    },
    {
      "cmd": "pytest tests/hermes_cli/test_moa_config.py -q",
      "rc": 0,
      "seconds": 1.15,
      "output_tail": "..........................                                               [100%]\n26 passed in 0.80s\n"
    },
    {
      "cmd": "pytest tests/agent/test_moa_on_demand.py -q",
      "rc": 0,
      "seconds": 1.49,
      "output_tail": ".........                                                                [100%]\n9 passed in 1.16s\n"
    },
    {
      "cmd": "pytest tests/agent/test_advisor_native.py -q",
      "rc": 0,
      "seconds": 0.55,
      "output_tail": ".............                                                            [100%]\n13 passed in 0.18s\n"
    },
    {
      "cmd": "pytest tests/run_agent/test_moa_loop_mode.py -q",
      "rc": 0,
      "seconds": 3.1,
      "output_tail": "...........................                                              [100%]\n27 passed in 2.71s\n"
    },
    {
      "cmd": "pytest tests/tui_gateway/test_moa_reference_emit.py -q",
      "rc": 0,
      "seconds": 0.47,
      "output_tail": "...                                                                      [100%]\n3 passed in 0.21s\n"
    },
    {
      "cmd": "pytest tests/agent -q -k anthropic and not live",
      "rc": 0,
      "seconds": 8.35,
      "output_tail": "........................................................................ [ 16%]\n........................................................................ [ 33%]\n........................................................................ [ 49%]\n........................................................................ [ 66%]\n........................................................................ [ 83%]\n........................................................................ [ 99%]\n.                                                                        [100%]\n433 passed, 5108 deselected in 7.56s\n"
    },
    {
      "cmd": "python scripts/moa_ab.py --out /tmp/moa-advisor-matrix.json",
      "rc": 0,
      "seconds": 0.06,
      "output_tail": "{\n  \"case_count\": 3,\n  \"variants\": [\n    \"per_iteration\",\n    \"user_turn\",\n    \"on_demand\",\n    \"native_on_demand\"\n  ],\n  \"run_count\": 12,\n  \"out\": \"/tmp/moa-advisor-matrix.json\"\n}\n"
    },
    {
      "cmd": "pytest tests/ -q -k conversation",
      "rc": 0,
      "seconds": 49.28,
      "output_tail": "test_background_review_list_shapes.py)\n    class TestRunner:\n\ntests/test_wheel_locales_e2e.py:37\n  /Users/saksham/OpenComputerV2/wt-adv-integration/tests/test_wheel_locales_e2e.py:37: PytestUnknownMarkWarning: Unknown pytest.mark.timeout - is this a typo?  You can register custom marks to avoid this warning - for details, see https://docs.pytest.org/en/stable/how-to/mark.html\n    @pytest.mark.timeout(300)  # overrides the global --timeout=30; cold-CI wheel build + venv + pip can exceed it\n\ntests/test_wheel_locales_e2e.py:95\n  /Users/saksham/OpenComputerV2/wt-adv-integration/tests/test_wheel_locales_e2e.py:95: PytestUnknownMarkWarning: Unknown pytest.mark.timeout - is this a typo?  You can register custom marks to avoid this warning - for details, see https://docs.pytest.org/en/stable/how-to/mark.html\n    @pytest.mark.timeout(300)  # overrides the global --timeout=30; cold-CI sdist build can exceed it\n\ntests/tools/test_file_sync_perf.py:82\n  /Users/saksham/OpenComputerV2/wt-adv-integration/tests/tools/test_file_sync_perf.py:82: PytestUnknownMarkWarning: Unknown pytest.mark.ssh - is this a typo?  You can register custom marks to avoid this warning - for details, see https://docs.pytest.org/en/stable/how-to/mark.html\n    @pytest.mark.ssh\n\ntests/tools/test_mcp_parked_self_probe.py:15\n  /Users/saksham/OpenComputerV2/wt-adv-integration/tests/tools/test_mcp_parked_self_probe.py:15: PytestUnknownMarkWarning: Unknown pytest.mark.no_isolate - is this a typo?  You can register custom marks to avoid this warning - for details, see https://docs.pytest.org/en/stable/how-to/mark.html\n    @pytest.mark.no_isolate\n\ntests/tools/test_mcp_reconnect_retry_reset.py:12\n  /Users/saksham/OpenComputerV2/wt-adv-integration/tests/tools/test_mcp_reconnect_retry_reset.py:12: PytestUnknownMarkWarning: Unknown pytest.mark.no_isolate - is this a typo?  You can register custom marks to avoid this warning - for details, see https://docs.pytest.org/en/stable/how-to/mark.html\n    @pytest.mark.no_isolate\n\ntests/tools/test_mcp_reconnect_retry_reset.py:130\n  /Users/saksham/OpenComputerV2/wt-adv-integration/tests/tools/test_mcp_reconnect_retry_reset.py:130: PytestUnknownMarkWarning: Unknown pytest.mark.no_isolate - is this a typo?  You can register custom marks to avoid this warning - for details, see https://docs.pytest.org/en/stable/how-to/mark.html\n    @pytest.mark.no_isolate\n\ntests/tools/test_mcp_register_wakes_stale.py:13\n  /Users/saksham/OpenComputerV2/wt-adv-integration/tests/tools/test_mcp_register_wakes_stale.py:13: PytestUnknownMarkWarning: Unknown pytest.mark.no_isolate - is this a typo?  You can register custom marks to avoid this warning - for details, see https://docs.pytest.org/en/stable/how-to/mark.html\n    @pytest.mark.no_isolate\n\ntests/gateway/test_api_server.py::TestChatCompletionsEndpoint::test_conversation_history_passed\ntests/gateway/test_api_server.py::TestChatCompletionsEndpoint::test_different_conversations_get_different_session_ids\ntests/gateway/test_api_server.py::TestConversationParameter::test_conversation_creates_new\ntests/gateway/test_api_server.py::TestConversationParameter::test_conversation_chains_automatically\ntests/gateway/test_api_server.py::TestConversationParameter::test_conversation_and_previous_response_id_conflict\ntests/gateway/test_api_server.py::TestConversationParameter::test_separate_conversations_are_isolated\ntests/gateway/test_api_server.py::TestConversationParameter::test_conversation_store_false_no_mapping\ntests/gateway/test_api_server.py::TestConversationParameter::test_conversation_reuse_after_eviction_no_404\n  /Users/saksham/OpenComputerV2/wt-adv-integration/tests/gateway/test_api_server.py:699: NotAppKeyWarning: It is recommended to use web.AppKey instances for keys.\n  https://docs.aiohttp.org/en/stable/web_advanced.html#application-s-config\n    app[\"api_server_adapter\"] = adapter\n\n-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html\n167 passed, 5 skipped, 42074 deselected, 17 warnings in 45.19s\n"
    }
  ]
}
```
