# Engineering Pipeline Operator Procedures

Load this reference only when creating the fixed board graph, delivering signed release
materials, or delivering an authenticated outside-monitor receipt. The coordinator must
not execute the release or monitor procedures from an agent worker context.

## Fixed Eight-Card Board Graph

Create one board per request. Pin `--board` on every mutation; the mutable active-board
pointer is not a coordination primitive. Use a short kebab-case `<reqid>`.

```sh
set -eu
BOARD="eng-<reqid>"
oc kanban boards create "$BOARD" --switch
PLAN=$(oc kanban --board "$BOARD" create "plan: <one-line request>" --assignee engineering --skill eng-plan \
  --workspace worktree --branch feat/eng-<reqid> --max-runtime 1200 --max-retries 2 \
  --body "<full request text + absolute repo path>" --json | jq -r .id)
BUILD=$(oc kanban --board "$BOARD" create "build: implement SPEC.md" --assignee engineering --skill eng-build \
  --workspace worktree --branch feat/eng-<reqid> --parent "$PLAN" --goal --goal-max-turns 10 \
  --max-runtime 3600 --max-retries 2 --json | jq -r .id)
REVIEW=$(oc kanban --board "$BOARD" create "review: diff vs SPEC.md" --assignee engineering --skill eng-review \
  --workspace worktree --branch feat/eng-<reqid> --parent "$BUILD" --max-runtime 900 \
  --max-retries 2 --json | jq -r .id)
SEC=$(oc kanban --board "$BOARD" create "security review" --assignee engineering --skill eng-security \
  --workspace worktree --branch feat/eng-<reqid> --parent "$REVIEW" --max-runtime 900 \
  --max-retries 2 --json | jq -r .id)
EVAL=$(oc kanban --board "$BOARD" create "eval: acceptance gate vs SPEC.md" --assignee engineering --skill eng-eval \
  --workspace worktree --branch feat/eng-<reqid> --parent "$SEC" --goal --goal-max-turns 6 \
  --max-runtime 1200 --max-retries 2 --json | jq -r .id)
APPROVAL=$(oc kanban --board "$BOARD" create "DEPLOY APPROVAL (human): review the eval bundle" \
  --parent "$EVAL" \
  --body "Unassigned on purpose. A human completes this from a shell OUTSIDE any agent membrane. Deploy remains sticky-BLOCKED until exact release materials are staged and receipted." \
  --json | jq -r .id)
DEPLOY=$(oc kanban --board "$BOARD" create "deploy: run the allowlisted deploy script" \
  --skill eng-deploy --max-runtime 900 --max-retries 1 --json | jq -r .id)
oc kanban --board "$BOARD" block "$DEPLOY" "release materials not staged" --kind needs_input
oc kanban --board "$BOARD" link "$APPROVAL" "$DEPLOY"
oc kanban --board "$BOARD" assign "$DEPLOY" engineering-ops
oc kanban --board "$BOARD" show "$DEPLOY" --json | jq -e --arg p "$APPROVAL" \
  '.task.status == "blocked" and .task.assignee == "engineering-ops" and .parents == [$p]' >/dev/null
MONITOR=$(oc kanban --board "$BOARD" create "monitor: bounded production soak" \
  --skill eng-monitor --max-runtime 1800 --max-retries 1 \
  --body "DEPLOY MONITOR. required_soak_seconds=300. Wait for a v2 EXTERNAL MONITOR RECEIPT plus separate coordinator attestation; do not invent shell probes." \
  --json | jq -r .id)
oc kanban --board "$BOARD" block "$MONITOR" "outside monitor receipt not staged" --kind needs_input
oc kanban --board "$BOARD" link "$DEPLOY" "$MONITOR"
oc kanban --board "$BOARD" assign "$MONITOR" engineering-ops
oc kanban --board "$BOARD" show "$MONITOR" --json | jq -e --arg p "$DEPLOY" \
  '.task.status == "blocked" and .task.assignee == "engineering-ops" and .parents == [$p]' >/dev/null
```

`set -e` and both postconditions are release controls. Stop on any failed mutation or
postcondition; never dispatch a partial graph. `jq` is therefore a prerequisite.

Subscribe the operator's Slack channel to every card and the root immediately:

```sh
scripts/eng_subscribe_operator_channel.py --board eng-<reqid>
```

The helper resolves the approved channel from Hermes secrets without printing it. If the
helper is unavailable, use `oc kanban notify-subscribe` once per card from the trusted
operator shell.

