# ADR 0005 — Hermes Minimum Control Plane: Run Ledger, Worktree Lease, Runner Contract, Assurance Parent

**Status:** Proposed · **Date:** 2026-07-25 · **Deciders:** Phase A reconciliation (Opus orchestrator + 3 read-only Sonnet recon agents + first-hand Maya read-only receipt) · **Installed reality:** `14d50a84409473b7efd2a7fa5ff50ee2d2fae255` (local checkout branch `claude/ops-remediation-20260723`; Maya `/root/eng-work` branch `main`, same SHA) · **Gateway state at authorship:** `hermes-gateway=failed` since 2026-07-24T04:03:45Z (26h), `exit 77`, `release-manifest: REFUSE: runtime config digest mismatch`

> Load-bearing receipts re-verified against the live tree and the live host before proposal:
> the dispatcher's sole worker spawn is `oc -p <profile> --cli chat -q "work kanban task <id>"` and never names a model CLI (`hermes_cli/kanban_db.py:9561-9601`, `:9682-9692`); the single injection seam is the `spawn_fn` parameter (`:8581-8594`, call sites `:8860-8873` and `:8958-8969`); `task_runs` already exists as a per-attempt record with claim/heartbeat/outcome columns (`:1689-1716`); write transactions are `BEGIN IMMEDIATE` + CAS under WAL (`:61-68`, `:3298-3330`); `_ensure_git_worktree` takes **no** lock of any kind (`:6791-6818`); the kanban schema has no version constant and evolves by idempotent `CREATE TABLE IF NOT EXISTS` plus `_add_column_if_missing` (`:2837-3092`); `_worker_privilege_drop` fails closed as root on empty/unknown user but returns `None` — full privilege — when the map is absent (`:9245-9324`); the build stage is declared Codex at `profile_templates/engineering/skills/eng-pipeline/SKILL.md:38,43` but invokes `claude -p --model claude-opus-4-8` at `profile_templates/engineering/skills/eng-build/SKILL.md:98-104`; the planner acceptance grammar admits multi-path `scripts/run_tests.sh <paths> -q` criteria unchanged (`profile_templates/engineering/skills/eng-plan/SKILL.md:137-158`, regex evaluated against concrete Phase B criteria).

## Context

The engineering pipeline (ADR 0001) coordinates isolated stage workers through a gateway-embedded Kanban dispatcher. It has durable task cards, structured handoffs, bounded retry loops, a sandboxed evaluator, signed lessons, and a human-gated signed deploy. What it does **not** have is a durable record of the *external worker attempt* — the Claude Code or Codex session that actually does the work.

Four concrete consequences, each confirmed from source at `14d50a844`:

1. **No attempt identity.** `tasks.session_id` (`kanban_db.py:1650`) records an *originating* Hermes session, not the external worker's session. Nothing binds an attempt to the repo/base-SHA/spec digest it was launched against, so "may I resume this?" is unanswerable and is never asked.
2. **No single-writer guarantee on a worktree.** `_ensure_git_worktree` (`:6791-6818`) is a bare `subprocess.run(["git", ..., "worktree", "add", ...])` with no lock, no owner, no TTL. Two dispatchers, or one dispatcher and one human, can write the same branch. (Note the asymmetry: the *CLI* `-w` session path does take `git worktree lock` at `cli.py:1674`. The dispatcher path does not.)
3. **No runner contract.** The dispatcher spawns Hermes; Hermes reads a skill; the skill's prose names a CLI. Provider choice lives in a markdown sentence, is not validated, is not recorded, and cannot be enforced. This is the mechanism behind the declared-Codex/actual-Claude mismatch — not a stale doc, but the absence of any code that could have kept them in sync.
4. **Correctness and security are sequential peers.** They are independent (good) but serialized (slow), and nothing deterministically combines their verdicts; the combination is done by a coordinator LLM reading two receipts.

Two constraints bound any fix:

