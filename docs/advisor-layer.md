# Advisor Layer v2

The advisor layer deepens the existing Mixture-of-Agents runtime without
changing existing defaults. Existing presets continue to use automatic
reference fan-out unless they explicitly opt into the new modes.

## Configuration

Advisor v2 lives under `moa.presets.<name>` in `config.yaml`.

Important keys:

- `fanout`: `per_iteration`, `user_turn`, or `on_demand`.
- `nudge_turn`: in `on_demand`, append a one-time reminder before this model
  iteration if the executor has not consulted advisors yet.
- `max_consults_per_turn` and `max_consults_per_session`: client-side caps for
  `consult_advisor`.
- `advisor_brevity_hint`: appended only to the advisory view's synthetic final
  user instruction.
- `truncation_marker`: when true, capped reference outputs that stop because of
  `length` or `max_tokens` receive an explicit marker.
- `native_advisor`: optional Anthropic server-side advisor-tool config.

Example:

```yaml
moa:
  default_preset: review
  presets:
    review:
      fanout: on_demand
      nudge_turn: 2
      max_consults_per_turn: 3
      max_consults_per_session: 8
      advisor_brevity_hint: "Be concise and focus on actionable risk."
      truncation_marker: true
      reference_models:
        - provider: openai-codex
          model: gpt-5.5
      aggregator:
        provider: anthropic
        model: claude-sonnet-4-6
      native_advisor:
        enabled: true
        model: claude-opus-4-8
        max_tokens: 2048
        max_uses: 3
        caching:
          ttl: 5m
```

## Automatic Cadences

`per_iteration` and `user_turn` preserve the existing MoA model:

- `per_iteration`: references rerun whenever the advisory view changes.
- `user_turn`: references run once for the user turn and are reused across tool
  iterations.

Reference failures remain labelled notes, not fatal errors. Reference token
usage and cost continue to be accounted at each advisor model's own provider
and model rate.

## On-Demand Client Consults

`fanout: on_demand` skips automatic reference fan-out. Instead, the MoA facade
adds an internal virtual tool named `consult_advisor` to the acting aggregator's
tool schema.

The virtual tool is not registered as a global Hermes/core tool. The main loop
only accepts it when the active client advertises it, and `tool_executor.py`
intercepts it before ordinary tool dispatch. The tool result is a normal
tool-result message containing reference guidance.

The advisory transcript still strips system prompt text, flattens assistant
tool calls, folds tool results into assistant text, emits no tool-role messages
or `tool_calls`, and ends on a user turn.

## Native Anthropic Advisor

When `native_advisor.enabled: true`, the persistent MoA aggregator call passes
the config through `call_llm`. The request is shaped only if the resolved route
is native Anthropic Messages (`provider: anthropic` or `api.anthropic.com`).
OpenRouter and other Anthropic-compatible gateways are left untouched.

The native helper adds:

- tool type `advisor_20260301` with name `advisor`.
- beta header `advisor-tool-2026-03-01`.
- local executor/advisor compatibility validation.
- `max_tokens` clamping to the documented minimum of 1024.
- optional advisor-side prompt caching payload.

The one-shot `/moa` synthesis helper is intentionally unchanged in this pass.

## Harness

Build the offline A/B matrix:

```bash
python scripts/moa_ab.py --out /tmp/moa-advisor-matrix.json
```

Variants:

- `per_iteration`
- `user_turn`
- `on_demand`
- `native_on_demand`

The harness validates cases and emits config overlays. It does not execute live
model calls or spend tokens.

Run the bounded completion verifier:

```bash
PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 python scripts/advisor_completion_loop.py --once
```

The loop records command results in `advisor_completion_loop/STATE.md`. Success
requires targeted advisor suites, the real agent-loop `consult_advisor` smoke,
the offline A/B matrix, and the broad local `pytest tests/ -q -k "conversation"`
verifier to pass.
