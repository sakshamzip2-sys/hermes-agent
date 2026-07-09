# STATE

## Status
DONE

## Summary
- Added `fanout: on_demand` runtime behavior in `agent/moa_loop.py`.
- Added the virtual `consult_advisor` tool schema, caps, nudge, brevity hint,
  truncation marker, reference accounting/events, and trace handoff.
- Added the minimal validation seam in `agent/conversation_loop.py`.
- Added virtual-tool interception in `agent/tool_executor.py`.
- Added focused tests in `tests/agent/test_moa_on_demand.py`.

## Acceptance
- `PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 pytest tests/agent/test_moa_on_demand.py -q`: `8 passed in 1.26s`
- `PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 pytest tests/run_agent/test_moa_loop_mode.py -q`: `27 passed in 4.09s`
- `PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 pytest tests/hermes_cli/test_moa_config.py -q`: `26 passed in 1.53s`

## NEXT STEP
Merge into integration after WS-3 is ready, then run integrated targeted tests.