- **Manifest-bound runtime config.** `/root/.hermes/config.yaml` and the two engineering profile configs are digest-bound in every release manifest. Editing them stops the gateway at next start. This is not hypothetical — it is the *current* outage: the launcher verifies the manifest signature (`/opt/opencomputer/bin/launch-hermes-release.sh:34-37`) and refused three consecutive starts on 2026-07-24 with `REFUSE: runtime config digest mismatch: /root/.hermes/config.yaml`.
- **Prompt caching and core-tool footprint** (`AGENTS.md`). Nothing here may add a model tool, mutate a system prompt mid-conversation, or introduce a `HERMES_*` env var for behavioral config.

The governing principle from the implementation plan stands: **do not make Hermes more autonomous; make it more deterministic.**

## Decision

Add the smallest durable substrate that makes attempts, writers, runners, and assurance verdicts *facts in a database* rather than *claims in prose*. Four components, all inside the control plane's exclusive ownership boundary (`hermes_cli/kanban_db.py`, `hermes_cli/config.py`, the dispatcher spawn path, plus new modules).

### D1 — Extend `task_runs`; do not build a parallel ledger

`task_runs` is already, by its own schema comment (`kanban_db.py:1689-1695`), "a historical attempt record… a new row is created here" per claim, carrying `claim_lock`, `claim_expires`, `worker_pid`, `last_heartbeat_at`, `max_runtime_seconds`, `started_at`, `ended_at`, `outcome`, `summary`, `metadata`, `error`. It is ~60% of the required run ledger and it already participates in the module's WAL + `BEGIN IMMEDIATE` + CAS concurrency discipline.

**Decision:** add run-ledger fields to `task_runs` additively via the established `_add_column_if_missing` path (`kanban_db.py:2837-3092`), and put the *logic* (state machine, resume predicate, lease) in new modules that import `kanban_db`'s `connect()`/`write_txn()`. Rationale: reusing the proven writer-serialization is worth more than schema purity, and `kanban_db.py` is already 10,662 lines — new logic must not grow it further.

**Rejected:** a separate ledger DB (a second writer against the same task lifecycle, with no transactional relationship to task status — a correctness hazard, not an isolation benefit), and any append-only cryptographic ledger (explicitly out of scope; the signed-receipt primitives already in the tree cover the integrity requirement the MVP actually has).

### D2 — Freeze the run-record field schema

This schema is frozen by this ADR so tracing (dimension B03) can emit against it without rework. Field names are the contract; storage is `task_runs` columns unless marked otherwise.

| Field | Type | Source | Notes |
|---|---|---|---|
| `run_id` | INTEGER | existing `task_runs.id` | Ledger-local. The public string form is `run_<id>`. |
| `pipeline_id` | TEXT | **new column** | Groups all stages of one delivery. |
| `task_id` | TEXT | existing `task_runs.task_id` | Kanban card. |
| `stage` | TEXT | **new column** | `plan\|build\|assurance\|assurance_review\|assurance_security\|eval\|deploy\|monitor`. Distinct from the existing nullable `step_key`, which stays unused in v1 (`:1693-1695`). |
| `attempt` | INTEGER | **new column** | 1-based, monotonic per `(task_id, stage)`. |
| `run_state` | TEXT | **new column** | Control-plane vocabulary; see D3. |
| `prior_attempt_run_id` | INTEGER | **new column** | Non-null ⇒ this attempt is linked to a predecessor. |
| `input_identity` | JSON TEXT | **new column** | `{repository, base_sha, head_sha\|null, spec_sha256\|null, task_contract_sha256, instruction_bundle_sha256}`. |
| `runner` | JSON TEXT | **new column** | `{provider, model_alias, reasoning_effort, instruction_policy_version, external_session_id\|null}`. |
| `environment` | JSON TEXT | **new column** | `{worktree_lease_id\|null, sandbox_policy_ref\|null, capability_grant_ref\|null, network_policy}`. |
| `model_policy_version` | TEXT | **new column** | Version of the policy that authorized this runner. |
| `limits` | JSON TEXT | **new column** | `{runtime_seconds, cost_or_token_budget\|null, retry_budget}`. |
| liveness | — | existing `last_heartbeat_at`, `claim_expires`, `started_at`, `ended_at` | Reused as-is. |
| `outcome_handoff_sha256` | TEXT | **new column** | Digest of the sealed structured handoff. |
| `receipt_refs` | JSON TEXT | **new column** | Array of receipt paths/identifiers. |
| `failure_class` | TEXT | **new column** | Sanitized, closed vocabulary; see D7. |
| `retention` | JSON TEXT | **new column** | `{transcript_ttl_seconds, artifact_ttl_seconds}`. |

