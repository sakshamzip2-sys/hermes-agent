# Control-Plane And Gateway Remediation

Date: 2026-07-25

## Verdict

The control-plane adapter is implemented and Maya-validated on the exact
source SHA `b4f9a684f92127ae8ad9a4f17994b7b13fb41ea4`. It is **not merged or
deployed**. The gateway remains failed because the live runtime configuration
does not match any signed release and no private release-signing key is present
on Maya. Those are cryptographic blockers, not missing agent permission.

## What Changed

The adapter is deliberately activated only for cards that explicitly name one
engineering stage skill:

- `eng-plan` -> `plan`
- `eng-build` -> `build`
- `eng-review` -> `assurance_review`
- `eng-security` -> `assurance_security`
- `eng-eval` -> `eval`
- `eng-deploy` -> `deploy`
- `eng-monitor` -> `monitor`

For those cards, [`hermes_cli/control_plane_dispatch.py`](../../hermes_cli/control_plane_dispatch.py)
now:

1. Derives a digest-only candidate identity from the Git workspace, task
   contract, `SPEC.md` when required, and stage instruction files.
2. Resolves the versioned runner policy and rejects a model/provider override
   that disagrees with it.
3. Requires `kanban.runner_policy.approved_aliases` to approve the exact
   provider/model alias. Missing or invalid approval blocks dispatch before a
   child process is created.
4. Creates a durable `control_plane_runs` attempt and marks it running before
   spawn.
5. Acquires and verifies an exclusive write lease for a build worktree before
   spawn. A normal completion or block seals the attempt and releases the
   lease. A spawn failure closes the attempt and releases the lease.

The generic dispatcher now builds every child environment through
`runner_policy.build_child_env(os.environ)` instead of inheriting the gateway
environment wholesale. It then adds only explicit Kanban/profile context. This
prevents credentials and release/attestation material from reaching workers by
accident.

## Exact Maya Evidence

Source was transferred by `git archive` into the disposable directory
`/tmp/control-plane-dispatch-b4f9a684`. The live checkout and gateway were not
modified.

```text
SHA: b4f9a684f92127ae8ad9a4f17994b7b13fb41ea4
Ruff: All checks passed (rc=0)
Focused suite: 87 passed in 12.74s (rc=0)
Targeted control-plane/block coverage: 6 passed, 312 deselected in 7.42s (rc=0)
```

The focused suite covered the adapter, runner-policy contract, existing worker
spawn/toolset behavior, and terminal-CWD behavior. The targeted set covered
the new build-lease release on block plus existing block-task behavior.

## Gateway Recovery Facts Rechecked

At the end of this work, Maya still reported:

```text
hermes-gateway: failed
Result: exit-code
ExecMainStatus: 77
live config SHA-256:          15ad9fd5f5cb401524c232949ed8d783fd4fa3146330cb73da626f6ea42df7ae
reconstructed config SHA-256: 70f1e6639a86022352d768356c621010957ab33d73bb665abd4fc556a23c248f
default Maya private key: absent
live worker_uid_map: absent
live runner_policy: absent
```

The signed release expects the missing historic digest `d09efe96...`; neither
the active config nor the reconstructed configuration matches it. Installing
the reconstruction without a new signed manifest would still fail startup.

## Required Before Production Enablement

1. Provide an approved signing interface or the exact private-key path, and
   explicitly accept the reconstructed configuration as a new signed baseline.
2. Review and sign a configuration that includes:

```yaml
kanban:
  worker_uid_map:
    engineering: ocworker
  runner_policy:
    version: "1"
    instruction_policy_version: "1"
    approved_aliases:
      claude: ["claude-opus-4-8", "claude-sonnet-5"]
    stages: # explicit policy for every enabled engineering stage
      ...
```

3. Merge this branch through the normal review path, then build and deploy a
   newly signed release. Do not copy these settings into the live config as an
   unsigned hot fix.
4. Verify after deployment that the gateway is healthy, a deliberately created
   engineering card creates a ledger attempt, its child environment omits a
   synthetic secret, and its worker process runs as `ocworker`.

## Known Boundaries

- This change does not restore the gateway, sign a release, or guess the
  absent historic config bytes.
- The existing crash/timeout reclaimer still relies on the bounded lease TTL;
  it does not yet transition the new ledger attempt directly on every legacy
  crash/timeout route. A terminal completion and explicit block are now wired.
- `approved_aliases` is intentionally required. Until an approved policy is
  added to the manifest-bound configuration, engineering-stage cards fail
  closed rather than silently selecting a model.
