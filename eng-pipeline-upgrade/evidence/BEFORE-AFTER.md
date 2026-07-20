# NOW-06 Before / After / Proof

## 1. Compounding Memory

**BEFORE:** The original schema-v1 simulation row had no signed receipt and was
later removed by provenance hardening. Its old retrieval output was stale.

**AFTER:** Schema v3 requires the fixed production trust anchor and signed
receipt metadata. Two current signed incident lessons are committed.

**PROOF:** Exact Maya searches retrieve
`AUDIT-20260717-PROVENANCE` for `scripts/eng_lessons.py` and
`INC-APPROVAL-MANAGED-DENY-20260717` for `tools/approval.py`; `gateway/run.py`
returns none. See `now06-compounding-proof/README.md`.

## 2. Dreaming Isolation

**BEFORE:** Gallery profiles inherited global dreaming even when engineering
set `dreaming.enabled: false`.

**AFTER:** Explicit per-profile false vetoes both scheduling and execution;
missing overrides still inherit global behavior, preserving the main agent.

**PROOF:** Exact-candidate Maya run: 30 dreaming-plus-lessons tests passed.

## 3. Deployment Readiness

**BEFORE:** A branch candidate could be discussed without a deterministic,
signed, single-use activation chain.

**AFTER:** The release path binds exact merge SHA, deterministic wheel,
immutable manifest, offline signature, database backup, human approval, and
one-use token before zero-argument activation.

**PROOF:** The final merge and production report must contain wheel
reproducibility, signature, ledger, replay rejection, current/previous links,
rollback, health, and systemd evidence.

## 4. Credential and Scope Decisions

**BEFORE:** Router keys were inline in runtime YAML and the combined PR scope
made review boundaries unclear.

**AFTER:** The documented safe destination is profile-local
`TRYOPENCOMPUTER_API_KEY`; removal is ordered after non-secret resolution proof.
The interleaved rescue chain explicitly includes memory/review, release
hardening, and product-wide skill-discovery/tool-surface corrections. It stays
together for one release, with future work split by pipeline, global discovery,
and operations ownership.

**PROOF:** No credential value appears in committed changes or evidence.

## 5. Governance

**BEFORE:** Missing hosted CI and branch protection could be mistaken for
passed gates.

**AFTER:** GitHub billing/Pro and the explicitly deferred external operations
items remain named as unavailable, not passed.

**PROOF:** Final completion requires the local/Maya compensating gates and
retains the deferred list without an unqualified operations-complete claim.