**Explicitly excluded from the ledger:** raw transcripts, prompt text, model output bodies, secrets, tenant/customer content. The ledger stores *digests and references*, never payloads. A test enforces this (see the Phase B test plan).

`task_runs.status` (legacy vocabulary `running|done|blocked|crashed|timed_out|failed|released`) is **not** repurposed. See D3.

### D3 — A new `run_state` column, not a rewrite of `status`

The legacy `task_runs.status` vocabulary and the control-plane vocabulary differ and serve different readers. Rewriting `status` would break existing Kanban consumers for no safety gain.

**Decision:** add `run_state` carrying the control-plane vocabulary. `status` is maintained as a deterministic *projection* of `run_state` so existing readers are unaffected. Only `run_state` transitions are validated.

Legal transitions (the state machine; anything not listed is rejected):

```text
(none)     -> queued                                  [create]
queued     -> running                                 [claim]
queued     -> cancelled                               [coordinator/human]
running    -> succeeded | failed | timed_out | cancelled
running    -> suspended                               [heartbeat lost / lease near expiry]
suspended  -> running                                 [resume, only if D4 predicate holds]
suspended  -> failed | expired | cancelled
failed     -> (terminal)                              [a retry is a NEW linked attempt, never a transition]
timed_out  -> (terminal)
cancelled  -> (terminal)
expired    -> (terminal)
succeeded  -> (terminal, sealed)
```

Three invariants the code enforces, not the prose:

- **Terminal states are immutable.** A second terminal mutation on a sealed run is rejected deterministically, not silently ignored.
- **Retry is never a transition.** `failed -> queued` does **not** exist. A retry is a new `task_runs` row with `attempt = n+1` and `prior_attempt_run_id` set. This is what makes "did we resume stale context?" auditable.
- **Every transition records actor and reason** into the existing `task_events` table (`kanban_db.py:1680-1687`), which already carries `run_id`.

Projection to legacy `status`: `queued→running` (pre-claim rows are not written until claim, preserving current behavior), `running→running`, `suspended→running`, `succeeded→done`, `failed→failed`, `timed_out→timed_out`, `cancelled→released`, `expired→released`.

### D4 — Resume predicate: exact identity or a linked fresh attempt

Hermes may resume an external session **only** when *all* of the following match exactly between the prior attempt and the proposed continuation:

`stage`, `input_identity.repository`, `input_identity.base_sha`, `input_identity.head_sha` (when the stage produces a head), `input_identity.spec_sha256`, `input_identity.task_contract_sha256`, `input_identity.instruction_bundle_sha256`, `environment.capability_grant_ref`, `environment.sandbox_policy_ref`, and a currently-valid (unexpired, owned) worktree lease and external session reference.

Any mismatch, any null on a field the stage requires, or any expired lease ⇒ **create a linked fresh attempt** carrying a structured summary of the prior attempt. Never resume and hope the model notices the drift.

The predicate is a pure function of two records. It is testable without a worker, a network, or a model — which is why it is the first thing Phase B builds.

### D5 — Worktree lease: one writable owner per (repository, branch)

