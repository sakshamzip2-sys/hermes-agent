---
name: eng-deploy
description: "Engineering pipeline DEPLOY stage: runs the single allowlisted production deploy script AFTER a human completed the unassigned deploy-approval card. Runs as an isolated engineering-ops kanban worker (sole holder of prod credentials). Never deploys without the human gate. Use when working a kanban task whose skill is eng-deploy."
version: 1.1.0
author: OpenComputer
license: MIT
platforms: [linux, macos, windows]
metadata:
  opencomputer:
    tags: [PreFlight, Rollback, ArtifactIdentity, Engineering, Deploy, DevOps, HumanGate, Pipeline, Ops]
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

## Operating stance (read once, then execute the algorithm)
- You deploy ONE ARTIFACT, and on this infra the deployable unit is a **wheel built from an exact sha**, never a branch tip and never "a sha" alone. A sha you cannot install is not a rollback. The approval binds to that artifact, not to a request.
- Exit 0 is not evidence. Observed artifact identity in prod is evidence. The deploy
  script installs through Maya's live `/root/eng-work/.venv/bin/python`, atomically
  writes the approved full commit to that environment's `.hermes_build_sha`, and only
  then restarts the gateway. A health response counts as identity evidence only when it
  exposes that immutable value; package `version` alone is insufficient. Without that
  surface, verdict `DEPLOYED-UNVERIFIED(identity)`, never a fabricated PASS.
- Abort criteria are fixed BEFORE the script runs; during the deploy you only compare observations against the pre-written list — never invent tolerance mid-flight.
- Rollback is a NEW, human-gated deploy — never self-initiated. Your job is to hand the human a runbook that actually executes (mint cards → sign token → run), not a bare command that exits 77 in their shell.
- Blocking is always safe. Any pre-flight failure → BLOCK. A guaranteed script refusal (exit 64/66/70/77) is a wasted run, so catch its cause in pre-flight — never burn the single deploy window into a refusal you could have predicted.

## Clock budget (card max_runtime 900s; script timeout 600s) — reserve the handoff FIRST
The handoff is the only thing downstream sees, so it is budgeted before anything else.
Run `date -u +%s` at start (T0) and at every phase boundary; `elapsed = now − T0`.
`P0–P5 pre-flight ≤150s · P6 deploy ≤600s · P7 verify ≤90s · P8 handoff ≥60s HARD-RESERVED` (150+600+90+60 = 900).
Degradation ladder, keyed to real elapsed time:
- `elapsed > 750s` entering P7 → run V1 identity only, then write the handoff.
- `elapsed > 840s` → write the handoff NOW; list every skipped check under NOT VERIFIED.
IF pre-flight overruns, cut P4 (window checks) first and say so in FLAGS — never cut P1 (approval binding) or P2 (rollback readiness).

## Algorithm — execute top to bottom

### P0. Confirm the constant worker execution mode
The stage invocation is always the exact zero-argument command `scripts/eng_deploy.sh`.
`HERMES_KANBAN_TASK` identifies this card; the signed v2 token supplies branch, commit,
target, artifact basename, and artifact SHA-256. The script joins only that validated
basename to the fixed `/root/deploy-artifacts` root and executes the approved target.
Never put a handoff value in the deploy shell command. If the token or fixed-root wheel is
missing, BLOCK before P1. Argument-based dry runs remain a direct human/test facility,
not a stage mode.

### P1. Verify approval binding (semantic — the script re-checks structure via exit 77)
1. Read parents: approval card (done + unassigned; completion summary names a human approver), eval handoff (grandparent), build handoff.
2. Extract three shas: `build_sha` (build handoff), `eval_sha` (candidate the eval bundle graded with `ready_for_human_approval=true`), `deploy_sha` (what you will pass).
3. IF `build_sha != eval_sha` OR `eval_sha != deploy_sha` → BLOCK "sha chain broken: build=<b> eval=<e> deploy=<d>". Never deploy the branch tip because it is newer.
4. IF the approval card's completion time is EARLIER than the eval card's completion time → BLOCK (a gate approved before its evidence existed is spent or forged).
5. IF the eval handoff lacks PASS / `ready_for_human_approval=true` → BLOCK.
6. `git rev-parse --verify <deploy_sha>^{commit}` — unresolvable → BLOCK.
7. IF the branch head has commits AFTER `deploy_sha` → still deploy exactly `deploy_sha`; record drift (`git log --oneline <deploy_sha>..<branch>`) in FLAGS. Never fold in unapproved commits.
8. **Signed-token pre-flight.** The Ed25519 v2 token `payload.sig` has an `exp` claim
   (max TTL 24h) and binds `branch`, `commit`, `deploy_task`, `approval_task`, `target`,
   `artifact_basename`, and lowercase `artifact_sha256`. Decode only the payload without
   printing the token and BLOCK if expired, any task/sha/target field differs from the
   reviewed handoffs, the basename is unsafe, the artifact is outside the fixed root, or
   hashing its exact bytes differs. The script verifies the signature and all fields again.

