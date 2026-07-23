# ADR-0004: Ops→Engineering incident flow with coordinator-owned Linear intake

- Status: accepted
- Date: 2026-07-23
- Extends: ADR-0001 (board-of-record, two membranes), docs/engineering-pipeline.md
- Decision owner: engineering coordinator architecture session (Fable), 5-seat review panel
  (SRE, platform, developer-productivity, adversarial verifier, security)
- Working artifacts: `eng-pipeline-upgrade/ops-linear-run-20260723/` (workspace root):
  decision-memo.md, panel-findings.md, research-public-sources.md, recon-*.md

## Context

Production incidents today travel a Kanban-only lane: the external monitor (GitHub
Actions + Cloudflare Worker, off Maya's failure domain) alerts; `eng-monitor` grades a
signed receipt; the coordinator mints an incident card (`INCIDENT-CARD-ATTESTATION`);
`eng-incident` sanitizes and hands a fixed text contract back to the coordinator, which
routes a fresh bounded fix chain. Three hardening gaps are documented in
docs/engineering-pipeline.md: the 2-per-component-per-24h incident cap, the monitor
close, and the incident schema are enforced by skill prose, not engine code. There is
no human-visible incident intake surface: Linear is only a generic one-way task mirror
(`scripts/linear_kanban_bridge/`). `engineering-ops` runs with
`platform_toolsets.cli: [terminal, no_mcp]` and is the sole production-credential
holder; that membrane must not widen.

## Alternatives considered

- A. Kanban-only (status quo): no human-visible intake surface. Rejected.
- B. Ops writes to Linear via the broad Linear MCP: violates the ops `no_mcp`
  membrane; puts a workspace-writable SaaS credential one hop from untrusted
  production logs (OWASP LLM01). Rejected outright.
- C. Ops files a validated incident record on the board; the engineering
  coordinator's bridge mirrors it to Linear. **Chosen.**
- D. Dedicated narrow Linear credential for ops (`issues:create` scope,
  `actor=app`): constructible (Linear supports scoped keys; app actors cannot hold
  admin), but no true write-only key exists — any key reads some workspace data —
  and the credential would sit inside the prod-credential membrane. Not narrower
  than C, which gives ops zero new capability. Rejected under the "demonstrably
  narrower" test.
- E. Linear as source of truth: violates board-of-record; previously rejected by
  the team ("two editable authorities WILL drift", eng-pipeline-upgrade/07-deferred-
  triggers.md). Rejected.

Public-source grounding (full links in research-public-sources.md): Google SRE
(role separation, pages-vs-tickets, alert-fatigue budgets, mitigate-first), Azure
Well-Architected (designated closure authority, guarded auto-remediation), PagerDuty
(`dedup_key` open/resolved semantics; unsure→higher severity), Linear official docs
(scoped keys, `actor=app`, **no documented idempotency key on issue creation** —
dedup must be engineered locally), OWASP LLM01/LLM05 (logs are indirect injection;
LLM output is untrusted input downstream).

## Decision

Option C, with the trust model revised by the security review:

### Trust model (the load-bearing part)

The ops-side validator is **UX and first-line filtering, not a trust boundary**.
Cross-task kanban comments are unrestricted, so any plaintext marker is forgeable by
any worker; a sha256 over canonical JSON is an integrity checksum, not authenticity.
Authority therefore lives coordinator-side: before any Linear write, the bridge
**independently re-derives** everything from engine facts — schema + closed enums,
redaction (`agent/redact.py`, `force=True`) plus a topology deny-scan, the
coordinator `INCIDENT-CARD-ATTESTATION` on the card, the per-component cap
recomputed from board history, and sidecar-authoritative dedup. Card markers
(`INCIDENT-RECORD-V1`, `LINEAR-ISSUE-LINK`) are never read as authority by any
decision path. Root-level on-host forgery is out of scope, consistent with the
system's documented posture ("resists a lazy/lying monitor, not root tampering").

### Components

1. **Incident schema v1** (`hermes_cli/incident_schema.py` + `incidents/components.yaml`):
   versioned canonical JSON. `component` and `symptom_class` are closed enums from a
   fixed registry (unknown → reject; normalized casefold/trim). Structured
   `impact {customer_facing, security, data_loss, scope}` computes a severity floor —
   the classifier may raise severity, never drop below the floor (default-to-higher).
   `deployed_identity` (hex-validated SHA + digest) is bound at evidence-capture time.
   Free text exists ONLY in `symptom_facts[]` (≤5×≤300 chars) and
   `suspected_cause.hypothesis`; both are length-capped, redacted, instruction-scanned
   fail-closed (uncertain → field dropped, enums survive). `incident_id` =
   sha256(component | symptom_class | release_sha | occurrence) with PagerDuty-style
   open/resolved semantics — no time window; a new occurrence id is minted only after
   the prior record for the same base key reaches `resolved`. Lifecycle
   `open → mitigated → resolved`; ops can never set `resolved` (closure authority =
   coordinator/human, per Azure guidance). Hash is computed AFTER redaction of the
   canonical form, so downstream forced redaction is a verified no-op.

2. **Atomic filing verb** (`hermes_cli/kanban_incident.py`, CLI `incident-file` /
   `incident-validate`): zero-data-argv (payload never on argv; the draft record is
   read from the invoking worker's own card context). One transaction
   (`BEGIN IMMEDIATE`) performs validate → redact → hash → **file-if-under-cap** →
   write final record comment + task_event. `incident-validate` is a non-mutating
   dry-run. There is no standalone externally-trusted `check-cap` (TOCTOU). The cap
   (≥2 open chains per component per sliding 24h → `escalate_human`) counts per
   component regardless of symptom_class churn. This closes hardening gaps #1 and #3
   with engine code.

3. **Bridge incident mode** (`scripts/linear_kanban_bridge/`): a separate sync path
   (own state machine `pending|created|updated|failed|skipped`), not a branch in the
   status-keyed `sync_task`. Order of operations per incident: independent
   re-validation (above) → sidecar reserve (`BEGIN IMMEDIATE`) → pre-create search of
   Linear for the incident-id marker (backstop against create/crash duplicates; Linear
   has no idempotency key) → create/update ONE issue → finalize sidecar mapping →
   upsert a single display-only `LINEAR-ISSUE-LINK` comment on the card. Linear outage
   is non-destructive: records stay `pending` with bounded exponential backoff
   (respecting RATELIMITED) and a dead-man flag when pending exceeds a threshold.
   Severity escalation on update re-runs SEV1 actions (re-page, urgent priority).
   An orphan sweep reconciles issues whose boards were archived. SEV4 records are
   suppressed from issue creation until recurrence threshold (3 per component per
   sliding 24h) but always counted durably; suppressed counts surface in a periodic
   per-component digest issue, so suppression is never invisible.

4. **Linear issue shape**: routed by a hard `component → project` mapping (closed
   dict; never the prose classifier). Title `[SEV{n}] {component}: {symptom_class} —
   {sha8}`. Body is a fixed key:value template from validated fields only — free text
   code-fenced as untrusted data (Linear magic-words like "Fixes X" must not act) —
   plus the literal lookup command (`oc kanban show <card>`) and the mandatory
   disclaimer: "Read-only mirror — comments here are not monitored; track/resolve at
   the linked Kanban card." Severity sets both a `severity:SEVn` label and Linear's
   native priority. Forbidden in the body: hostnames, IPs, ports, file paths,
   usernames, env-var names, raw log lines, stack traces (topology deny-scan).

5. **Severity routing** (skill text): SEV1 — page via existing external monitor
   channel + full pipeline chain + urgent issue; SEV2 — issue + coordinator triage
   (runbook-or-pipeline); SEV3 — issue + bounded triage; SEV4 — record, suppress,
   digest. Unsure → higher.

6. **Runbook registry scaffolding** (`incidents/runbooks.yaml` + validation):
   entries carry static argv (no `sh -c`, no templating of record fields), typed/enum
   params only, preconditions, bounded timeout, health verification, rollback
   behavior, receipt format, per-runbook cap, signing + enabled flags. **Ships with
   zero enabled runbooks and no execution wiring**; `proposed_mitigation_class=
   runbook:<id>` must reference a registry entry or validation fails. A runbook is
   never a path around the human deploy-approval gate.

### Ownership (unchanged)

Ops detects/classifies/sanitizes/files (on the coordinator-created incident card —
ops gains no card-creation capability). Coordinator validates/triages/routes and owns
the Linear bridge. Linear records visibility only. Kanban owns execution and
approval. The human owns irreversible decisions; the deploy gate is untouched.

## Panel reconciliation

Every BLOCKER was accepted and folded in: single atomic file-if-under-cap verb
(SRE, adversarial, platform); validator-owned then bridge-re-derived cap as the one
authoritative loop guard (SRE, security); SEV4 durable counters + digest (SRE,
adversarial, security); closed component/symptom_class enums (adversarial, security);
post-redaction hashing (platform); zero-data-argv literal allow entry (platform);
reserve → pre-create-search → create → finalize ordering (adversarial); marker
non-authority + guard tests (security, platform); topology deny-scan + strong
redactor on the incident path (security); runbook static-argv invariants (security);
read-only disclaimer + hard project routing (dev-productivity); named required tests
written with the implementation (adversarial).

## Accepted risks

- On-host root compromise can forge any artifact; unchanged from the existing
  system posture and out of scope.
- The bridge runs inside the engineering profile whose MCP reach is broad; bridge
  compromise ≈ engineering-profile compromise, unchanged from today. Mitigated by
  building Linear bodies exclusively from validated fields.
- Linear (third-party SaaS) sees component names, severities, release SHAs, and
  capped sanitized free text; judged acceptable, everything else scrubbed.
- Severity auto-classification can misgrade within the floor; mitigated by
  default-to-higher, coordinator re-triage, and postmortem revisit.
- `LINEAR-ISSUE-LINK` write-back relaxes the bridge's historical "never writes to
  Kanban": accepted as a single upserted display-only comment that is input to
  nothing (test-enforced).

## What this ADR does NOT change

The 8-stage pipeline, the human deploy-approval card, the signed release path, the
ops credential membrane (`[terminal, no_mcp]` retained verbatim), monitor receipt
authentication, and Linear's non-authority over dispatch/approval/deploy/monitor.
