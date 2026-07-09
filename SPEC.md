# WS-3 Spec

## End State
The repo has a default-off native Anthropic advisor helper module and request
shaping seam for compatible native Anthropic executor/advisor pairs.

## Tasks
1. Add `agent/advisor_native.py` with pair validation, tool builder,
   content-block normalization, usage iteration extraction, and history
   stripping helpers.
2. Add tests in `tests/agent/test_advisor_native.py` for helper behavior and
   malformed/opaque data handling.
3. Wire only a minimal flag-gated request-shaping seam if it can be done
   without changing default payloads.

## Acceptance
`uv run pytest tests/agent/test_advisor_native.py -q`
`uv run pytest tests/ -q -k "conversation"`

## Out Of Scope
Enabling native advisor by default; OpenRouter/Bedrock support; streaming beyond
pass-through docs; client-side on-demand MoA.
