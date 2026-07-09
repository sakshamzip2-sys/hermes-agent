# WS-3 Verification

## Commands
- `PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 python -m compileall agent/advisor_native.py agent/anthropic_adapter.py agent/auxiliary_client.py agent/moa_loop.py agent/transports/anthropic.py tests/agent/test_advisor_native.py`
  - Result: compiled all six files.
- `PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 pytest tests/agent/test_advisor_native.py -q`
  - Result: `13 passed in 0.81s`
- `PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 pytest tests/run_agent/test_moa_loop_mode.py -q`
  - Result: `27 passed in 3.75s`
- `PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 pytest tests/hermes_cli/test_moa_config.py -q`
  - Result: `26 passed in 1.43s`
- `PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 pytest tests/agent -q -k "anthropic and not live"`
  - Result: `433 passed, 5099 deselected, 1 warning in 13.37s`

## Notes
- Used the official Anthropic advisor-tool docs to confirm the beta header,
  tool type/name, compatibility table, `max_tokens` minimum, `max_uses`, and
  advisor-side caching payload.
- Used the worktree-local Python 3.11 venv via `/Users/saksham/.hermes/bin/uv`.
- Installed `pytest==9.0.2` and `pytest-asyncio==1.3.0` into the WS-3 worktree
  venv because the new worktree did not yet have test runner packages.
