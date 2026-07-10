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

Use this skill when Hermes is acting as the engineering orchestrator and Linear is the human-visible board for the Kanban execution queue.

Hermes still owns planning, handoff, and agent spawning. Hermes Kanban owns durable dispatch state, worker ownership, blockers, retries, and completion. Linear mirrors that state for human visibility through `scripts/linear_kanban_bridge/run_maya_linear_kanban_bridge.sh`. Do not remove or bypass Kanban for the current production workflow unless a separately approved Linear queue adapter replaces it.

## Required Setup

On the orchestrator host:

```bash
export HERMES_HOME_MODE=0710
oc mcp install linear
oc mcp login linear
systemctl restart hermes-gateway
```

The Linear MCP tools are exposed through the normal MCP tool namespace after reload, usually with names prefixed by `mcp_linear_`. If those tools are missing, stop and report that Linear OAuth or MCP loading is incomplete instead of pretending the issue was updated. This workflow uses `mcp_linear_*` only; raw Linear GraphQL and copied API tokens are not valid proof paths.

## Project Routing

The `Open Computer` Linear team has four project buckets. Route by the
repository that owns the primary code change:

| Project | Primary owner | Scope |
| --- | --- | --- |
| `Workspace` | `workspace/` | Next.js `/app`, chat/dashboard UX, React, browser/noVNC UI, and frontend deployment |
| `Open Computer` | `OpenComputerV2/` | Agent runtime, `oc` CLI, gateway, TUI/desktop, tools, skills, profiles, MCP, memory, sessions, and Maya orchestration |
| `Infrastructure` | `oc-platform/` | Service API, OC Compute, VM lifecycle, auth, billing, Supabase, Hetzner, Cloudflare, App Runner, and Razorpay |
| `OC Router` | `oc-router/` | Model/provider routing, aliases, credential pools, fallbacks, quotas, capacity, and router 400/429/503 failures |

When a path is named, its repository owner wins. Otherwise route by the
component that must change, not where the symptom appeared. For work that
requires separate changes in multiple repositories, create one issue per
repository and link them; do not duplicate the same issue across projects.
Keep the coordinating issue in the project that owns the primary
implementation. If ownership remains unclear after inspection, use `Open
Computer` and add `ownership-needs-triage`.

The Maya bridge and pipeline wrappers default to automatic routing through
`scripts/linear_project_routing.py`. Set `LINEAR_PROJECT` to one of the four
exact names only when a human intentionally overrides the classifier.

## Operating Contract

Before starting work, read the Kanban task and linked Linear issue for the current goal. If no Linear issue exists, create or mirror one from the seed plan in `docs/linear/hermes-linear-orchestrator-seed.md`.

Claim exactly one Kanban execution task before spawning Claude Code, Codex, OpenClaw, or another Hermes worker. Mirror the status to Linear and add a short Linear comment naming the spawned worker, profile, model, repo path, and expected output.

Pass the Kanban task id plus Linear issue identifier and URL directly to the spawned worker. Keep the Kanban card as the dispatch artifact and use the Linear issue as the human-readable mirror.

When a worker reports progress, update Kanban and mirror to Linear. When a worker is blocked, block the Kanban task and mirror the Linear issue state/comment with the exact external dependency.

Do not mark a Linear issue Done until the Kanban task is Done, the acceptance criteria are verified, and the code/tests/docs named in the issue are complete. Add the verification commands or manual evidence in a final Linear comment.

Human deployment approval is always a separate gate. Keep deploy gate issues unassigned to bot workers unless the human explicitly approves production action.

## Model Policy

Hermes default planning and ordinary Claude Code agents use `claude-sonnet-5`.

Cron and production monitor jobs use `claude-haiku-4-5`.

External SWE execution profiles `swe-oc` and `swe-oc-ops` use `claude-opus-4-8` with `agent.reasoning_effort: xhigh`.

Codex executor work uses the OpenAI/Codex path with `gpt-5.5-xhigh`. In `oc-router` OpenAI Messages dispatch, keep the `-xhigh` suffix so the router can send upstream `model=gpt-5.5` and `reasoning.effort=xhigh`.

## Agent Handoff Loop

Planning issue:

1. Hermes reads the Kanban task, linked Linear issue, linked docs, AGENTS.md, and any referenced handoff.
2. Hermes posts or mirrors a plan comment and selects the worker/profile from the Kanban task plus Linear issue.
3. Hermes spawns Claude Code for planning or architecture only when the issue asks for it.

Execution issue:

1. Hermes assigns/spawns Codex or `swe-oc` only after the Kanban task is claimed/running and the Linear issue is mirrored In Progress.
2. The worker gets the Kanban task id, Linear issue URL, repo path, model policy, and verification commands.
3. The worker reports results back to Hermes, not directly to production.

Review and test issue:

1. Hermes spawns a separate reviewer from the worker that produced the change.
2. Review findings are commented on Linear with file paths, commands, and any residual risk.
3. The Linear issue moves Done only after the Kanban task is Done and review plus verification comments exist.

Monitor issue:

1. Cron monitors run on Haiku.
2. A monitor failure creates or updates a Kanban incident task and mirrors it to Linear before spawning implementation.
3. Hermes links the production signal, root-cause note, and follow-up worker output in Linear.

## Maya Verification Loop

Maya is the production verification target. A local Mac Linear login does not prove Hermes can use Linear on Maya.

Use this deterministic loop before claiming migration progress:

```bash
scripts/linear_kanban_bridge/run_maya_linear_kanban_bridge.sh
```

The loop must write evidence under `scripts/linear_kanban_bridge/runs/`, update run-local state, and either pass or write a blocked evidence file with one of the accepted blockers.

## Current Goal Seed

If Linear is empty for this migration, create the projects and issues from:

```text
docs/linear/hermes-linear-orchestrator-seed.md
```

Then start with the issue named `Authenticate Hermes Linear MCP on Maya`.
