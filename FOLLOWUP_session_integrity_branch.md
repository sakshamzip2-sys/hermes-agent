# Follow-up: integrate `oc-org/fix/session-integrity-cluster` — ✅ LANDED

**Status (2026-07-04, later the same day):** DONE. The two commits were hand-landed onto
current `oc-org/main` (not blind-merged), hardened after an adversarial review, migration-tested
against copies of Maya's live DBs, and deployed to Maya as 0.18.7. The source branch
`fix/session-integrity-cluster` has been deleted from oc-org.

## What landed (commits on oc-org/main)
- `ae806baf5` (cherry-pick of `1d6d8a005`) durable inbound-message dedup + spine/schema/concurrency hardening
- `819087319` (cherry-pick of `df03ac4a6`) perms on remaining stores + multi-worker dedup test
- `9b66f8fbb` legacy v17→v18 migration test seeded with duplicate rows
- `6f4f811c2` post-review hardening: UNIQUE index scoped to `active = 1` (compaction-safe) +
  companion lookup index; v18a failure withholds the version bump (retry at next open);
  add_message plain-INSERT fallback when the index is absent
- `5ac927919` chokepoint fails open unless the store answers exactly `True`
- `fb9462ce0` chokepoint drop/run/fail-open tests
- `e9be73f43` version bump 0.18.7

## Migration-test cycle that gated the deploy
1. Local: legacy-shaped DB (non-unique index, seeded duplicate rows) → reopen → dedupe kept
   MIN(id), non-duplicates intact, UNIQUE index, version bump. (tests/test_session_integrity_cluster.py)
2. Maya copies: all 6 live state.db snapshots (92MB main incl. 228 sessions / 12219 messages)
   migrated v14/v17 → v18 with integrity_check=ok, fk 0, 0 rows lost, reads intact.
3. Full suite on branch vs identical run on main: no new failures.
4. Live deploy with pre-backup (`/root/backups/session-dbs-premigration-20260704-043833*`)
   and code rollback tarball (`/root/hermes-rollback-0.18.6-20260704-044312.tar.gz`).
   All 6 live DBs verified v18 + UNIQUE(active=1) index + integrity ok post-deploy;
   deployed bytes md5-matched the branch. Merged fast-forward: oc-org/main = fb9462ce0.

## Remaining fleet gap (recorded, deliberately out of this task's scope)
LMI (100.119.37.107) and Sameeksha (100.87.192.67) still run 0.17.1 / schema v17 — the
user scoped this task to Maya. Migrating them requires the same cycle: backup DBs first,
run the copy-harness against their snapshots, then deploy 0.18.7+ from oc-org/main.

## Notes for the future
- The UNIQUE dedup index is deliberately **partial on `active = 1`**: archive_and_compact
  re-inserts retained rows with the same platform_message_id as their archived copies.
  An unscoped UNIQUE index aborts compaction (silently — the caller swallows it).
- `idx_messages_pmid_lookup` (non-unique, all rows) serves `has_platform_message_id`,
  so a redelivery arriving after compaction is still recognized as handled.
- v18a failure must NEVER bump schema_version (add_message would brick on the missing
  index; it now also falls back to plain INSERT defensively).
