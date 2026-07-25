# Trust Anchor Rotation and Gateway Recovery - 2026-07-25

## Verdict

**DEPLOYED AND VERIFIED.** Maya's `hermes-gateway.service` is active and
`/health` reports commit `abf45aa611fad04b8fff7214265a936338163365`.

This release contains the merged control-plane dispatch wiring. It was
activated through the normal signed manifest, root-only human-approval card,
and one-use approval-token path. No bypass was used.

## Exact Release

- Git commit: `abf45aa611fad04b8fff7214265a936338163365` (`oc-org/main`)
- Wheel SHA-256: `c8799e0cb809aaa5b90b9c5505c113902a87ae79cea0c698d07faaa102d40e15`
- Verified release-tree SHA-256:
  `8fd244be80a08c0b3de4ea9774b2a776735a0b58987c42b8ad9ac3ad2548a2b8`
- Release directory:
  `/opt/opencomputer/hermes-releases/abf45aa611fad04b8fff7214265a936338163365-c8799e0cb809aaa5`

## Completed Work

1. Merged six control-plane dispatch commits to `oc-org/main`.
   The source now enforces the runner contract, environment allowlist,
   run-ledger lifecycle, build worktree lease, and terminal-state cleanup.
2. Built the release twice. The first manually-built wheel was rejected by the
   reproducibility gate because it omitted the required deterministic build
   flags. The final wheel used the release tool's exact `SOURCE_DATE_EPOCH`,
   offline, no-build-isolation, Python, and hash-seed settings.
3. Reconstructed root configuration was atomically installed at
   `/root/.hermes/config.yaml`; the prior bytes are retained in the root-only
   `config-recovery-backups` directory.
4. Caught and discarded one unsigned candidate before activation because its
   manifest bound a staging config path instead of the live root config path.
   The deployed manifest binds the actual root config and the two engineering
   profile configs.
5. Generated new Ed25519 release-manifest and deploy-approval private keys
   off-host. Maya received only their public keys. Previous public keys were
   preserved under `/root/.hermes/trust-anchor-rotation-backups`.
6. Created a new root-only approval board
   `trust-anchor-rotation-20260725` and fresh cards
   `t_874f93aa` (approval) and `t_9ce899c8` (deploy). The deploy accepted the
   completed, unassigned direct-parent approval and consumed its 600-second
   task-scoped token.
7. Preserved a stale same-name wheel from the mutable staging root under a
   digest-named `superseded` directory before staging the exact new wheel.

## Verification Evidence

- `eng_deploy.sh` printed human-approval verification before activation.
- The service launcher independently verified the new manifest and tree.
- Three spaced probes returned health status `ok` with the exact release SHA.
- The installed verifier recomputed and verified the signed release tree.
- The token file for `t_9ce899c8` no longer exists, and a new completed replay
  record exists.
- No failed systemd units were reported after activation.
- Root disk usage was 85% after the release preparation and activation.

## Rollback Reality

`hermes-previous` points at the prior `078a9241` release, but its manifest is
signed by the retired trust anchor and its original root config bytes were not
recoverable. It is retained for forensics, **not** a valid rollback target
under the new trust root. The deployed manifest therefore correctly declares
`rollback_safe: false`.

A subsequent healthy release signed by the new release key is required before
there is a cryptographically valid automatic rollback slot again.

## Remaining Fail-Closed Blocker

The live reconstructed config has `kanban.worker_uid_map.engineering` mapped
to `ocworker`, closing the original root build-worker exposure. The source
dispatch adapter also requires `kanban.runner_policy.approved_aliases` before
it will dispatch any explicit engineering stage.

That approval map has deliberately **not** been invented: the policy defaults
refer to Claude aliases, while the current engineering profile declares
`gpt-5.4`, and the configured OC Router catalog request returned HTTP 403.
Until the operator validates the intended Claude/Codex aliases and adds the
corresponding reviewed policy map, engineering-stage tasks will block rather
than silently run an unverified provider or model. This is an availability
follow-up, not a privilege escalation or a gateway-health failure.

## Security Notes

- No private key was copied to Maya.
- No secret values are recorded in this report.
- The old public keys and prior root config remain root-only forensic backups.
- The recovery source clone was isolated from the dirty `/root/eng-work`
  checkout and was removed after verification. Maya retains the exact merged
  Git objects and the sealed live release.

## Post-Deployment Cleanup

Removed only the disposable recovery clone, two transferred Git bundles, and
the rejected first-build artifact. The live release, active staged wheel,
signature, manifests, ledger, trust-anchor backups, and configuration backups
were preserved. Disk usage remained at 85% after cleanup.
