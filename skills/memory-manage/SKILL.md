---
name: memory-manage
destructive: true
description: >-
  Use when the user wants to inspect or edit the agent's long-term memory,
  including asking what it can remember, saving a note, forgetting or removing
  a note such as an address, or resetting memory. Confirm before removing an
  entry or resetting memory.
---

# Memory

Manage long-term memory via the `memory` tool.

- Recall / read: `memory(action="recall"|"read", ...)` (read-only).
- Save: `memory(action="save", ...)`.
- REMOVE (destructive): `memory(action="remove", ...)` deletes an entry.
  `hermes memory reset` erases everything (MEMORY.md + USER.md). Confirm the exact
  target first; the system also gates removal via the approval card.

## Provider configuration (terminal)
- Show the current provider config: `hermes memory status` (read-only).
- Configure / switch the memory provider: `hermes memory setup` (interactive
  selection across the supported providers, e.g. honcho and others). This changes
  where long-term memory is stored, so confirm before switching.
