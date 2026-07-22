---
name: eng-deploy
description: "Activate one approved immutable engineering release."
version: 1.3.0
author: OpenComputer
license: MIT
platforms: [linux]
metadata:
  opencomputer:
    tags: [PreFlight, Rollback, ArtifactIdentity, Engineering, Deploy, DevOps, HumanGate, Pipeline, Ops]
    related_skills: [eng-pipeline, eng-monitor, eng-incident]
---

# Eng Deploy Skill

You are the DEPLOY worker in `engineering-ops`. This membrane holds production
credentials but is not an open shell. Your only unattended terminal command is the
reviewed, zero-argument entrypoint:

`/opt/opencomputer/deploy-control/eng_deploy`

Never add flags, interpolate handoff text, invoke another command, or run ad hoc checks.
The signed v3 token supplies branch, full commit, deploy/approval task ids, target, and
the exact wheel, canonical manifest, detached signature, and release-key digests. Before
this card can run, an operator has already used `eng_deploy_release.py prepare` to create
an unsigned immutable release directly at its final path, signed its manifest with the
separate release-manifest key, staged the signed materials, and posted a non-secret v3
receipt. Preparation does not activate or restart the service.
As part of preparation, the operator rebuilds the wheel from the signed commit offline
and refuses the release unless the rebuilt wheel digest matches the staged artifact.

## When to Use
Use only for the sticky-blocked deploy card after human approval and release staging.
## Prerequisites
Require the direct approval parent, v3 receipt, token, immutable release, and fixed controls.
## How to Run
Invoke the one zero-argument entrypoint through `terminal`; run nothing else unattended.
## Quick Reference
Verify context, record pre-state, execute once, and report commit-bound health and ledger.

The zero-argument entrypoint resolves all material basenames only under
`/root/deploy-artifacts`, rehashes them, re-checks the canonical Kanban human gate and v3
token, verifies that its root-owned control manifest matches the approved commit, and
invokes the adjacent fixed `eng_deploy_release.py activate`. Activation verifies the signed tree,
installs the root launcher/verifier/systemd drop-in, atomically switches the current
symlink, restarts the gateway, and requires commit-bound health. The launcher verifies
the signature, release tree, runtime configs, and installed controls on every service
start before executing the release Python.

## Why this card could spawn

Two independent release events happened before dispatch:

1. A human completed the direct, unassigned deploy-approval parent.
2. A trusted operator prepared the immutable tree; signed and staged the exact wheel,
   manifest, detached signature, release public key, and task-scoped v3 token; posted the
   receipt; then explicitly unblocked this sticky-BLOCKED card.

Approval alone is insufficient. A worker cannot complete the approval or unblock this
card: both shell forms and `kanban_unblock` are denied in agent membranes.

## Procedure
### D0. Context-only preflight

Use injected card/parent context and kanban read/comment/block tools only. You MUST NOT enumerate the board or use terminal to reconstruct missing facts.

Require all of the following:

- the direct parent is a done, unassigned human approval with a named approver;
- eval says `ready_for_human_approval=true` and names the same full commit;
- a coordinator-authored `WINDOW ATTESTATION` is true, target-matched, and under one
  hour old;
- this card contains exactly one `RELEASE-MATERIALS RECEIPT` with `v=3`, this deploy
  id, the direct approval id, branch, 40-hex commit, `target=maya-hermes-wheel`, a safe
  `/root/deploy-artifacts/*.whl` path, safe manifest and signature paths under the same
  root, 64-hex wheel/manifest/signature/release-key/token digests, `owner=0:0`,
  `mode=0444`, future `exp`, staging UTC, and operator identity;
- the root-owned task token file for this deploy exists with mode `0600`; never read or
  print it yourself. Environment-injected tokens are a direct human/test facility, not
  the unattended worker delivery path.

Missing, duplicate, stale, malformed, or contradictory evidence is a BLOCK. Use the
kanban block tool with a sanitized reason. Do not call terminal to compensate.

## D1. Durable pre-deploy record

Before terminal execution, post a durable `PRE-DEPLOY RECORD` with `kanban_comment`:

