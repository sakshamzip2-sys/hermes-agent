# Codex Task NOW-06 — Finish the Engineering Pipeline Upgrade

Model: Codex 5.6 (Sol), high reasoning effort. Paste this whole file as your task. You
implemented the prior work on branch `codex/team-brains-memory-20260713` (PR #49,
`a9f1607e`); an independent Claude audit then verified it live on Maya and found the gaps
below. You have full codebase access and history that the auditor does not, so for anything
marked "propose, don't assume", investigate and recommend rather than guessing — and never
make a destructive or irreversible change to resolve an uncertainty.

## Context: what the audit confirmed GOOD (do not redo)
The 8 stage playbooks are installed and ≤250 lines; the memory design is correct (built-in
only, `provider: ""`, repo-side `lessons/engineering-lessons.jsonl` + MEMORY.md pointer,
coordinator/postmortem write path, planner read path); `eng_lessons.py` is input-hardened and
unit-tested; `eng_deploy.sh` is hardened (`set -euo pipefail`, fixed PATH, cleared PYTHON/OpenSSL
env, `python3 -I`, symlink rejection, replay guard); no new hardcoded secrets; runtime state on
Maya matches the reports (gateway active 0.18.8, disk 68%, 3 timers active, 0 failed units).

## Goal (the destination)
Close the verified gaps below to the point where the pipeline's institutional memory is proven
to work, its clean-memory guarantee actually holds, and the remaining items are either resolved
or turned into a crisp operator decision — without a production deploy, a base-config change, or
any destructive action taken without explicit human approval.

## Shared rules (stated once)
- In-scope local work proceeds without asking: reading, searching, running tests/fixtures,
  editing the branch, committing to `codex/team-brains-memory-20260713`, opening/refreshing the
  draft PR. Everything else — restarting the live gateway, deploying, changing base
  `/root/.hermes/config.yaml`, pushing to prod, merging, branch-protection — requires an explicit
  human yes.
- Never copy a secret or untrusted text into git, logs, a report, or a stored lesson.
- After each item below, append a `BEFORE / AFTER / PROOF` section to
  `eng-pipeline-upgrade/evidence/BEFORE-AFTER.md` as it completes.
- Report nothing as done without pasted command output. If something cannot be verified or safely
  resolved, leave it and say why.
- Concurrency (our policy): parallelize only independent reads; ≤8 helper agents total counted
  transitively, ≤3 at once, depth-1 (no helper spawns a helper); every Maya command in your main
  thread.

## Work

### 1. Prove the compounding loop (the unmet acceptance test — highest priority)
The lessons store is empty (only its schema line) and no end-to-end proof exists. Unit tests are
not the acceptance test. Demonstrate the real loop and archive the evidence to
`eng-pipeline-upgrade/evidence/now06-compounding-proof/`:
- Drive the postmortem/coordinator write path so a real lesson (naming a specific file) lands in
  `lessons/engineering-lessons.jsonl` with full provenance.
- Then run a planner against a change touching that same file and paste its `PRIOR LESSONS`
  output showing the lesson surfaced; also show an unrelated file does NOT surface it.
- If a full pipeline run is required and is blocked (no deploy, no real delivery), simulate the
  write and read paths directly with the real `eng_lessons.py` and the real `eng-plan`/`eng-incident`
  skill steps, and say explicitly that it was a simulation, not a live delivery.
Success: pasted proof of write→retrieve and the negative case. If you cannot produce it, leave the
planner's lesson-read step disabled and say so — an unretrievable memory must not look shipped.

### 2. The dreaming gap (propose, don't assume — you know the code, the auditor may be wrong)
The audit observed that the engineering profile's `dreaming: enabled: false` did NOT stop the
background dream loop: the engineering per-profile dreaming DB logged a run AFTER that config's
mtime, and an earlier code reading suggested `run_dream_cycle_all_profiles` resolves the GLOBAL
`dreaming` config and ignores per-profile overrides (only the memory destination is per-profile).
The auditor is NOT certain this is still true after your changes.
Investigate from the actual code and the live dreaming DBs, then report:
- Is engineering's dreaming actually stopped now, yes or no, with evidence?
- If NO: what is the correct, minimal fix that stops dreaming (and its silent `supersede`
  rewrites) from touching the ENGINEERING pipeline's memory WITHOUT disabling or degrading the
  MAIN/personal agent's dreaming, which must keep working? If the only correct fix is in base
  `/root/.hermes/config.yaml` (e.g. `dreaming.review_mode: true`, or a scoping change), do NOT
  apply it — write the exact one-line change and its effect as an operator decision.
Do not disable the main agent's dreaming. Do not guess; recommend based on the code.

### 3. Deployment readiness (do not deploy — prepare and gate)
Nothing is live yet (gateway 0.18.8). Do not activate. Produce a short, exact activation runbook
for the operator to run when authorized: build the wheel from the approved commit, prepare via the
installed commit-bound control, sign offline, mint the short-lived approval token, stage, activate
once, capture commit-bearing health + the ledger. Confirm the current branch head is the intended
release commit. This item ends at "ready for operator authorization", not at a deploy.

### 4. Items where you know more than the auditor (include, ask, don't drop)
For each, investigate and RECOMMEND; do not make a destructive or standalone call:
- The plaintext OC-router `api_key` in the engineering profile config: propose how it should be
  handled given how the profile and gateway actually load secrets (the NOW-02 secrets work may own
  it). State the safe migration; do not rip it out if that breaks loading.
- Scope: PR #49 also contains the release-hardening library that was deferred for the early stage.
  Recommend whether to keep it in this PR, split it into its own PR, or hold it — based on review/
  merge risk. This is the operator's call; give them the tradeoff.
- The `no-mistakes` gate never ran (binary absent on the Mac; workspace not a repo). If the
  `no-mistakes` binary is available on Maya's checkout, run it there and report the outcome;
  if not, say so plainly and list which of its gates were covered by other means.

### 5. Governance (external — state, don't work around)
CI never ran (GitHub org billing blocked run 29291631466) and PR #49 is draft/unreviewed;
branch protection returns 403 (needs a paid plan or public repo). State these as operator
decisions; do not attempt to bypass them.

## Deliverable
`eng-pipeline-upgrade/evidence/now06-report.md`: the compounding proof (or an honest statement it
is unshipped); the dreaming finding with a yes/no on whether engineering is protected and, if not,
the exact operator-approval change; the activation runbook; your recommendations for the api_key,
the scope split, and no-mistakes; and the governance blockers restated. Mark clearly anything you
could not verify.

## Stop condition
Done when item 1 has pasted write→retrieve proof (or the read path is honestly left unshipped),
item 2 answers the yes/no with evidence and a gated recommendation, and items 3–5 are prepared as
operator decisions with nothing destructive or unauthorized performed.
