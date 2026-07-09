# STATE

## Status
DONE

## Summary
- Added `agent/advisor_native.py` for native Anthropic advisor-tool request
  shaping, pair validation, response-block normalization, billing iteration
  extraction, and advisor-history stripping.
- Added a default-off Anthropic Messages seam through
  `agent/anthropic_adapter.py`, `agent/transports/anthropic.py`, and
  `_AnthropicCompletionsAdapter` in `agent/auxiliary_client.py`.
- Passed MoA preset `native_advisor` config to the persistent MoA aggregator
  `call_llm` path. The one-shot `/moa` synthesis path is unchanged.
- Added offline tests in `tests/agent/test_advisor_native.py`.

## Acceptance
- `PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 pytest tests/agent/test_advisor_native.py -q`: `13 passed in 0.81s`
- `PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 pytest tests/run_agent/test_moa_loop_mode.py -q`: `27 passed in 3.75s`
- `PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 pytest tests/hermes_cli/test_moa_config.py -q`: `26 passed in 1.43s`
- `PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 pytest tests/agent -q -k "anthropic and not live"`: `433 passed, 5099 deselected, 1 warning in 13.37s`

## NEXT STEP
Merge into integration, then re-run targeted tests after resolving any conflict
with WS-2's MoA aggregator edits.