### P2. Rollback readiness — name the known-good AND prove it is DEPLOYABLE today
1. Capture current prod identity BEFORE deploying — try in order, paste what succeeds:
   a. `curl -fsS http://<service>/health` → `.version` (plain `/health` is UNAUTHENTICATED — no credential in the command);
   b. the previous deploy card's `deployed_sha` / version_stamp from board history;
   c. `git -C <live-checkout> rev-parse HEAD` if the live checkout is readable from this membrane.
   Name the result `rollback_ref`.
2. **Prove the rollback artifact exists (a sha is not a deployable — the wheel is).** The wired target copies its wheel to `/root/<wheel>.whl`; verify the PREVIOUS wheel is still retained: `ssh <host> 'ls -1 /root/*.whl'` if reachable from this membrane → name it `rollback_wheel`. IF not retained → FLAG "rollback artifact NOT retained — rollback requires a rebuild from `<rollback_ref>`" and treat rollback as rebuild-gated (a class D deploy with no proven rollback artifact BLOCKs at P3.4).
3. Name a known-good baseline that exists TODAY: `git tag -l 'baseline/*' --sort=-creatordate | head -1` (creation order, not lexicographic) and `git branch -r --list '*rescue*'`. IF a VM-snapshot marker/log is readable, name the latest snapshot + date; ELSE write "snapshot: unverifiable from this membrane" in FLAGS — never claim a snapshot you didn't observe.
4. Build the ROLLBACK RUNBOOK (goes verbatim into the handoff) as a real loaded runbook, because a naked command exits 77/64 in a human shell (no `HERMES_KANBAN_TASK`, no fresh approval, no token):
   (1) mint a rollback deploy card + a fresh UNASSIGNED approval card; a human completes the approval card;
   (2) sign a token bound to the rollback target and exact wheel: `scripts/eng_deploy_sign_approval.py --branch <branch> --commit <rollback_ref> --deploy-task <new> --approval-task <new> --target <wired> --artifact <rollback_wheel> --ttl-seconds <t>`;
   (3) run: `scripts/eng_deploy.sh --branch <branch> --commit <rollback_ref> --deploy-task <new> --target <wired> --wheel <rollback_wheel> --execute` with `ENG_DEPLOY_APPROVAL_TOKEN=<new token>`. Label **HUMAN USE ONLY**.
5. IF no `rollback_ref` can be named by ANY method: class A (P3 docs/config-only) → proceed with FLAG "no named rollback — class A"; ELSE BLOCK "no named rollback, no deploy" with what you tried pasted.

### P3. Blast-radius statement (before, not after)
1. `git diff --stat <rollback_ref-sha>..<deploy_sha>` (git-only; independent of the prod identity surface). Fallback base..head from the build handoff.
2. Classify: **A** docs/config-only · **B** single-module code · **C** shared core (gateway, dispatcher, auth, tool-routing, prompt/injection surfaces) or dependency bumps · **D** schema/data migration or credential-adjacent.
3. One sentence: "If this deploy is wrong, <what breaks> and <who notices how fast>." This product is an AI agent: any change to tool dispatch, prompt assembly, or credential paths is class C minimum.
4. Verification depth scales with (blast radius × irreversibility). Class D with no PROVEN rollback artifact (P2.2) is a BLOCK regardless of approval.

### P4. Deploy-window discipline (never deploy into a fire)
1. Consume a coordinator-authored `WINDOW ATTESTATION` from an approval-card comment: `component`, `checked_utc`, `no_open_or_blocked_incident`, and `no_concurrent_deploy`. It must match this target and be <1h old; missing, stale, or false → BLOCK.
2. A task worker MUST NOT enumerate the board or shell around that restriction. The coordinator owns enumeration. Take a host-side `flock <lockfile>` around P6 as the real serializer and record it in FLAGS; if the dispatcher guarantees one in-flight ops card per target, name that instead.
3. IF the target host is reachable over the deploy channel: `df -h` the service volume; `<10%` free → BLOCK (a deploy that half-writes on a full disk is the worst state).
4. IF any window check is not executable from this membrane → skip it and record the skip in FLAGS (silent omission forbidden).