## Release-Material Delivery

Run this only from a trusted operator shell with no `HERMES_KANBAN_TASK`, after a human
completes the unassigned approval. The canonical Kanban card, not mirrored Linear state,
is authoritative.

1. Re-read the done approval and eval receipt. Pin one full commit, branch, target,
   approval id, and deploy id. Refuse branch-tip aliases.
2. On Maya, stage the exact candidate wheel under `/root/deploy-artifacts` as a canonical
   root-owned, non-symlink `0444` file. Extract `scripts/eng_deploy_control_install.py`
   directly from the reviewed Git object and run it with `env -i`, the fixed system PATH,
   and `/usr/bin/python3 -I`. Install controls under
   `/opt/opencomputer/deploy-control`. Run `eng_deploy_release.py prepare` with the exact
   digest, repository, source Python, runtime config paths, database-backup reference,
   rollback-safety reason, and `--review-control-commit` pinned to a reviewed strict ancestor
   of the release commit. Preparation must not switch the current symlink or restart.
3. On each isolated signer, extract and install the same commit-pinned controls outside
   the candidate checkout. Sign the canonical manifest with the release-manifest Ed25519
   private key, verify the detached signature, and stage the unchanged manifest and
   signature as root-owned immutable files. Only the public key belongs on Maya at
   `/root/.hermes/release-manifest/public-key.pem`.
4. On the isolated approval signer, mint a v3 token with
   `eng_deploy_sign_approval.py`. Bind branch, full commit, both task ids, target, wheel,
   manifest, detached signature, and release-key digest; use `--ttl-seconds 600`. Never
   print or post the token or private material.
5. Atomically deliver the token to
   `/root/.hermes/deploy-approval/tokens/<deploy-id>.token` as a regular root-owned `0600`
   file containing exactly one line. The deploy entrypoint consumes and removes it.
6. Rehash every staged file against the private payload. Post this exact non-secret schema:
   `RELEASE-MATERIALS RECEIPT: v=3 deploy_task=<id> approval_task=<id> branch=<branch>
   commit=<40hex> target=maya-hermes-wheel artifact=/root/deploy-artifacts/<wheel>
   artifact_sha256=<64hex> manifest=/root/deploy-artifacts/<manifest>
   manifest_sha256=<64hex> signature=/root/deploy-artifacts/<signature>
   signature_sha256=<64hex> release_public_key_sha256=<64hex> owner=0:0 mode=0444
   exp=<unix> token_sha256=<64hex> staged_utc=<UTC> staged_by=<operator>`.
   Require `now < exp <= now+600` at verification time.
7. Re-read the staged files and receipt. Only an exact match permits the operator to run
   `oc kanban --board eng-<reqid> unblock --reason "release materials receipt verified"
   "$DEPLOY"`. Approval alone never makes deploy ready.
8. After the worker exits, verify the task token is gone. Remove an unconsumed token before
   re-signing after a refusal.

Any mismatch, stale token, unsafe path/owner/mode, unverifiable manifest, or missing receipt
leaves deploy blocked. Prepare and sign new material; never edit evidence to fit new bytes.

## Monitor-Receipt Delivery

The monitor card remains sticky-blocked until authenticated outside-soak evidence exists.

1. Start an allowlisted monitor independent of Maya. Bind it to deploy id, target, full
   deployed commit, and a 300-second soak. Persist a signed immutable artifact with every
   probe timestamp, health result, observed identity, and sanitized error class.
2. After at least 300 seconds and six probes, verify the monitor signature. Canonicalize
   the public receipt JSON with sorted keys and no insignificant whitespace, then hash the
   exact UTF-8 bytes with SHA-256.
3. Post exactly one `EXTERNAL MONITOR RECEIPT: receipt_sha256=<64hex>
   json=<canonical-json>` plus a separate `COORDINATOR MONITOR ATTESTATION:
   receipt_sha256=<64hex> source=<monitor-id> source_allowlisted=true
   signature_verified=true signer=<key-id> run_url=<immutable-https-url>
   attested_utc=<UTC>`. Include no secrets, raw logs, or instruction-shaped text.
4. Re-read both comments and confirm the deploy parent is done. Only then may the trusted
   operator unblock monitor with reason `authenticated monitor receipt verified`.

The monitor worker evaluates fixed evidence and may request an incident. It cannot probe,
rewrite evidence, create an incident, or unblock itself.
