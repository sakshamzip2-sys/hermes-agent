# Follow-up: integrate `oc-org/fix/session-integrity-cluster`

**Status (2026-07-04):** branch PRESERVED (not deleted, not merged). It carries 2 unique commits of
genuine security/robustness work that is NOT in `oc-org/main`, but it is **572 commits behind main**
and one commit adds a **schema migration on live data**, so it cannot be safely blind-merged into the
just-deployed customer main. This is a scoped follow-up, not a stale branch to delete.

## The 2 commits (both by saksham, 2026-07-02)
- `1d6d8a005` fix(session-integrity): durable inbound-message dedup + spine/schema/concurrency hardening
- `df03ac4a6` fix(session-integrity): finish deferred items — perms on remaining stores + multi-worker dedup test

## What they add (verified genuinely missing from current main)
1. **Uniform owner-only DB permissions (LOW-RISK, no migration).** A shared `tighten_db_permissions(path)`
   helper in `hermes_state.py` that `chmod(0o600)`s each SQLite store + its `-wal`/`-shm` sidecars
   (they hold transcript content: prompts, tool payloads, replies). Called after connection-open in
   ~8 stores: state.db, kanban.db, spend_tracker, verification_evidence, and the oc_runs/oc_agents/
   oc_teams/oc_flow plugin spines. **main has 0 chmod hardening in hermes_state.py.**
   - Urgency on Maya: LOW — Maya is single-tenant root-only, so there are no other local users to read
     the files. This is defense-in-depth (matters most on shared/multi-user hosts), not a live leak.
2. **Durable DB-level inbound-message dedup (HIGHER-RISK, schema migration).** main already has a
   NON-UNIQUE `idx_messages_platform_msg_id`; the branch promotes it to UNIQUE and adds a migration
   that DEDUPES existing rows, DROPS the old index, and RECREATES it UNIQUE. This makes the DB the
   authoritative guard against duplicate inbound-message user turns across worker restarts (main's
   dedup is in-memory per-adapter only). **The migration must be tested against a DB that already
   contains duplicate (session_id, platform_message_id) rows before any production deploy** — a bad
   dedupe/drop/recreate on Maya's live session data could corrupt conversations.

## Why not now
- 572-behind → `git merge` produces conflicts in ≥5 files including schema-sensitive `hermes_state.py`.
- The dedup migration touches live customer data; it needs its own migration test + careful deploy.
- 0.18.5 was just deployed to Maya; this warrants its own review + deploy cycle, not a rushed graft.

## Recommended integration plan (one scoped follow-up)
1. Re-apply the two changes onto CURRENT main by hand (do not blind-merge the 572-behind branch):
   a. Add `tighten_db_permissions` + its ~8 call sites (mechanical, low-risk).
   b. Re-apply the UNIQUE-index promotion + migration, renumbered to main's current schema version
      (main's migrations reach ~v16; the branch's "v18" numbering predates the fork sync — reconcile).
2. Add a migration test: seed a DB with duplicate (session_id, platform_message_id) rows, run the
   migration, assert dedupe + UNIQUE index + no data loss on non-duplicate rows.
3. Full suite ⊆ baseline, then deploy to Maya via oc-vm-deploy with the backup/rollback flow, and
   verify the migration ran and existing conversations are intact.
4. Then delete the branch.

Do NOT delete `oc-org/fix/session-integrity-cluster` until this lands — it is the only copy of this work.