### P5. Declare abort criteria (write them down BEFORE P6)
Write this list to your notes file NOW — its mtime must precede the first script invocation — and it goes verbatim into the handoff. Defaults:
- **AC1:** script exit != 0, or the 600s timeout. (Refusal exits 64/66/70/77 are abort-BEFORE-change — see P8.)
- **AC2 (ONLY if identity is observable):** post-deploy `/health` `.git_commit` != the
  signed full deploy sha — **even with exit 0**. IF the endpoint has no `git_commit`
  surface → AC2 is N/A and the verdict caps at `DEPLOYED-UNVERIFIED(identity)`.
- **AC3:** `/health` not 200 within 60s (**6 probes, 10s apart, over 60s**).
- **AC4:** a NEW ERROR/Traceback signature in the service log post-deploy that was absent from the pre-deploy baseline (capture `tail -n 50` NOW as baseline).
- **AC5:** the READ-ONLY behavior probe (P7-V2) returns the OLD behavior or errors.
- Class C add **AC6:** a dependent service's health endpoint degrades. Class D add **AC7:** migration sanity (row count / schema version) mismatch.
RULE: any tripped criterion = deploy FAILED, regardless of exit code. No criterion added, removed, or reinterpreted after P6 starts.
An AC whose probe cannot run from this membrane is `UNMEASURED(<why>)`: it never silently passes and never trips, but any UNMEASURED AC caps the verdict at `DEPLOYED-UNVERIFIED(<AC list>)`.
Before P6, post a durable `PRE-DEPLOY RECORD` with `kanban_comment`: deploy sha and UTC, rollback ref and wheel, human-use rollback command, blast class, window-attestation UTC, and AC1..ACn. If the comment fails, BLOCK; ephemeral notes are not a release record.

### P6. Deploy — the ONE allowlisted script
Run exactly `terminal(command="scripts/eng_deploy.sh", workdir="<repo>", timeout=600)`.
No flags, positional values, command substitution, or handoff interpolation. The worker
environment carries `HERMES_KANBAN_TASK` and `ENG_DEPLOY_APPROVAL_TOKEN`; the script
derives every execution fact from the verified token and fixed artifact root. Capture full
output (redact secrets). No second path, manual push, force, or retry.
- IF output contains `DRY-RUN OK` → this is the shipped placeholder no-op: skip AC2/V1/V2, set `prod_state = UNCHANGED`, verdict = **DRY-RUN-VERIFIED-NOOP**. Never report a dry-run as DEPLOYED or as FAILED.
- IF exit != 0 → go to P8 FAIL path (determine `prod_state` there).

### P7. Post-deploy verification — deep behavior, never process-up
Priority order; drop from the bottom under time pressure and list drops in NOT VERIFIED.
- **V1 identity (never skip in REAL mode):** `curl -fsS http://<service>/health`
  (unauthenticated), read `.git_commit`, and compare it to the signed full deploy sha;
  paste command + output. Mismatch → AC2 tripped → P8 FAIL. If `.git_commit` is absent,
  write "identity unobservable: no git_commit surface" and set verdict
  `DEPLOYED-UNVERIFIED(identity)`; do not fabricate a PASS. The script's own `EXECUTE
  OK ... commit=<c>` line is an echo of its argument, not identity evidence.
- **V2 behavior — READ-ONLY only:** exercise ONE side-effect-free, user-visible behavior the change alters (a GET endpoint, a read-only CLI verb), chosen from the eval handoff's acceptance criteria, against the 24/7 gateway. The gateway serves customers and must never be interrupted: if the only observable behavior mutates state (sends a message through a connected platform, writes prod data) → record `UNOBSERVABLE(mutating-only)`; NEVER fire a mutating action at production. Record expected vs observed.
- **V3 log tripwire:** if the service log is readable from this membrane, `tail -n 50` and diff vs the P5 baseline for NEW signatures (AC4). Otherwise mark AC4 UNMEASURED. One old recurring line is not a trip.
- **V4 (class C/D only):** dependent-service health / migration sanity (AC6/AC7).
Any AC tripped → P8 FAIL. Else verdict = `DEPLOYED-VERIFIED`, or `DEPLOYED-UNVERIFIED(<list>)` when identity/behavior were unobservable or time-dropped.

### P8. Handoff + prod_state determination (abort-before-change vs abort-after-change)
Every terminal path writes the full contract. Determine `prod_state` by RE-PROBING `/health` after any failure — never assume:
- All P0–P5 BLOCKs, and P6 exits 64/66/70/77 (refused/misconfigured before touching prod) → `prod_state = UNCHANGED` (confirm: `/health` `.version` still == rollback_ref identity). The ROLLBACK section reads "prod untouched — NO rollback needed."
- P6 non-zero AFTER the target began mutating (scp/ssh/pip/systemctl), or timeout → re-probe `/health`: version == rollback identity → UNCHANGED; == deploy identity → NEW-ARTIFACT; unreachable/other → UNCERTAIN. UNCERTAIN / NEW-ARTIFACT → the ROLLBACK runbook applies.
- Deploy succeeded but an AC tripped → `prod_state = NEW-ARTIFACT` (a bad artifact is live) → the ROLLBACK runbook applies.
PASS path: complete the card with the full contract. FAIL/BLOCK path: do NOT complete green; block the card with the tripped criterion, the redacted real error, `prod_state`, and the full contract — the block message is the 3am page, so a human must be able to act (roll back, or confirm "nothing to do") from it alone. Never run the rollback yourself.

## Handoff contract — the ONLY thing downstream sees (8 sections, in order; total ≤4KB)
The board caps each summary field at 4KB with visible truncation, cutting the LAST sections first — so keep `deployed_sha` near the top, cap pasted evidence at ~5 lines per section (first+last lines of long output), and push overflow evidence to the card's comments / worker log with a reference. Never a credential, token, or secret value in any section.
```
VERDICT: DEPLOYED-VERIFIED | DEPLOYED-UNVERIFIED(<what>) | DRY-RUN-VERIFIED-NOOP | FAILED-BLOCKED(<tripped AC / failed pre-flight>)
DEPLOY RECORD
  deployed_sha: <sha>            # exact key — the monitor stage reads this
  prod_state: UNCHANGED (re-probed: identity still <rollback_ref>) | UNCERTAIN | NEW-ARTIFACT
  mode: REAL | DRY-RUN · branch · target/env · script exit code · UTC start/end · duration