New table `worktree_leases`:

| Column | Notes |
|---|---|
| `lease_id` | TEXT PK |
| `repo_root`, `branch`, `worktree_path` | The resource. Uniqueness is on `(repo_root, branch)`. |
| `owner_run_id` | INTEGER, FK-by-convention to `task_runs.id` |
| `mode` | `write` (leased, exclusive) or `read` (baseline/detached worktrees, non-exclusive) |
| `acquired_at`, `expires_at`, `released_at`, `release_reason` | Lifecycle |

Rules, all enforced in code:

- Acquisition is a `write_txn` (`BEGIN IMMEDIATE`) insert with a unique constraint on `(repo_root, branch)` where `released_at IS NULL`. SQLite's WAL writer serialization makes the second concurrent acquirer lose deterministically — the same mechanism the dispatcher already relies on for task claims (`kanban_db.py:61-68`).
- A second writer acquisition on a live lease is **denied and audited**, never queued silently.
- Using an expired or released lease to write is denied. Expiry is evaluated at use, not by a sweeper, so a stopped gateway cannot leave a lease permanently valid.
- **Release is ownership-checked:** a run may only release a lease whose `owner_run_id` is itself. Cross-release is denied.
- `_ensure_git_worktree` (`:6791-6818`) is called *only* after a lease is held. The lease is the gate; git's own `worktree lock` is not sufficient (it is advisory and the dispatcher path never sets it).

Read-mode leases exist so the eval harness's disposable baseline worktrees and `eng-build`'s detached baseline (`eng-build/SKILL.md:55,65`) do not contend with the executor's write lease on the same repo.

### D6 — Explicit runner contract; provider is validated, recorded, and enforced

**This is the correction to the declared-Codex/actual-Claude mismatch, and it is a structural fix rather than a text edit.**

The mismatch exists because provider choice is a sentence in `eng-build/SKILL.md:98-104`, and no code layer could have detected the drift. Editing that sentence alone would leave the same defect in place with a different value.

**Decision — three parts:**

1. **Introduce a runner policy** (versioned, in `config.yaml` under `kanban`, never `.env`): allowed `{stage → provider, model_alias, reasoning_effort, instruction_policy_version}` tuples. Every dispatch resolves its runner from policy and writes the resolved tuple plus `model_policy_version` into the run record. A dispatch whose resolved provider is not in policy is **blocked, not defaulted**. No silent provider fallback exists anywhere in the path.
2. **Set the executor policy value to `claude` for now**, matching what actually runs, and correct `eng-pipeline/SKILL.md:38,43` to match. The declared contract and the executed reality become identical *and* machine-checked.
3. **Keep `codex` a valid policy vocabulary term that is rejected at dispatch** until a separate, evidenced enablement task lands.

**Why not simply switch the executor to Codex now** (the other coherent option): it would conflate a contract correction with a new, untested execution path — Codex reports no cost anywhere in this repo, so a Codex leg is *unmeasured* rather than free; its auth and sandbox posture for an untrusted build stage is unproven here; and the gateway is down, so none of it can be verified live. Correcting the contract is cheap and verifiable today; changing the provider is a funded decision that deserves its own evidence. **This choice is operator-reversible**: flipping the policy value plus a Codex adapter is the whole change, once the enablement evidence exists.

Where router validation of a model alias requires a dependency that is unavailable at implementation time, Phase B ships a **fail-closed interface plus a test seam** and reports the external blocker. It does not ship an unchecked fallback.

**Adapter boundary.** The adapter is the thing that assembles a worker invocation and persists its identity. Insertion point is the existing `spawn_fn` seam (`kanban_db.py:8581-8594`) — one parameter, three call chains (`hermes_cli/kanban.py:2596`, `plugins/kanban/dashboard/plugin_api.py:2007`, `gateway/kanban_watchers.py:1032`). Tracing's W3C `traceparent` injection (dimension B04) attaches at this same seam, via a narrow contract the adapter calls; tracing does not write the spawn path itself.

