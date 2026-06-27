---
name: status-ledger
description: |
  A durable plaintext STATUS.md ledger that the next run inherits, the one piece of loop state
  that survives a fresh context. Keeps a single repo-root task map in four fixed sections: Done,
  In progress, Next, and Never touch (off-limits). BEFORE a long-running or looped turn: read the
  ledger (especially Never touch). AFTER meaningful progress: update it. Distinct from
  project-memory (a dated narrative log) and reset-safe-memory (session handoff) - this is the
  live, single task map with an off-limits guardrail, so an autonomous /goal or cron loop that
  wakes with no chat history knows what is done, what is next, and what it must not touch.
  Triggers: "STATUS file", "status ledger", "what's done / next", "resume the loop", "task map",
  "mark never-touch", "off-limits", "what should the loop pick up next".
version: 1.0.0
metadata:
  opencomputer:
    tags: [continuity, loop, task-state, resume, brakes]
    related_skills: [project-memory, reset-safe-memory, llm-wiki]
---

# Status Ledger

A model forgets when a run ends. The chat dies, the context clears, the next run wakes knowing
nothing. The only thing it inherits is what you wrote to disk. `STATUS.md` is that file: one
plaintext task map at the repo root (or a `--dir`), with four canonical sections in fixed order.

```
# STATUS
## Done
## In progress
## Next
## Never touch (off-limits)
```

## The protocol

- **Before** a long-running or looped turn: read `STATUS.md`. Treat **Never touch** as hard
  off-limits (paths, branches, services the loop must never write).
- **After** meaningful progress: move items toward Done and add what is Next. The file is the
  handoff note waiting on the desk at 9am, not a log of everything that happened at 3am.
- Keep it terse. One bullet per task. This is a task map, not a transcript.

## The helper

`scripts/status.py` is stdlib-only and keeps the file canonical so edits never corrupt it:

```
python scripts/status.py init   [--dir DIR]                 # scaffold the 4 sections (refuses overwrite)
python scripts/status.py add    --section next "<task>"     # append a bullet (idempotent)
python scripts/status.py move   --to in-progress "<match>"  # relocate a bullet by substring
python scripts/status.py done   "<match>"                   # shortcut for move --to done
python scripts/status.py show   [--dir DIR]                 # print the ledger for a resuming loop
```

Section keys: `done`, `in-progress`, `next`, `never-touch`. Items in **Never touch** are never
moved by `done`/`move` unless matched explicitly, so the off-limits guardrail cannot be cleared
by accident.

## When to use which memory

- **status-ledger** (this): the single live task map a loop reads to decide its next move.
- **project-memory**: a dated, append-only narrative of decisions that travels with the repo.
- **reset-safe-memory**: operator/session handoff across a context reset.
