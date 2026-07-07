# Maya Linear Pipeline Loop

This loop proves the visible production orchestration path on Maya.

Hermes Kanban is the execution source of truth for workers. Linear is the human-visible mirror for the run, and every mirrored issue must carry the matching Kanban task marker.

Required stage chain:

1. Claude Code plans from the Kanban task and linked Linear issue.
2. Hermes orchestrates from that plan, the Kanban task, and the Linear mirror.
3. Codex executes from the Hermes handoff using `gpt-5.5` with `model_reasoning_effort=xhigh`.
4. Claude Code tests/verifies the Codex result.
5. Maya production gateway is promoted only through a human-approved deploy gate. Codex may execute the approved deploy or rollback playbook as the bounded operator; it does not approve the deploy.
6. Deterministic monitor probes write feedback to Linear. Codex is not a long-lived monitor; Codex may be spawned from an alert issue for bounded remediation or rollback.
7. The Maya VNC browser starts on the Linear active board for human visibility.

Every spawned Codex session must be monitored until terminal status. Capture the session id, final message, stage outcome, and blocker if any; write that evidence to Linear before the parent run can pass.

Model policy:

- Default Hermes and ordinary Claude Code: `claude-sonnet-5`.
- Cron and monitor jobs: `claude-haiku-4-5`.
- `swe-oc` and `swe-oc-ops`: `claude-opus-4-8` with `agent.reasoning_effort: xhigh`.
- Codex execution and approved deploy operation: `gpt-5.5` with `model_reasoning_effort=xhigh`.
- Always-on monitor probes: deterministic checks or `claude-haiku-4-5`, not a persistent Codex session.

Safety:

- Do not print secrets.
- Do not create unlinked Linear-only work. Keep Kanban and Linear markers paired.
- Do not let Codex approve its own deploy or act as the only production verifier.
- Do not run Codex as a constant monitor; spawn Codex only for bounded alert remediation.
- Keep every blocker visible in Linear with the exact next unblock action.