### D7 — Assurance parent with deterministic synthesis

One `assurance` parent task with two children — correctness review and security review — modeled on the existing `task_links` parent/child table (`kanban_db.py:1666-1670`). Both children are fresh contexts, read-only, bound to the *same* `input_identity` (repository, base_sha, head_sha, spec_sha256, build-handoff digest).

Synthesis is a pure function over two child receipts, not an LLM judgement:

| Correctness | Security | Result |
|---|---|---|
| valid PASS | valid PASS | **PASS** |
| any | REJECT or BLOCKED | **BLOCKED** (security veto is dominant) |
| REJECT/BLOCKED | any | **BLOCKED** |
| valid PASS | missing / invalid / unparseable receipt | **BLOCKED** + escalate |
| missing / invalid receipt | any | **BLOCKED** + escalate |
| receipt bound to a different SHA/spec than the parent | any | **BLOCKED** + escalate |

Individual findings are preserved verbatim in the parent's handoff. They are never washed into a summary sentence. Disagreement is an escalation, never a vote and never a silent downgrade.

`failure_class` is a closed, sanitized vocabulary so a failed run never leaks content into the ledger: `input_mismatch`, `lease_denied`, `lease_expired`, `policy_rejected`, `runner_unavailable`, `budget_exhausted`, `timeout`, `heartbeat_lost`, `receipt_invalid`, `receipt_missing`, `security_veto`, `evaluator_unavailable`, `internal_error`.

### D8 — Handoff schema; raw transcripts are never the interface

A structured handoff is the only normal inter-stage interface. Frozen field set:

```yaml
handoff_version: 1
run_id: <int>
stage: <stage>
input_identity: {…}            # byte-identical to the run record's
decision: PASS | REVISE | REJECT | BLOCKED
outputs: {…}                   # artifact references, never bodies
evidence: [{kind, ref, digest}]
known_limitations: [<string>]
next_allowed_action: <stage or terminal>
content_digests: {…}
```

Raw transcripts are retained separately under `retention.transcript_ttl_seconds`, are never copied into a handoff, and are never a resume mechanism. A test asserts no raw-transcript field appears in any public handoff or run-record surface.

### D9 — Sandbox and tracing posture (inherited, restated so it is enforceable)

- **Bubblewrap remains the evaluator baseline.** It fails closed when unavailable.
- **AgentOS is not adopted as a security boundary.** Its own source documents a host-process escape defect and it cannot run real CPython/native builds. The *permission-model pattern* is worth borrowing; the boundary is not.
- **Traces are diagnostic telemetry, never release evidence.** Receipt validation must reject trace data as a receipt. Traces are agent-writable; accepting them as evidence would invert the evidence hierarchy.

## Consequences

**Positive.** Attempt identity, writer exclusivity, provider identity, and assurance verdicts become deterministic and queryable. Resume becomes a decision with a defensible answer. Tracing gets a frozen field set to emit against. The declared pipeline contract stops lying. The lease work is built on the same transactional primitive that already serializes task claims, so it inherits proven behavior rather than inventing it.

**Negative / accepted costs.** `task_runs` grows ~12 columns; the projection between `run_state` and legacy `status` is duplicated state that must be kept consistent (mitigated by making `status` a computed projection with a test). `kanban_db.py` gains schema but not logic. The runner policy adds a config surface that must be documented in `config.yaml`, not `.env`.

**Deliberately not decided here.** Customer-data learning (needs the OC-4 capability matrix); sandbox policy *content* (needs OC-7 dimensions C03–C07 to define what a policy is before it can be referenced by ID); Neuron's visual contract; any deployment or activation.

## The P1 worker-isolation split — what this ADR does and does not touch

Three distinct things, routinely conflated. Only the first is in scope.

