# WS-1 Spec

## End State
The MoA preset schema accepts Advisor Layer v2 config keys while preserving
current behavior for existing presets and legacy flat config.

## Tasks
1. Extend `hermes_cli/config.py` default MoA preset with the new keys and
   comments from the handoff.
2. Extend `hermes_cli/moa_config.py` normalization to include:
   `fanout: on_demand`, `nudge_turn`, `max_consults_per_turn`,
   `max_consults_per_session`, `advisor_brevity_hint`, `truncation_marker`,
   and `native_advisor`.
3. Validate without crashing turns:
   unknown `fanout` warns and falls back to `per_iteration`;
   `native_advisor.max_tokens < 1024` clamps to `1024` with a warning;
   `nudge_turn` and consult caps normalize but log debug when fanout is not
   `on_demand`.
4. Preserve flattened compatibility keys for dashboard/desktop callers.
5. Append focused config tests without weakening existing tests.

## Acceptance
`uv run pytest tests/hermes_cli/test_moa_config.py -q`
`uv run pytest tests/run_agent/test_moa_loop_mode.py -q`

## Out Of Scope
Runtime behavior in `agent/*`; on-demand execution; native advisor request
wiring; A/B harness; docs.
