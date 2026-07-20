# NOW-06 Finalization Report

**Updated:** 2026-07-20
**Candidate code checkpoint:** `308c2ac1426b15f7c89b03980cbe565de5b3fc54`
**Production before activation:** gateway `0.18.8` at `75670a0b8...`
**Status:** original NOW-06 acceptance evidence is present; merge and activation
remain gated by exact-head review, full Maya tests, and the authorized signed
release procedure.

## 1. Compounding Loop

The current store uses schema v3 and rejects unsigned or modified provenance.
The old `NOW06-SIM-INC-CWD-1` row was removed during that hardening and must not
be cited as current proof.

Fresh Maya execution proves two signed records retrieve for their exact changed
paths and an unrelated path returns `PRIOR LESSONS: none`. Full command output,
store digest, receipt digests, and scope are committed in
`eng-pipeline-upgrade/evidence/now06-compounding-proof/README.md`.

This is direct-path proof using the real production helper and trust anchor. It
is not mislabeled as a live eight-stage delivery.

## 2. Dreaming Isolation

Before the fix, the global `dreaming.enabled: true` setting won even when the
engineering profile explicitly set `dreaming.enabled: false`.

The candidate's `plugins/dreaming/runner.py` now checks the active profile in
both the due pre-check and the actual cycle. An explicit false value vetoes the
profile. A missing profile override inherits global behavior, preserving the
main/personal agent. Unreadable or malformed profile configuration fails closed.

Fresh exact-candidate Maya proof:

```text
tests/plugins/test_dreaming_per_profile.py: 6 passed
tests/test_eng_lessons.py: 24 passed
Combined: 30 passed, 0 failed
Log: /root/dreaming-lessons-308c2ac14.log
```

No base `/root/.hermes/config.yaml` change is required. The live engineering
profile becomes protected only after the reviewed candidate is deployed.

## 3. Activation Runbook

Activation must use the final merge SHA, not a branch SHA:

1. Prove `oc-org/main` resolves to the approved merge SHA and its tree equals
   the reviewed candidate tree.
2. Install commit-pinned deploy controls from trusted Git objects.
3. Build the wheel twice on Maya with fixed `SOURCE_DATE_EPOCH`, offline mode,
   and an empty influence environment; require identical SHA-256 digests.
4. Back up all four profile SQLite databases with the SQLite backup API and
   `PRAGMA quick_check`; retain the immutable backup reference.
5. Prepare the immutable release without activation.
6. Copy only the manifest and wheel to the Mac. Sign the manifest with the
   existing off-host release private key.
7. Create the unassigned human approval card and blocked deploy child.
8. Mint a fresh 600-second one-use approval token bound to branch, merge SHA,
   task IDs, wheel, manifest, signature, target, and release public key.
9. Install the approval public key and token on Maya with owner-only modes.
10. Invoke the fixed zero-argument deploy control exactly once.
11. Verify commit-bearing health, current/previous links, signature and ledger,
    token replay rejection, rollback material, profile invariants, watchdog,
    Slack delivery state, and zero failed units.

Detailed command contracts are in
`profile_templates/engineering/skills/eng-pipeline/references/operator-procedures.md`.
No private key or token is stored in this report.

## 4. Router Credential

The safe migration target is `TRYOPENCOMPUTER_API_KEY` in each root-owned
profile `.env`, not `OPENAI_API_KEY`, because provider resolution host-gates the
latter and otherwise substitutes `no-key-required`.

Required order:

1. Obtain a working replacement credential.
2. Write it to each profile `.env` with mode `0600`, without logging it.
3. Resolve each profile and prove host plus credential presence without printing
   the value.
4. Remove the inline YAML key only after that proof.
5. Restart during the authorized release and rotate the old credential.

The disabled old credential was not copied into Git or this report.

## 5. Scope and no-mistakes

The candidate combines memory/review work, release hardening, and the global
skill-discovery/tool-surface corrections required to make scoped profiles find
and invoke their authorized skills consistently. Those prompt, MCP, and skill
tool changes are high-blast-radius product behavior, not incidental cleanup.
Splitting the interleaved commits now would invalidate exact-SHA evidence. For
this rescue release, keep the dependency chain together and require dedicated
review/security/release gates covering all three groups. Future pipeline,
product-wide discovery, and operations changes should use separate PRs.

The `no-mistakes` executable is absent on both Mac and Maya, so that named gate
did not run. Compensating evidence is explicit: Ruff, compilation, exact-SHA
focused and broad Maya suites, deterministic manifests, dynamic review and
security receipts, release-signature verification, production health checks,
and final independent auto-review. Hosted CI remains unavailable because of the
deferred GitHub billing issue.

## 6. Governance and Deferred External Work

- GitHub Actions billing and GitHub Pro branch protection: deferred.
- External dead-man scheduler: deferred.
- Paid Hetzner snapshots: deferred.
- Off-host backup and temporary DR VM exercise: deferred.
- Telegram: deferred; Slack is the current operations destination.

These external deferrals must remain visible in the final report. They do not
justify bypassing any code, merge, signature, approval, or production gate.

## Verdict

NOW-06's signed write-to-retrieve proof, negative case, dreaming answer,
activation procedure, credential recommendation, scope recommendation,
no-mistakes accounting, and governance accounting are present. This report is
evidence for review; it is not itself merge or deployment authorization.
