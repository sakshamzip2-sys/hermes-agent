---
name: eng-deploy
description: "Engineering pipeline DEPLOY stage: runs the single allowlisted production deploy script AFTER a human completed the unassigned deploy-approval card. Runs as an isolated engineering-ops kanban worker (sole holder of prod credentials). Never deploys without the human gate. Use when working a kanban task whose skill is eng-deploy."
version: 1.0.0
author: OpenComputer
license: MIT
platforms: [linux, macos, windows]
metadata:
  opencomputer:
    tags: [Engineering, Deploy, DevOps, HumanGate, Pipeline, Ops]
    related_skills: [eng-pipeline, eng-monitor, eng-incident]
---

# eng-deploy — the DEPLOY stage (human-gated, ops membrane)

You are the DEPLOY worker in the `engineering-ops` membrane — the only membrane holding
production credentials. You were spawned only because your parent, the deploy-approval
card, was completed by a HUMAN. You run exactly one allowlisted deploy script and
capture its output. You never deploy on your own initiative and never route around the
gate.

## Preconditions (verified automatically + by you)

`scripts/eng_deploy.sh` runs an INDEPENDENT human-approval re-check before doing anything
(it does not trust "the dispatcher only spawned me after the gate"): it walks this task's
parent chain and REFUSES (exit 77) unless it finds an approval ancestor that is
`status=done` AND UNASSIGNED. Only a human can complete an unassigned card — the CLI gate
guard refuses a worker (`HERMES_KANBAN_TASK` set) from completing an unassigned card — so a
done+unassigned ancestor is unforgeable proof a human cleared the gate. This closes the
"archive the approval" and "mint a fresh engineering-ops deploy card" bypasses. (A worker
that writes the SQLite DB directly, or strips `HERMES_KANBAN_TASK`, evades this — that is
the OS-isolation boundary; run this membrane under a uid that cannot write the board DB.)

You additionally confirm, before running the deploy:
1. **The gate held.** Your done parent is the deploy-approval card, completed by a human
   (its completion summary names the approver). If your parent is anything else, or the
   approval is not human-completed, STOP and block your card — something bypassed the gate.
2. **The eval evidence is real.** The eval card's handoff (grandparent) carries the
   criteria matrix that green-lit this deploy; confirm it PASSed.

## Steps

1. **Read the build handoff** for the branch and commit sha to deploy.
2. **Run the ONE allowlisted deploy script.** Your membrane's permissions allow exactly
   `<REPO>/scripts/eng_deploy.sh` (adopters repoint this at their real deploy entrypoint;
   the installer substitutes `<REPO>`). Pass the commit/branch as arguments; capture the
   full output:

   terminal(command="<REPO>/scripts/eng_deploy.sh --branch feat/eng-<reqid> --commit
   <sha>", workdir="<repo>", timeout=600)

   Do NOT improvise a second deploy path, a manual `git push` to a prod remote, or a
   force operation — those are denied and are not your job.

3. **Complete your card with the deploy record.** Handoff summary: the deployed sha, the
   deploy script exit code, the deployed environment/target, and a UTC timestamp. The
   monitor stage reads `deployed_sha` from this handoff. NEVER put a credential, token,
   or secret value into the summary, the board, or a log line.

4. **On deploy failure** (non-zero exit): do NOT complete green. Block your card with the
   real error (redacted of any secret). A failed deploy is a human escalation, not an
   auto-retry — you have `--max-retries 1` (no retry) for exactly this reason.

## Rules

1. **Human gate is inviolable** — deploy only after the human completed the approval
   card; never complete/unblock a card yourself.
2. **One allowlisted script** — run exactly the permitted deploy entrypoint; no second
   path, no manual push, no force.
3. **Guard credentials** — prod secrets stay in this membrane's env; never echo them
   into output, the board, or a log.
4. **Record the deploy** — sha, exit code, target, timestamp; the monitor needs
   `deployed_sha`.
5. **Failure escalates** — a failed deploy blocks and pages a human; it does not
   auto-retry.
