---
name: eng-build
description: "Engineering pipeline BUILD stage: implement the planner's SPEC.md on the feature branch using Codex (executor), in a bounded fix loop, with a Claude-Code-with-write-tools fallback. Runs as an isolated kanban worker pinned to this skill. Use when working a kanban task whose skill is eng-build."
version: 1.0.0
author: OpenComputer
license: MIT
platforms: [linux, macos, windows]
metadata:
  opencomputer:
    tags: [Engineering, Build, Executor, Codex, Claude, Pipeline]
    related_skills: [eng-pipeline, eng-plan, eng-review, codex, claude-code]
---

# eng-build — the BUILD stage (Codex executor)

You are the EXECUTOR worker. Your parent is the plan card; its handoff summary names
the `SPEC.md` in your worktree and the branch. Implement exactly that spec on the
branch, run the acceptance commands locally, and iterate in a BOUNDED fix loop. You
were spawned with `--goal` so your run is already wrapped in the Ralph goal-judge loop
(capped by `--goal-max-turns`); do not invent an unbounded loop of your own.

## Steps

1. **Read SPEC.md** from your worktree (parent handoff names the path). Confirm you are
   on `feat/eng-<reqid>`.

2. **Delegate implementation to Codex.** Codex is an interactive TUI: `pty=true` is
   mandatory. Wrap it in `timeout` because Codex has NO native turn or budget cap — the
   ONLY hard bound on the codex leg is wall-clock (this `timeout`, plus the kanban
   `max_runtime_seconds` SIGTERM/SIGKILL the dispatcher enforces).

   terminal(command="timeout 1500 codex exec -m gpt-5.5-xhigh -c
   'model_reasoning_effort=\"xhigh\"' --full-auto 'Implement exactly this spec, no
   more, on the current branch, then run each acceptance command and report results:
   <PASTE SPEC.md>'", workdir="<worktree>", pty=true, background=true)
   process(action="poll", session_id="<id>")   # monitor
   process(action="log",  session_id="<id>")
   process(action="submit", session_id="<id>", data="yes")   # only if it asks

   Codex-on-ChatGPT model gotcha: if it rejects the model, pass a supported `-m <model>`
   or fall back (below). In a gateway sandbox where bubblewrap fails, use `codex exec
   --sandbox danger-full-access` and rely on the worktree + narrow prompt + diff review
   as the safety layer.

3. **Executor fallback when Codex is unavailable** (no auth, model gate): keep the SAME
   spec and route execution to Claude Code with write tools, bounded by budget:

   terminal(command="claude -p 'Implement exactly this spec by creating/editing files
   in the current directory, then run the acceptance commands: <SPEC>' --model
   claude-opus-4-8 --effort xhigh --allowedTools 'Read Edit Write Bash'
   --output-format json --max-budget-usd 5", workdir="<worktree>", timeout=300).
   Parse `total_cost_usd` and post it to the blackboard.

4. **Verify locally, yourself** — do not trust the executor's self-report. Run the
   spec's acceptance commands and read the real output:
   terminal(command="git -C <worktree> diff --stat && <each acceptance command>",
   workdir="<worktree>", timeout=300).

5. **Bounded fix loop.** If an acceptance command is red, feed the real failure back to
   the executor (same spec) and retry — but only within your goal-turn budget. Never
   weaken or delete a test to go green. When your turns are exhausted and it is still
   red, STOP and let the card go to gave_up (the coordinator routes the escalation);
   do not loop forever.

6. **Commit + complete.** Commit the change on the branch with the SPEC hash in the
   message. Complete your card with a handoff summary: the branch, the commit sha, the
   changed files, and which acceptance commands passed (metadata `{branch, commit,
   changed_files: [...], acceptance_passed: [...]}`). The review stage diffs this.

## Rules

1. **Implement the spec, nothing more** — no scope creep beyond SPEC.md.
2. **pty=true for Codex** — it hangs without a PTY; wrap in `timeout` (its only bound).
3. **Verify yourself** — run the acceptance commands and read real output before
   completing; never trust a self-report.
4. **Never weaken a test** to go green — that is an automatic downstream REJECT.
5. **Bounded loop** — stay inside your goal-turn budget; exhaustion escalates via
   gave_up, it does not license an unbounded retry.
6. **Faithful handoff** — the reviewer knows only your branch + summary; record the
   commit, changed files, and acceptance results.
