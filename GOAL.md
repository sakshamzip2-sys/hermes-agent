# GOAL

WS-1 lands the frozen Advisor Layer v2 MoA config schema with behavior-preserving
defaults and non-fatal validation.

## ACCEPTANCE
`uv run pytest tests/hermes_cli/test_moa_config.py -q`
`uv run pytest tests/run_agent/test_moa_loop_mode.py -q`

## MAX TURNS
25

## OUT OF SCOPE
Runtime behavior in `agent/*`; on-demand execution; native advisor request
wiring; A/B harness; docs.
