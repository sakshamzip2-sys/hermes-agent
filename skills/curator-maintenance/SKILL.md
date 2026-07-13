---
name: curator-maintenance
destructive: true
description: >-
  Use when the user wants to inspect, maintain, or clean up the skill library,
  including curator status, pinning, archiving, pruning, and restoring skills.
  Confirm before curator runs, pruning, or archiving.
---

# Curator maintenance

Manage the skill library via `hermes curator` (terminal) / curator tools.

- Status / list-archived: read-only, run autonomously.
- Pin / unpin: `hermes curator pin|unpin <skill>` (reversible).
- Restore: `hermes curator restore <skill>` (brings an archived skill back).
- ARCHIVE / PRUNE / RUN (destructive or consequential):
  `hermes curator archive <skill>`, `hermes curator prune`, `hermes curator run`.
  These remove/relocate skills or spend aux-model budget. Name what will change
  and confirm first; the system also gates these via the approval card.
- Pause / resume the curator: `hermes curator pause|resume` (low-risk).

## Backup / rollback (terminal)
- Take a manual snapshot: `hermes curator backup` (tar.gz of ~/.hermes/skills/,
  safe and reversible).
- ROLLBACK (destructive): `hermes curator rollback` restores ~/.hermes/skills/ from
  a snapshot, OVERWRITING the current skills. Name the snapshot and confirm first.
