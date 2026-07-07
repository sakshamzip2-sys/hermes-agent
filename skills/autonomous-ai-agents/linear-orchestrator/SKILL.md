---
name: linear-orchestrator
description: "Run Hermes engineering work visibly through Linear."
version: 1.0.0
author: OpenComputer
license: MIT
platforms: [linux, macos, windows]
metadata:
  opencomputer:
    tags: [Linear, Hermes, Claude-Code, Codex, Orchestration]
    related_skills: [opencomputer-agent, claude-code, codex]
---

# Linear Orchestrator

Use this skill when Hermes is acting as the engineering orchestrator and Linear is the execution queue that humans inspect.

Hermes still owns planning, handoff, and agent spawning. Linear owns durable work state, worker ownership, blockers, and verification evidence. Hermes Kanban is legacy state for Linear-primary workflow, so do not create new Kanban execution cards as the dispatch artifact there. For Hermes Kanban mirror mode, Kanban may remain the agent execution queue while `scripts/linear_kanban_bridge/run_maya_linear_kanban_bridge.sh` mirrors the same state into Linear for human visibility.

## Required Setup

On the orchestrator host:

```bash
export HERMES_HOME_MODE=0710
oc mcp install linear
oc mcp login linear
systemctl restart hermes-gateway
```

The Linear MCP tools are exposed through the normal MCP tool namespace after reload, usually with names prefixed by `mcp_linear_`. If those tools are missing, stop and report that Linear OAuth or MCP loading is incomplete instead of pretending the issue was updated. This workflow uses `mcp_linear_*` only; raw Linear GraphQL and copied API tokens are not valid proof paths.

## Operating Contract

Before starting work, read the Linear project and issue for the current goal. If no issue exists, create one from the seed plan in `docs/linear/hermes-linear-orchestrator-seed.md`.

Move exactly one execution issue to In Progress before spawning Claude Code, Codex, OpenClaw, or another Hermes worker. Add a short Linear comment naming the spawned worker, profile, model, repo path, and expected output.

Pass the Linear issue identifier and URL directly to the spawned worker. Do not create a Hermes Kanban card as the dispatch artifact. If old Kanban state exists, read it only to migrate or reconcile status back into Linear.

When a worker reports progress, update Linear. When a worker is blocked, move the Linear issue to Blocked or add a blocking comment with the exact external dependency.

Do not mark an issue Done until the acceptance criteria are verified and the code/tests/docs named in the issue are complete. Add the verification commands or manual evidence in a final Linear comment.

Human deployment approval is always a separate gate. Keep deploy gate issues unassigned to bot workers unless the human explicitly approves production action.

## Model Policy

Hermes default planning and ordinary Claude Code agents use `claude-sonnet-5`.

Cron and production monitor jobs use `claude-haiku-4-5`.

External SWE execution profiles `swe-oc` and `swe-oc-ops` use `claude-opus-4-8` with `agent.reasoning_effort: xhigh`.

Codex executor work uses the OpenAI/Codex path with `gpt-5.5-xhigh`. In `oc-router` OpenAI Messages dispatch, keep the `-xhigh` suffix so the router can send upstream `model=gpt-5.5` and `reasoning.effort=xhigh`.

## Agent Handoff Loop

Planning issue:

1. Hermes reads the Linear issue, linked docs, AGENTS.md, and any referenced handoff.
2. Hermes posts a plan comment and selects the worker/profile from the Linear issue.
3. Hermes spawns Claude Code for planning or architecture only when the issue asks for it.

Execution issue:

1. Hermes assigns/spawns Codex or `swe-oc` only after the Linear issue is In Progress.
2. The worker gets the Linear issue URL, repo path, model policy, and verification commands.
3. The worker reports results back to Hermes, not directly to production.

Review and test issue:

1. Hermes spawns a separate reviewer from the worker that produced the change.
2. Review findings are commented on Linear with file paths, commands, and any residual risk.
3. The issue moves Done only after review and verification comments exist.

Monitor issue:

1. Cron monitors run on Haiku.
2. A monitor failure creates or updates a Linear issue before spawning implementation.
3. Hermes links the production signal, root-cause note, and follow-up worker output in Linear.

## Maya Verification Loop

Maya is the production verification target. A local Mac Linear login does not prove Hermes can use Linear on Maya.

Use this deterministic loop before claiming migration progress:

```bash
scripts/linear_migration_loop/run_maya_linear_loop.sh
```

The loop must write evidence under `scripts/linear_migration_loop/runs/`, update `STATE.md`, and either pass or write `BLOCKED.md` with one of the accepted blockers.

## Current Goal Seed

If Linear is empty for this migration, create the projects and issues from:

```text
docs/linear/hermes-linear-orchestrator-seed.md
```

Then start with the issue named `Authenticate Hermes Linear MCP on Maya`.
