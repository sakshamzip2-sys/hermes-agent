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
- `max_consults_per_turn`: client-side cap for `consult_advisor`.
- `max_consults_per_session`: shared logical-session cap for client-side and
  native advisor consultations.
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

On a qualifying route, the native server tool replaces client-side reference
fan-out and the `consult_advisor` virtual tool for that preset. An unsupported
executor/advisor model pair is validated once per logical session, logged once,
and the executor proceeds without an advisor. Disabling the advisor or reaching
the session cap removes both the tool and every native advisor block from
history, as required by the Anthropic protocol.

The native helper adds:

- tool type `advisor_20260301` with name `advisor`.
- beta header `advisor-tool-2026-03-01`.
- local executor/advisor compatibility validation.
- `max_tokens` clamping to the documented minimum of 1024.
- optional advisor-side prompt caching payload.

Native `server_tool_use` and `advisor_tool_result` blocks are stored and replayed
in their original order. Plaintext and redacted results remain opaque; encrypted
content is never parsed. A `pause_turn` with a dangling advisor use is resumed
by replaying the assistant blocks with the same tool and beta headers. A mixed
turn that also calls a client tool is not auto-resumed: the normal tool result
is sent first, and the pending advisor remains enabled on the next request even
when that consultation reached the session cap.

Advisor entries in `usage.iterations` are added to reported advisor token usage
and priced at each entry's own model rate. Advisor result error codes are debug
notes and never fail the executor turn. The existing Anthropic streaming helper
continues to aggregate the SDK stream into a final message; no advisor-specific
SSE delta handling is added, and the advisor result remains one content block.

The one-shot `/moa` synthesis helper is intentionally unchanged in this pass.

## Harness

Build the offline A/B matrix:

```bash
python scripts/moa_ab.py --dry-run --out /tmp/moa-advisor-matrix.json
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
uv run --python 3.11 python scripts/advisor_completion_loop.py --once
```

The loop records command results in `advisor_completion_loop/STATE.md`. Success
requires targeted advisor suites, the real agent-loop `consult_advisor` smoke,
the offline A/B matrix, and the broad local `pytest tests/ -q -k "conversation"`
verifier to pass.
