# Agent Workflow

This project uses Hermes as the orchestrator and Linear as the engineering source of truth.

## Source Of Truth

Linear is the source of truth for goals, issues, dispatch state, worker ownership, blockers, acceptance criteria, and final verification.

Hermes Kanban is legacy state. Do not create new Kanban execution cards for Linear-orchestrated work. If a legacy Kanban board is present, treat it as read-only migration evidence until the work has been represented in Linear.

Do not start execution from memory alone. Read the current Linear issue, linked handoffs, AGENTS.md, and repo-specific docs first.

## Work Loop

1. Move one Linear issue to In Progress.
2. Comment the plan, worker/profile, model, repo path, and expected output.
3. Spawn the right worker from the Linear issue URL: Hermes for orchestration, Claude Code for planning/architecture/security review, Codex for bounded implementation and human-approved deploy/rollback execution, OpenClaw where requested, or `swe-oc` for external SWE work.
4. Update Linear before and after worker handoffs.
5. Run or record verification.
6. Move the issue Done only after acceptance criteria and verification evidence are complete.

Blocked work stays visible in Linear with the exact blocker, owner, and next unblock action.

## Worker Role Split

Hermes owns orchestration: reading Linear, sequencing worker handoffs, enforcing gates, and keeping the parent issue honest.

Claude Code owns judgment-heavy work: architecture, planning, threat/security review, test strategy, acceptance review, and final checks that require reasoning about whether the work should proceed.

Codex owns bounded execution: implementation slices, mechanical repo edits, terminal-heavy diagnostics, and production deploy or rollback playbook execution only after a human-approved Linear deploy gate names the exact target and command/runbook. Codex must not approve its own deploy, weaken acceptance criteria, or be the only verifier of production impact.

Constant monitoring is not a long-running Codex job. Use deterministic probes, cron/systemd timers, and cheap monitor triage for always-on checks. When a monitor opens an incident or remediation issue, Codex can be spawned as a bounded executor to gather logs, apply an approved fix, run an approved rollback, or collect evidence.

## Codex Session Routing

For every major task, start one or more brand-new Codex sessions instead of doing the entire task in the current long-running thread. Use fresh Codex worker sessions for implementation slices and a separate fresh Codex verifier session for review whenever the task changes code, production config, or orchestration behavior. Link each new Codex session from the Linear issue, and bring back only the summary, evidence, and blockers needed by Hermes.

Every spawned Codex session must be monitored end to end. Record its thread/session id in Linear, poll it until it is completed or blocked, read its final answer, and post the exact status, evidence, and any blocker back to the parent Linear issue. A parent task is not done while one of its Codex child sessions is still running, unread, or unlinked.

Small tactical edits, quick diagnostics, and follow-up verification can stay in the current session when creating a new Codex session would add more coordination cost than value.

## Model Policy

Default Hermes and ordinary Claude Code agents use `claude-sonnet-5`.

Cron and monitor jobs use `claude-haiku-4-5`.

`swe-oc` and `swe-oc-ops` use `claude-opus-4-8` with `agent.reasoning_effort: xhigh`.

Codex execution uses `gpt-5.5-xhigh` through the OpenAI/Codex path. Keep the `-xhigh` suffix when routing through `oc-router` so it becomes upstream `reasoning.effort=xhigh`.

## Safety

Do not commit secrets or `.env` files.

Do not provision VMs, deploy production, run schema migrations, force-push, or spend money without explicit human approval.

Deployment is a separate human approval gate. Deploy gate issues remain unassigned to bots unless the human explicitly approves the action.

After approval, Codex may execute the deploy or rollback playbook as the bounded operator. Claude Code or the deterministic verifier must still perform independent readiness and post-deploy checks.

Maya is the production verification target. Local Linear login or local test runs do not count as proof that Hermes is executing from Linear.

Keep Maya's VNC browser pointed at the Linear active board for visible human supervision of the orchestrator loop. Linear must show the current root issue, worker handoffs, blockers, verification comments, and monitor feedback for production loop runs.
