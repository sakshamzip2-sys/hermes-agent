---
name: linear-orchestrator
description: "Run Hermes engineering work visibly through Linear."
version: 1.0.0
author: OpenComputer
license: MIT
platforms: [linux, macos, windows]
metadata:
  opencomputer:
    tags: [Linear, Hermes, Kanban, Claude-Code, Codex, Orchestration]
    related_skills: [opencomputer-agent, claude-code, codex]
---

# Linear Orchestrator

Use this skill when Hermes is acting as the visible engineering orchestrator and Linear is the project memory that humans inspect.

Hermes still owns planning, dispatch, handoff, and agent spawning. Linear owns the durable, human-readable record of what Hermes is doing. Hermes Kanban remains the execution queue until a dedicated Linear sync/mirror replaces it.

## Required Setup

On the orchestrator host:

```bash
export HERMES_HOME_MODE=0710
oc mcp install linear
oc mcp login linear
systemctl restart hermes-gateway
```

The Linear MCP tools are exposed through the normal MCP tool namespace after reload, usually with names prefixed by `mcp_linear_`. If those tools are missing, stop and report that Linear OAuth or MCP loading is incomplete instead of pretending the issue was updated.

## Operating Contract

Before starting work, read the Linear project and issue for the current goal. If no issue exists, create one from the seed plan in `docs/linear/hermes-linear-orchestrator-seed.md`.

Move exactly one execution issue to In Progress before spawning Claude Code, Codex, OpenClaw, or another Hermes worker. Add a short Linear comment naming the spawned worker, profile, model, repo path, and expected output.

Create Hermes Kanban cards from Linear issues, not from memory alone. Put the Linear issue identifier and URL in the Kanban card body. Keep the Linear issue as the human-visible source of status; keep Kanban as the dispatcher-visible queue.

When a worker reports progress, update Linear first, then update Kanban. When a worker is blocked, move the Linear issue to Blocked or add a blocking comment with the exact external dependency, then mark the Kanban card blocked.

Do not mark an issue Done until the acceptance criteria are verified and the code/tests/docs named in the issue are complete. Add the verification commands or manual evidence in a final Linear comment.

Human deployment approval is always a separate gate. Keep deploy gate issues unassigned to bot workers unless the human explicitly approves production action. Mirrored Kanban deploy-gate cards must also remain unassigned.

## Model Policy

Hermes default planning and ordinary Claude Code agents use `claude-sonnet-5`.

Cron and production monitor jobs use `claude-haiku-4-5`.

External SWE execution profiles `swe-oc` and `swe-oc-ops` use `claude-opus-4-8` with `agent.reasoning_effort: xhigh`.

Codex executor work uses the OpenAI/Codex path with `gpt-5.5-xhigh`. In `oc-router` OpenAI Messages dispatch, keep the `-xhigh` suffix so the router can send upstream `model=gpt-5.5` and `reasoning.effort=xhigh`.

## Agent Handoff Loop

Planning issue:

1. Hermes reads the Linear issue, linked docs, AGENTS.md, and any referenced handoff.
2. Hermes posts a plan comment and creates Kanban execution cards.
3. Hermes spawns Claude Code for planning or architecture only when the issue asks for it.

Execution issue:

1. Hermes assigns/spawns Codex or `swe-oc` only after the Linear issue is In Progress.
2. The worker gets the Linear issue URL, Kanban card id, repo path, model policy, and verification commands.
3. The worker reports results back to Hermes, not directly to production.

Review and test issue:

1. Hermes spawns a separate reviewer from the worker that produced the change.
2. Review findings are commented on Linear with file paths, commands, and any residual risk.
3. The issue moves Done only after review and verification comments exist.

Monitor issue:

1. Cron monitors run on Haiku.
2. A monitor failure creates or updates a Linear issue before spawning implementation.
3. Hermes links the production signal, root-cause note, Kanban card, and follow-up worker output in Linear.

## Current Goal Seed

If Linear is empty for this migration, create the projects and issues from:

```text
docs/linear/hermes-linear-orchestrator-seed.md
```

Then start with the issue named `Authenticate Hermes Linear MCP on Maya`.
