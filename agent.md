# Agent Workflow

This project uses Hermes as the orchestrator and Linear as the visible engineering memory.

## Source Of Truth

Linear is the human-visible source of truth for goals, issues, status, blockers, acceptance criteria, and final verification.

Hermes Kanban is still the dispatcher queue. Create Kanban cards from Linear issues and include the Linear issue id or URL in every Kanban card body.

Do not start execution from memory alone. Read the current Linear issue, linked handoffs, AGENTS.md, and repo-specific docs first.

## Work Loop

1. Move one Linear issue to In Progress.
2. Comment the plan, worker/profile, model, repo path, and expected output.
3. Create or update the mirrored Hermes Kanban card.
4. Spawn the right worker: Hermes for orchestration, Claude Code for planning/architecture, Codex for implementation, OpenClaw where requested, or `swe-oc` for external SWE work.
5. Update Linear before and after worker handoffs.
6. Run or record verification.
7. Move the issue Done only after acceptance criteria and verification evidence are complete.

Blocked work stays visible in Linear with the exact blocker, owner, and next unblock action.

## Model Policy

Default Hermes and ordinary Claude Code agents use `claude-sonnet-5`.

Cron and monitor jobs use `claude-haiku-4-5`.

`swe-oc` and `swe-oc-ops` use `claude-opus-4-8` with `agent.reasoning_effort: xhigh`.

Codex execution uses `gpt-5.5-xhigh` through the OpenAI/Codex path. Keep the `-xhigh` suffix when routing through `oc-router` so it becomes upstream `reasoning.effort=xhigh`.

## Safety

Do not commit secrets or `.env` files.

Do not provision VMs, deploy production, run schema migrations, force-push, or spend money without explicit human approval.

Deployment is a separate human approval gate. Deploy gate issues and mirrored Kanban cards remain unassigned to bots unless the human explicitly approves the action.
