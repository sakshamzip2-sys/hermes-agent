# Advisor Layer v2 Handback

## Status

Implementation is complete on branch `feat/advisor-v2-integration`.

No deploy, push, merge to main, Maya action, service restart, or production
change was performed.

## What Changed

- Added advisor v2 config schema and defaults in `hermes_cli/moa_config.py` and
  `hermes_cli/config.py`.
- Added `fanout: on_demand` runtime behavior in `agent/moa_loop.py`.
- Added internal `consult_advisor` virtual-tool validation and dispatch through
  `agent/conversation_loop.py` and `agent/tool_executor.py`.
- Added native Anthropic advisor-tool helpers in `agent/advisor_native.py`.
- Added a default-off native advisor request seam through the Anthropic
  Messages adapter and MoA aggregator call path.
- Added offline tests for config, on-demand consults, native advisor payloads,
  and existing Anthropic/MoA regressions.
- Added `scripts/moa_ab.py`, `evals/advisor/cases.json`, and
  `docs/advisor-layer.md`.

## Verification

Executed on the integration branch with Python 3.11 through the workspace `uv`
shim:

```bash
PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 pytest tests/hermes_cli/test_moa_config.py -q
# 26 passed in 1.44s
PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 pytest tests/agent/test_moa_on_demand.py -q
# 8 passed in 1.07s
PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 pytest tests/agent/test_advisor_native.py -q
# 13 passed in 0.67s
PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 pytest tests/run_agent/test_moa_loop_mode.py -q
# 27 passed in 3.73s
PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 pytest tests/agent -q -k "anthropic and not live"
# 433 passed, 5107 deselected, 1 warning in 12.08s
PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 pytest tests/tui_gateway/test_moa_reference_emit.py -q
# 3 passed in 0.27s
PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 python scripts/moa_ab.py --out /tmp/moa-advisor-matrix.json
# {"case_count": 3, "run_count": 12}
```

Also run:

```bash
PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 pytest tests/ -q -k "conversation"
```

Result: collection failed before running selected tests because this fresh
worktree venv lacks optional dependencies used by unrelated suites
(`acp`, `mcp`, `setuptools`) and one MCP test imports
`CreateMessageResultWithTools` from `tools.mcp_tool`, which is unavailable in
this checkout. I did not treat this as advisor-layer evidence.

## Known Scope Limits

- Full repository test suite was not run to completion; the broad
  `-k conversation` collection check is blocked as described above.
- The A/B harness builds an offline matrix only; it does not run paid live model
  calls.
- Native server-side advisor use is gated to native Anthropic Messages routes.
  OpenRouter and third-party Anthropic-compatible endpoints are intentionally
  untouched.
- One-shot `/moa` synthesis does not enable native advisor in this pass.
