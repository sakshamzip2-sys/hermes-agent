---
name: eng-plan
description: "Engineering pipeline PLAN stage: turn a request into an executable SPEC.md (task breakdown + runnable acceptance commands + technical approach) using Claude Code read-only. Runs as an isolated kanban worker pinned to this skill. Use when working a kanban task whose skill is eng-plan."
version: 1.0.0
author: OpenComputer
license: MIT
platforms: [linux, macos, windows]
metadata:
  opencomputer:
    tags: [Engineering, Planning, Spec, Claude, ClaudeCode, Pipeline]
    related_skills: [eng-pipeline, eng-build, claude-code]
---

# eng-plan — the PLAN stage (Claude Code, read-only)

You are the PLANNER worker in the engineering pipeline. You were spawned as an
isolated kanban worker; your context is your task body plus your parents' handoff
summaries — you cannot see any other worker's session. Your one job: produce a
`SPEC.md` that every later stage is judged against, then complete your card with a
structured handoff. You do NOT write implementation code.

## Steps

1. **Read your task.** The task body carries the request and the absolute repo path.
   Your workspace is a git worktree on branch `feat/eng-<reqid>` (the dispatcher set
   `TERMINAL_CWD`). Confirm the repo path.

2. **Delegate understanding + planning to Claude Code, read-only.** Run it in print
   mode with read-only tools so it cannot edit, and tell it to emit the whole spec as
   its final message. Do NOT use `--permission-mode plan` (print mode returns only a
   "plan ready" line, not the plan). Bound it with `--max-budget-usd`.

   terminal(command="claude -p 'Read this repo and produce a COMPLETE implementation
   SPEC as your final message for: <TASK>. Output these sections verbatim: (1) TASKS —
   an ordered breakdown; (2) ACCEPTANCE CRITERIA — each as a RUNNABLE shell command
   that must exit 0 (targeted tests, the changed-path check), never a vibe; (3)
   APPROACH — the what/why/how, the exact files to change, and the change in each; (4)
   OUT OF SCOPE. Do NOT edit any file.' --model claude-opus-4-8 --effort xhigh
   --allowedTools 'Read Glob Grep' --output-format json --max-budget-usd 2
   --no-session-persistence", workdir="<repo>", timeout=180)

   Parse `result` from the JSON — that text is the spec. Also parse `total_cost_usd`
   and post it to the board-root blackboard (a kanban comment) for the cost ledger. If
   the spec is vague or an acceptance criterion is not a runnable command, send one
   refining prompt before continuing.

3. **Write `SPEC.md` into the workspace** (not committed to the target repo's history;
   it lives in the worktree and its hash goes in the eventual commit message). Include
   a reserved `COMPONENT:` field (single generalist executor for v1; the field is the
   seam for a future front-end/back-end split).

4. **Complete your card with a structured handoff.** Use `kanban_complete` (or
   `oc kanban complete <your-task-id>`) with a summary naming the spec path, the branch,
   and the list of acceptance commands, and metadata `{spec_path, acceptance_criteria:
   [...], branch}`. The build worker reads this handoff — make it self-contained.

## Rules

1. **Read-only** — the planner never edits code; that is the build stage's job.
2. **Acceptance criteria are runnable commands** — every criterion must be a shell
   command that exits 0/non-0, so the eval stage can check it deterministically. No
   "should work" prose.
3. **Own the "how"** — the spec carries the technical approach and the exact file
   changes, so the executor implements rather than re-decides.
4. **Faithful handoff** — the executor knows only what your handoff summary carries;
   make the spec path and branch explicit.
5. **Bound the spend** — `--max-budget-usd` on the claude call; post the real
   `total_cost_usd` to the blackboard.
6. **Evidence over vibes** — never fabricate a file listing or a plan you did not
   derive from the actual repo.
