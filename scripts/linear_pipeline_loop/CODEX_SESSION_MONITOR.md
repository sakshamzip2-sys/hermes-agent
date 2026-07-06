# Codex Session Monitor

This loop must monitor every Codex child session it spawns until terminal status.

Required evidence per Codex session:

- session or thread id
- parent Linear issue id and URL
- prompt role
- model and reasoning effort
- terminal status
- final message or output artifact
- blocker and next action when blocked

Current task worker sessions monitored:

| Role | Thread id | Terminal status | Result used |
|------|-----------|-----------------|-------------|
| Planner/orchestrator verifier | `019f37c7-e05d-7450-8ae2-8bb6de16c10b` | completed | Flagged false-positive risk in the previous Linear swarm proof. |
| Executor/tester verifier | `019f37c7-e1ea-7433-b587-ccb553501769` | completed | Required parsed stage results, bounded Codex/Claude invocations, and no semantic pass on blocked workers. |
| Production/monitor verifier | `019f37c7-e31c-7223-beee-47406a5eafa2` | completed | Defined safe Maya service, credential membrane, promotion, and monitor gates. |
