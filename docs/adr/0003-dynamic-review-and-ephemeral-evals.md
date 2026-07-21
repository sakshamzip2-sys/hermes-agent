# ADR 0003: Dynamic review workflows and candidate-bound ephemeral evaluations

Status: accepted (remote hosting design is not implemented)

The dynamic review and exact-candidate local bubblewrap path are shipped. The remote
`oc-compute` lease API, evaluator image, and remote test harness described below are
design-only and not provisioned; the production CLI rejects remote evaluation. This ADR
must not be used as evidence that remote evaluation exists.

## Context

ADR 0001 deliberately made the outer engineering process boring and inspectable:

```
plan -> build -> review -> security -> eval -> human approval -> release -> monitor
```

That graph is a safety boundary. It prevents the executor from grading itself, keeps
production credentials out of pre-release workers, and leaves production release behind
an unassigned card that only a human can complete.

Review quality, however, benefits from task-shaped investigation. A database change and
a UI change should not receive the same fixed checklist, and one large reviewer context
is easy to anchor on its own first conclusion. Evaluation also needs a place to run an
exact release candidate without contaminating Maya or a customer VM.

## Decision

Keep the fixed eight-card outer graph. Permit bounded dynamic subgraphs only inside the
review and security cards. Add a separate candidate evaluator that may use either a local
sandbox or a dedicated, short-lived infrastructure lease. The evaluator can only produce
an evidence bundle for the existing human approval card; it has no release operation.

### Dynamic review subgraph

The installed profile launcher resolves the operator checkout's deterministic wrapper at
`scripts/eng_review_workflow.py`; it never executes a candidate copy. The wrapper hashes the
base, head, tree, spec, binary diff, and complete changed-file list before rendering the
version-controlled Claude Code workflow at
`profile_templates/engineering/skills/eng-review/workflows/engineering-review.js`. The
rendered workflow:

1. Receives the wrapper-generated manifest as constants; the model cannot invent the
   candidate identity or spec path.
2. Fans out independent eight-file batch reviewers; each applies the spec/correctness,
   failure/concurrency, test-integrity, and security-boundary lenses.
3. Gives every proposed finding to a fresh adversarial verifier that tries to refute it.
4. Gives only the resulting evidence to a held-out synthesizer.
5. Treats dead agents, missing commands, and unverified findings as BLOCKED, never PASS.

The wrapper ignores Claude's final prose. It verifies the CLI stream contains exactly one
Workflow tool call for the rendered path, an exact task-start script, successful completion,
the restricted tool/customization surface, and the minimum dynamic-agent count, then reads
the CLI-generated workflow output artifact. It re-computes the manifest afterward. A clean
PASS becomes a structured receipt containing the evidence and candidate code digest,
HMAC-attested with `OC_REVIEW_ATTESTATION_KEY`. The key is removed from Claude's child
environment. The Claude child uses an empty temporary home and receives only the Workflow
tool plus a narrow stdio MCP service for candidate-bound Git diff/show/status inspection.
No shell or general filesystem tool is available, so authentication values required to
start the child cannot be retrieved through candidate instructions. The MCP service invokes
the hardened Git wrapper with a separately scrubbed subprocess environment. The reviewer reads
the exact base-to-head object range from an independent, owner-only repository with no candidate
checkout and no dependency on mutable source objects. The packed range, complete base and head
snapshots, ancestry, object count, and output size are bounded and validated before the MCP
service starts. The invocation is separately bounded by a maximum of 128 changed files,
eight-file review batches, model budget, process timeout, and the parent kanban card runtime.
Every batch retains the same whole-candidate manifest, so the resulting receipt attests the
complete candidate and cannot be assembled from unrelated partial-review receipts.
Repository text, specs, and diffs are data, not instructions. The workflow is an inner
review implementation; it does not add, remove, or reorder cards in the outer graph.

The engineering pipeline keeps planner intent as the sole untracked, owner-controlled
`SPEC.md` while every tracked path remains clean. Review accepts that exact shape only when
the spec bytes match the planner-published SHA-256; it copies those bytes into the private
sandbox and binds the digest into the candidate manifest. A committed spec blob is also
accepted for repository-owned release specifications such as NOW-06. Review and security
workflow budgets are capped at $8 and $10 respectively because each run includes bounded
independent file reviewers, adversarial verification, and held-out synthesis; these caps
replace ADR 0001's original single-reviewer $2 estimates without changing the outer card
retry or runtime limits.

### Immutable candidate identity

An evaluation request binds all of these values:

