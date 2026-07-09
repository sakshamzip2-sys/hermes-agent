# GOAL

WS-3 lands default-off native Anthropic advisor helpers and a safe request seam.

## ACCEPTANCE
`uv run pytest tests/agent/test_advisor_native.py -q`
`uv run pytest tests/ -q -k "conversation"`

## MAX TURNS
25

## OUT OF SCOPE
Enabling native advisor by default; OpenRouter/Bedrock support; streaming beyond
pass-through docs; client-side on-demand MoA.