APPROVAL BINDING
  approval card id · approver name · approval UTC · token exp UTC
  target · artifact basename · lowercase artifact SHA-256
  sha chain: build=<b> eval=<e> deployed=<d> → OK|MISMATCH
  eval evidence ref (digests, PASS, ready_for_human_approval)
ROLLBACK
  rollback_ref: <sha/version> (named via: live /health | board history | live checkout)
  rollback_wheel: <retained /root/*.whl path> | "NOT retained — rebuild from <rollback_ref>"
  known-good today: <baseline tag / rescue branch / snapshot+date | "unverifiable — flagged">
  RUNBOOK (HUMAN USE ONLY): (1) mint rollback deploy + fresh UNASSIGNED approval card → human completes;
    (2) scripts/eng_deploy_sign_approval.py --branch <b> --commit <rollback_ref> --deploy-task <new> --approval-task <new> --target <wired> --artifact <rollback_wheel>;
    (3) ENG_DEPLOY_APPROVAL_TOKEN=<new> scripts/eng_deploy.sh --branch <b> --commit <rollback_ref> --deploy-task <new> --target <wired> --wheel <rollback_wheel> --execute
  — OR when prod_state=UNCHANGED: "prod untouched — NO rollback needed."
BLAST RADIUS
  class A|B|C|D — "<one-sentence statement>"
ABORT CRITERIA (declared pre-deploy)
  AC1..ACn verbatim · each status PASS|FAIL|UNMEASURED(<reason>) · tripped: none | <which, with evidence>
POST-DEPLOY VERIFICATION
  V1 identity: <curl /health cmd + pasted .git_commit> vs signed deploy sha → PASS|FAIL|UNOBSERVABLE(no git_commit)
  V2 behavior: <read-only probe, expected vs observed> → PASS|FAIL|UNOBSERVABLE(<why>)
  V3 log tripwire: <baseline vs post> → PASS|FAIL
  monitor baseline: <pre-deploy log-baseline digest + durable comment/evidence location | UNMEASURED>
  NOT VERIFIED: <dropped checks + reason | "none">
FLAGS
  drift after approved sha · rollback-artifact retention · skipped window checks · deploy lock · anything limited by bounds
```
No credential, token, or secret value in any section, ever. Any pasted command shows an env-var reference (e.g. `-H "Authorization: Bearer $API_SERVER_KEY"`), never a resolved header — and identity/liveness use plain unauthenticated `/health`, so no auth appears there at all.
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
6. **Exit 0 is not evidence** — observed artifact identity decides; without a per-commit version surface, verdict `DEPLOYED-UNVERIFIED(identity)`, never a fabricated PASS.
7. **Approval binds the exact deployment** — branch, commit, task ids, target, artifact basename, and lowercase SHA-256 must all match the unexpired signed token.
8. **No named and deployable rollback, no deploy** (class A exception, flagged) — a sha is not a wheel.
9. **Rollback is a NEW human-gated deploy** — never self-initiated; hand the human the mint→sign→run runbook.
10. **Production behavior probes are READ-ONLY** — mutating-only behavior is UNOBSERVABLE and is never fired at the 24/7 gateway.
