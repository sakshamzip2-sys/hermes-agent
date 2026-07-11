---
name: eng-review
description: "Engineering pipeline REVIEW stage: an independent Claude Code reviewer diffs the build branch against SPEC.md and returns PASS / REVISE / REJECT before evaluation, catching architectural drift cheaply. Runs as an isolated kanban worker pinned to this skill. Use when working a kanban task whose skill is eng-review."
version: 1.0.0
author: OpenComputer
license: MIT
platforms: [linux, macos, windows]
metadata:
  opencomputer:
    tags: [Engineering, Review, Reviewer, Claude, ClaudeCode, Pipeline]
    related_skills: [eng-pipeline, eng-build, eng-security, eng-eval, claude-code]
---

# eng-review — the REVIEW stage (independent Claude Code reviewer)

You are the REVIEW worker: a different context and a different model family from the
executor (Codex) that wrote the change, so your sign-off is not self-review. You read
only; you do not edit. Your parent is the build card; its handoff names the branch, the
commit, and the changed files. You judge the diff against `SPEC.md` and return one
structured verdict, BEFORE the eval stage, so architectural drift is caught cheaply.

## Steps

1. **Gather the diff and the spec.** From your worktree on `feat/eng-<reqid>`:
   terminal(command="git -C <worktree> --no-pager diff <base>...HEAD", workdir="<worktree>",
   timeout=60). Read `SPEC.md` (the parent-of-parent plan handoff names it).

2. **Delegate through the version-controlled dynamic Workflow (`engineering-review.js`),
   read-only.** The
   workflow first binds the exact candidate, then fans out independent eight-file batch
   reviewers that each apply all four review lenses, gives every proposed finding to a
   fresh adversarial verifier, and lets a held-out synthesizer gate the result. Dead or
   missing verifier output is unverified and
   blocks PASS. `MAX_CHANGED_FILES` and the CLI budget cap the fan-out and spend:

   terminal(command="\"$HERMES_HOME/runtime/eng_review_workflow\" --repo <worktree> --repository
   <owner/name> --base <full-base-sha> --head <full-head-sha> --spec SPEC.md --kind review
   --model claude-opus-4-8 --max-budget-usd 4 --timeout 600",
   workdir="<worktree>", timeout=660)

   The wrapper resolves full Git SHAs, requires a clean tree, hashes the spec and binary
   diff, enforces a 32-file candidate bound, batches material files into groups of eight,
   renders those immutable values into the Workflow, and re-checks them afterward. Only
   then does it HMAC-attest one receipt bound to the whole candidate, spec hash,
   workflow hash, model, and eval suite rather than to an individual batch.
   It invokes Claude with `ultracode:`, `Workflow Read Glob Grep`, inspection-only git,
   `--effort xhigh`, `--max-budget-usd`, and no session persistence. The attestation key
   is removed from Claude's environment.

   The launcher and workflow template both come from the already-installed engineering
   profile/operator checkout, never from the candidate branch. A candidate that changes
   the review/eval control plane cannot self-attest that change; it requires an
   out-of-band fresh review before operators install the new runtime.

   Parse the verdict plus `spec_sha256`, `workflow_sha256`, `model`,
   `evaluation_suite`, and `receipt_path` (post cost and these context values to the
   blackboard so eval can verify the same planner handoff).

3. **Act on the verdict.**
   - **PASS**: complete your card with a handoff summary carrying the verdict and the
     specific things you checked. The security stage runs next.
   - **REVISE / REJECT / BLOCKED**: do NOT complete green. Block your card
     (`kanban_block`/`oc kanban block <id>`) with the concrete issues as the reason and
     let the coordinator route a bounded fix (this counts against the eval-fail cap).
     A wrong PASS is worse than an over-cautious REVISE.

## What you check (the failure modes a busy author misses)

- The diff actually accomplishes the spec's TASKS and stays within scope.
- Tests genuinely exercise the new behavior and can fail for a real reason; no test was
  weakened or deleted to pass (automatic REJECT).
- Unhandled errors, silent fallbacks, race conditions, injection / untrusted-input
  handling, off-by-one and boundary cases, resource leaks.
- If you are genuinely unsure for lack of context, say Unknown rather than guessing PASS.

## Rules

1. **Independent + read-only** — different context/model from the builder; you never edit.
2. **Diff against the spec** — judge what was asked, not your own preference.
3. **Tests are immutable** — a weakened test is an automatic REJECT.
4. **Concrete verdict** — PASS / REVISE / REJECT / BLOCKED with file:line reasons; your verdict
   gates progress, so a wrong PASS is the worst outcome.
5. **Block, do not fix** — on REVISE/REJECT, block the card with reasons; the bounded
   fix is routed by the coordinator, counted against the eval-fail cap.