1. **Source hardening — already landed, preserve it.** `_worker_privilege_drop` (`kanban_db.py:9245-9324`) fails closed as root when the config cannot be loaded, when a mapped username is blank, or when the mapped user does not exist. `assert_worker_uid_map_profiles` (`:10482-10513`) raises when *every* map key names a non-existent profile and logs `SECURITY:` on partial mismatch, called once per process from `dispatch_once` (`:8494-8507`, `:8539`). Phase B must not regress any of this. The lease builds *on top of* a correctly-dropped uid.

2. **Live absence — confirmed by first-hand read-only receipt, not inherited.** `kanban.worker_uid_map` is `None` in all three live configs on Maya; `ocworker` exists (uid 996, gid 987) and unused; `/root/.hermes/kanban.db` is already `root:ocworker` mode `rw-rw----`, i.e. the filesystem was prepared for an isolation that was never switched on. With the map absent, `_worker_privilege_drop` returns `None` at `:9293-9294` and the untrusted build stage runs with the dispatcher's full privilege. **This is a live exposure.**

3. **The live fix is a signed, human-gated operation outside this ADR.** It is a *runtime config* change to manifest-bound paths, and therefore requires prepare → sign → stage → approve → activate with the offline Ed25519 release key. This ADR proposes no agent config write and makes no claim that the live fix is active.

Two recovery facts established during Phase A that the recovery operator needs:

- **The `14d50a844` release was the P1 remediation release and was destroyed before it activated.** Its manifest (`created_at 2026-07-24T04:00:52Z`) records `rollback_reason: "P1 worker isolation release… 078a9241 supports engineering:ocworker"`. Its expected digests are `/root/.hermes/config.yaml = 3f977163…` and `profiles/engineering/config.yaml = e9376d99…`. Neither digest exists on the host among the config files searched.
- **The clobber direction is now established.** Both `/root/.hermes/config.yaml` and `/root/.hermes/profiles/engineering/config.yaml` are byte-identical (`sha256 15ad9fd5…`, size 9362, mtimes 11 ms apart at 2026-07-24T04:03:00Z). The surviving content has 21 top-level keys **and** an `engineering_eval` block — i.e. it is the *engineering profile* config written over both paths. A genuine root config has ~80 top-level keys (per `/root/gateway-incident-20260725/config.yaml.CANDIDATE-from-20260717`). **The root config's content is what was lost**, not the profile's.
- **Recovery hazard:** the 2026-07-17 candidate carries `worker_uid_map: {swe-oc: ocworker}`, and no `swe-oc` profile is installed (installed: deep-research, engineering, engineering-ops, finance, knowledge-work, legal, marketing, sales, security). Restoring it verbatim yields an all-phantom map, which `assert_worker_uid_map_profiles` correctly treats as fatal — the dispatcher would refuse to dispatch. It must be corrected to `{engineering: ocworker}` before signing.

## References

- `eng-pipeline-upgrade/HERMES-CONTROL-PLANE-IMPLEMENTATION-PLAN-20260725.md` — the program this ADR realizes.
- `eng-pipeline-upgrade/GROK-ARCHITECTURE-RESEARCH-SYNTHESIS-20260725.md` — external pattern evidence.
- `eng-pipeline-upgrade/evidence/CLAUDE-ACTIVE-EVAL-SANDBOX-TRACING-INVENTORY-20260725.md` — concurrent-stream ownership boundary.
- `eng-pipeline-upgrade/evidence/CLAUDE-HERMES-CONTROL-PLANE-PHASE-A-RECONCILIATION-20260725.md` — the receipts behind every claim above.
- `eng-pipeline-upgrade/evidence/CLAUDE-HERMES-CONTROL-PLANE-PHASE-B-TEST-PLAN-20260725.md` — the test-first plan that implements this ADR.
- ADR 0001 (engineering agent, two membranes), ADR 0003 (dynamic review and ephemeral evals), ADR 0004 (ops→Linear incident intake).
