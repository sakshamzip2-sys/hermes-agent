---
name: skills-manage
destructive: true
description: >-
  Use when the user wants to inspect, show, or manage an individual skill such
  as xlsx rather than run it or manage bundles. Confirm before deleting a skill
  or its files.
---

# Skills management

Manage individual skills via `skills_list` / `skill_view` / `skill_manage`.

- List / view: `skills_list`, `skill_view(name=...)` (read-only).
- Create / edit: `skill_manage(action="create"|"patch"|"edit", ...)`.
- DELETE (destructive): `skill_manage(action="delete"|"remove_file", ...)`
  removes a skill or its files. Confirm the exact skill first; the system also
  gates deletion via the approval card.

## Skills hub (terminal: `hermes skills ...`)
- Browse / search the registries: `hermes skills browse`, `hermes skills search <q>`
  (read-only).
- List installed / list your edits: `hermes skills list`, `hermes skills list-modified`.
- Audit installed hub skills: `hermes skills audit` (read-only re-scan).
- Snapshot config: `hermes skills snapshot export|import` (export/import skill setup).
- INSTALL a skill from the hub: `hermes skills install <name>`.
- UNINSTALL a hub skill (destructive): `hermes skills uninstall <name>`. Confirm first.
- Restore official optional skills: `hermes skills repair-official` (use `--restore`
  to overwrite local edits; confirm because it can clobber your changes).
