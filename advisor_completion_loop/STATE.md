# Advisor Completion Loop State

## Objective
Close the remaining honesty gaps for Advisor Layer v2 until the local
integration branch is truly release-ready, excluding production-impacting
actions.

## End State
- Targeted advisor/MoA tests pass.
- Broad local conversation verifier either passes or is blocked only by a
  documented, unrelated pre-existing issue with exact evidence.
- A deterministic end-to-end on-demand consult smoke proves the real agent loop
  can call `consult_advisor`, receive advisor guidance as a tool result, and
  continue to a final answer.
- Docs and handback record exact commands, results, and remaining gates.

## Scope
In bounds:
- `/Users/saksham/OpenComputerV2/wt-adv-integration`.
- Advisor-layer code, tests, docs, harness, and low-risk local test-environment
  fixes needed to verify the branch.

Out of bounds:
- Pushes, deploys, Maya, service restarts, schema migrations, VM provisioning,
  production changes, or edits to `/Users/saksham/OpenComputerV2/OpenComputerV2`
  pre-existing dirty files.

## Metrics
- `targeted_pass`: unknown
- `conversation_pass`: unknown
- `e2e_smoke_pass`: unknown
- `blocked_reason`: none
- `stall_key`: initial
- `unchanged_iterations`: 0
- `iteration`: 0

## Last Iteration
Not run yet.
