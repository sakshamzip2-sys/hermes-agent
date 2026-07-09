# Agent Workflow

This project uses Hermes as the orchestrator, Hermes Kanban as the worker execution queue, and Linear as the human-visible engineering board.

## Source Of Truth

Hermes Kanban is the source of truth for dispatch state, worker ownership, blockers, retries, and worker completion. Linear mirrors that state so humans can inspect goals, issues, blockers, acceptance criteria, and final verification without reading the Kanban database.

Do not remove or bypass Hermes Kanban for agent execution unless a separately approved Linear queue adapter replaces it. For the current production path, keep Kanban and Linear linked: every visible Linear issue should carry the corresponding `Hermes-Kanban-Link` marker, and every worker task should know the Linear issue URL when one exists.

Do not start execution from memory alone. Read the current Kanban task, linked Linear issue, linked handoffs, AGENTS.md, and repo-specific docs first.

## Work Loop

1. Claim or create one Kanban execution task and ensure its Linear mirror exists.
2. Mirror the plan, worker/profile, model, repo path, and expected output to Linear.
3. Spawn the right worker from the Kanban task with the Linear issue URL in context: Hermes for orchestration, Claude Code for planning/architecture/security review, Codex for bounded implementation and human-approved deploy/rollback execution, OpenClaw where requested, or `engineering` for OpenComputer SWE pipeline work. Legacy `swe-oc` aliases are compatibility-only and must not be selected for new work.
4. Update Kanban first, then mirror before and after worker handoffs.
5. Run or record verification.
6. Move the Linear issue Done only after the Kanban task is Done and acceptance criteria plus verification evidence are complete.

Blocked work stays visible in both Kanban and Linear with the exact blocker, owner, and next unblock action.

## Worker Role Split

Hermes owns orchestration: reading Kanban plus Linear, sequencing worker handoffs, enforcing gates, and keeping the parent task/issue honest.

Claude Code owns judgment-heavy work: architecture, planning, threat/security review, test strategy, acceptance review, and final checks that require reasoning about whether the work should proceed.

Codex owns bounded execution: implementation slices, mechanical repo edits, terminal-heavy diagnostics, and production deploy or rollback playbook execution only after a human-approved Linear deploy gate names the exact target and command/runbook. Codex must not approve its own deploy, weaken acceptance criteria, or be the only verifier of production impact.

Constant monitoring is not a long-running Codex job. Use deterministic probes, cron/systemd timers, and cheap monitor triage for always-on checks. When a monitor opens an incident or remediation issue, Codex can be spawned as a bounded executor to gather logs, apply an approved fix, run an approved rollback, or collect evidence.

## Codex Session Routing

For every major task, start one or more brand-new Codex sessions instead of doing the entire task in the current long-running thread. Use fresh Codex worker sessions for implementation slices and a separate fresh Codex verifier session for review whenever the task changes code, production config, or orchestration behavior. Link each new Codex session from the Kanban task and mirrored Linear issue, and bring back only the summary, evidence, and blockers needed by Hermes.

Every spawned Codex session must be monitored end to end. Record its thread/session id in Kanban and Linear, poll it until it is completed or blocked, read its final answer, and post the exact status, evidence, and any blocker back to the parent task/issue. A parent task is not done while one of its Codex child sessions is still running, unread, or unlinked.

Small tactical edits, quick diagnostics, and follow-up verification can stay in the current session when creating a new Codex session would add more coordination cost than value.

## Model Policy

Default root Hermes remains `claude-sonnet-5`.

Cron and monitor jobs use `claude-haiku-4-5`.

`engineering` and `engineering-ops` use `claude-opus-4-8` with
`agent.reasoning_effort: xhigh`. Claude Code pipeline calls must pass
`--model claude-opus-4-8 --effort xhigh`.

Codex execution uses `gpt-5.5-xhigh` through the OpenAI/Codex path. Keep the
`-xhigh` suffix when routing through `oc-router` so it becomes upstream
`reasoning.effort=xhigh`.

## Safety

Do not commit secrets or `.env` files.

Do not provision VMs, deploy production, run schema migrations, force-push, or spend money without explicit human approval.

Deployment is a separate human approval gate. Deploy approval cards remain unassigned in Kanban and mirrored as unassigned Linear approval issues unless the human explicitly approves the action.

After approval, Codex may execute the deploy or rollback playbook as the bounded operator. Claude Code or the deterministic verifier must still perform independent readiness and post-deploy checks.

Maya is the production verification target. Local Linear login or local test runs do not count as proof that Hermes is executing from Kanban and mirroring to Linear on Maya.

Keep Maya's VNC browser pointed at the Linear active board for visible human supervision of the orchestrator loop. Linear must show the current root issue, worker handoffs, blockers, verification comments, and monitor feedback for production loop runs.
