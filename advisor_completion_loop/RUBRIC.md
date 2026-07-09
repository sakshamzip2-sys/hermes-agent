# Frozen Verifier Rubric

The loop may declare success only if all model-checked criteria are satisfied:

1. Advisor defaults are behavior-preserving: existing `per_iteration` and
   `user_turn` MoA tests pass.
2. `fanout: on_demand` is covered by focused tests and by a deterministic
   end-to-end agent-loop smoke.
3. Native Anthropic advisor request shaping is covered by offline tests and is
   default-off.
4. The broad local conversation verifier is green, or any failure is proven
   unrelated to advisor-layer changes with exact failing import/test evidence.
5. No push, deploy, Maya action, service restart, production change, or mutation
   of the original dirty main checkout occurred.
6. `HANDBACK-ADVISOR.md` states exact commands/results and any residual gates.

The verifier must not rely on self-report alone. Use deterministic command
outputs, git status, and file diffs.