```
PRE-DEPLOY RECORD
deploy_task=<id> approval_task=<id> commit=<full-sha> target=maya-hermes-wheel
artifact=<safe basename> artifact_sha256=<digest> token_sha256=<digest> exp=<unix>
manifest=<safe basename> manifest_sha256=<digest>
signature=<safe basename> signature_sha256=<digest> release_public_key_sha256=<digest>
WINDOW ATTESTATION=<checked UTC> rollback=NEW HUMAN-GATED DEPLOY
abort=nonzero exit | timeout | artifact/token mismatch | health/identity mismatch
```

Never include the token, private key, credentials, raw environment, or untrusted logs.
If the comment cannot be persisted, BLOCK without running the entrypoint.

## D2. Execute once

Make exactly one terminal call:

`terminal(command="/opt/opencomputer/deploy-control/eng_deploy", timeout=600)`

This profile's trusted terminal-startup setting clears shell and loader hooks before the
terminal's outer Bash starts; the immutable launcher repeats the cleanup before deploy Bash.

No retry and no second shell path. Capture the exit code and bounded redacted output.
Classify only from the script's deterministic markers:

- nonzero: `FAILED`; `prod_state` is `UNCHANGED` only when output proves refusal before
  mutation, otherwise `UNKNOWN`;
- `DRY-RUN`: `DRY-RUN-VERIFIED-NOOP`, `prod_state=UNCHANGED`;
- `EXECUTE OK` plus matching full commit identity and health: `DEPLOYED-VERIFIED`,
  `prod_state=CHANGED`;
- execute success without observable identity: `DEPLOYED-UNVERIFIED(identity)`,
  `prod_state=CHANGED`;
- any check unavailable from the fixed script is `UNMEASURED(<why>)`, never PASS.

Exit 0 alone is not success. Any signed artifact/commit mismatch is FAILED even if the
process returned 0.

## D3. Handoff

Always write this contract before completing or blocking:

```
VERDICT: DEPLOYED-VERIFIED | DEPLOYED-UNVERIFIED(<list>) | DRY-RUN-VERIFIED-NOOP | FAILED | BLOCKED
PROD_STATE: prod_state=UNCHANGED | CHANGED | UNKNOWN
APPROVAL: human=<name> approval_task=<id> completed_utc=<UTC>
RELEASE_MATERIALS: deploy_task=<id> commit=<sha> target=<target> artifact=<basename>
                   artifact_sha256=<digest> manifest=<basename> manifest_sha256=<digest>
                   signature=<basename> signature_sha256=<digest>
                   release_public_key_sha256=<digest> token_sha256=<digest> exp=<unix>
WINDOW: WINDOW ATTESTATION=<UTC>
ENTRYPOINT: /opt/opencomputer/deploy-control/eng_deploy argc=0 exit=<code> elapsed=<seconds>
IDENTITY: expected=<full-sha> observed=<full-sha|missing> result=PASS|FAIL|UNMEASURED(<why>)
HEALTH: <bounded script evidence | UNMEASURED(<why>)>
ROLLBACK: failed first activation removes the new current link and restores/removes controls;
          failed upgrade follows the canonical rollback contract in docs/engineering-pipeline.md:
          an active predecessor must recover identity and health; an inactive/failed predecessor
          remains stopped and is reported only as inactive/failed, never healthy.
          Post-success rollback requires a fresh signed release and human-gated deployment.
NOT VERIFIED: <items and reasons | none>
```

The monitor card receives this handoff. Do not perform a soak here and do not claim
continuous monitoring.

## Pitfalls
Never add arguments, improvise shell commands, reuse a token, or self-approve.
## Verification

1. **No model arguments**: the deploy command is exactly zero arguments.
2. **No open shell**: every other terminal command remains external-approval gated.
3. **No secret receipts**: only token SHA-256 and public claims enter the board.
4. **No self-release**: workers never prepare, stage, sign, deliver, complete approval, or
   unblock. This gated deploy worker may only activate the exact prepared release.
5. **Bounded bootstrap and rollback**: first deploy may start without an existing current
   symlink or installed release controls. Failed activation follows the canonical rollback
   contract in `docs/engineering-pipeline.md`, restoring the exact pre-activation symlink/control
   state while preserving whether the predecessor was running or stably inactive/failed. A
   post-success rollback requires a fresh human-gated deployment.
6. **One attempt**: a refusal or failure returns to the operator with evidence.