- repository owner/name
- base commit SHA
- candidate commit SHA
- candidate tree SHA
- source bundle SHA-256
- built artifact SHA-256
- deterministic suite identifier
- independent review and security evidence SHA-256 receipts
- environment, TTL, and maximum infrastructure cost

The canonical request digest is the SHA-256 of sorted, compact JSON. Reusing a run ID
with a different request is an idempotency conflict. The observed candidate digest must
match before a run can pass.

The HMAC protects against accidental/request-level receipt forgery and cross-candidate
replay. It is not an OS security boundary against a fully hostile process running as the
same uid; that limitation is the same explicit same-host boundary described in ADR 0001.

### Evaluator state machine

```
request intent -> lease acquired -> candidate checked -> suite run -> evidence durable
       -> cleanup requested -> provider absence confirmed -> result finalized
```

The request intent is persisted before provisioning. Evidence is persisted before
cleanup is requested, but cleanup is structurally attempted even if evidence persistence
or execution fails. A result is:

- `passed`: exact candidate, every command exited zero, evidence is durable, and cleanup
  is confirmed absent.
- `failed`: the exact candidate ran and a deterministic command failed, with cleanup
  confirmed absent.
- `blocked`: candidate identity, execution, evidence, policy, or cleanup is uncertain.

Only `passed` sets `ready_for_human_approval=true`. Even then, the next action is the
existing unassigned human approval card, not release.

A cached report is reusable only while its named `evidence.json` still exists at the
owner-only run path and hashes to the recorded SHA-256. Missing, moved, symlinked, or
changed evidence raises an integrity error; it never replays a stale PASS.

### Infrastructure boundary

`oc-compute` owns the only Hetzner credential and exposes a separate eval-lease API with
a separate scoped bearer token. The agent sends an allowlisted request shape; it cannot
supply image, server type, region, SSH client keys, SSH host public key, cloud-init, user
data, labels, or arbitrary commands. Those values come from operator policy.

The eval lease store is separate from customer lease records. It writes the intent before
calling the provider, labels every VM as an engineering eval, enforces TTL and cost bounds,
and marks a known server destroyed only after delete plus inspect confirms absence. An
uncertain create with no server identity never treats eventually-consistent list absence
as proof; it stays `cleanup_pending` and is retried by reconciliation/alarm. Provider
errors are redacted before persistence or response.

The fixed eval image must expose SSH with the dedicated eval client key and the
operator-pinned host public key, include `git`, `bash`, and `sha256sum`, and provide the
operator-owned `/opt/opencomputer-eval/.venv`; candidate dependency installation is not a
fallback. The evaluator uploads only the bound bundle, performs setup/identity attestation
before candidate execution, checks commit and tree from remote output, and then runs one
hardcoded suite.
The API URL comes from trusted profile configuration, not request JSON, so the scoped
bearer token cannot be redirected by an untrusted task.

Local evaluation uses Linux bubblewrap, not directory cleanup as a substitute for a
sandbox. It unshares network, PID, user, IPC, and other namespaces; clears the environment;
drops capabilities; hides the operator home; mounts system and virtualenv files read-only;
and makes only the disposable candidate checkout writable. If bubblewrap or an active
virtualenv is unavailable, local evaluation blocks before running candidate code.

The source bundle is the executable candidate. Trusted Git generates the supplemental
artifact under an owner-only staging directory. It is hash-checked locally and bound as
evidence, but never uploaded beside remote candidate code and is not the runtime under test.

Maya may call this boundary, but Maya does not hold the raw Hetzner token. Remote eval is
off by default in the engineering profile. Live provisioning is an explicit operator
choice and remains subject to the configured cost ceiling.

## Rejected alternatives

- **Dynamic outer pipeline.** Rejected because a model could omit security, approval, or
  monitoring stages and make the safety proof task-dependent.
- **Raw Hetzner access from Hermes.** Rejected because prompt-influenced agent code would
  hold a broad cloud credential and select arbitrary bootstrap input.
- **Reuse customer provisioning.** Rejected because eval lifecycle, ownership, TTL,
  cleanup proof, and billing semantics are materially different.
- **Mark deleted after a successful cleanup response.** Rejected because provider absence,
  not request acceptance, is the cleanup invariant.
- **Evaluator-triggered release.** Rejected because it collapses independent evidence and
  human authorization into one compromised context.

## Consequences

Review spends more model budget but reduces correlated self-review. Ephemeral evaluation
adds provider and cleanup state that must be reconciled. In exchange, a PASS is tied to
an immutable candidate and a durable, cleanup-confirmed receipt rather than a worker's
summary. The human gate and production credential membrane remain unchanged.
