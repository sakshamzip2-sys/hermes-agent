# GOAL

WS-2 lands default-off on-demand client-side advisor consults without changing
existing MoA cadences.

## ACCEPTANCE
`uv run pytest tests/agent/test_moa_on_demand.py -q`
`uv run pytest tests/run_agent/test_moa_loop_mode.py -q`
`uv run pytest tests/hermes_cli/test_moa_config.py -q`

## MAX TURNS
25

## OUT OF SCOPE
Native Anthropic advisor path; default preset cadence/model changes; docs/harness.
