# Maya Linear Pipeline Loop

This loop proves the visible production orchestration path on Maya.

Linear is the source of truth for the run. Hermes Kanban stays in the codebase, but this loop must not dispatch work through Kanban.

Required stage chain:

1. Claude Code plans from a Linear issue.
2. Hermes orchestrates from that plan and Linear issue.
3. Codex executes from the Hermes handoff using `gpt-5.5` with `model_reasoning_effort=xhigh`.
4. Claude Code tests/verifies the Codex result.
5. Maya production gateway is promoted through a bounded restart smoke.
6. A monitor probe writes feedback to Linear.
7. The Maya VNC browser starts on the Linear active board for human visibility.

Every spawned Codex session must be monitored until terminal status. Capture the session id, final message, stage outcome, and blocker if any; write that evidence to Linear before the parent run can pass.

Model policy:

- Default Hermes and ordinary Claude Code: `claude-sonnet-5`.
- Cron and monitor jobs: `claude-haiku-4-5`.
- `swe-oc` and `swe-oc-ops`: `claude-opus-4-8` with `agent.reasoning_effort: xhigh`.
- Codex execution: `gpt-5.5` with `model_reasoning_effort=xhigh`.

Safety:

- Do not print secrets.
- Do not create or update Kanban cards.
- Keep every blocker visible in Linear with the exact next unblock action.
