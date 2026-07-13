---
name: cron-scheduling
destructive: true
description: >-
  Use when the user wants to schedule, automate, list, pause, resume, stop, or
  delete recurring or timed tasks, including running a backup or report every
  day, every morning, or at a specific time such as 9am. Covers the full cron
  set. Confirm before deleting a job.
---

# Cron scheduling

Manage scheduled/recurring tasks via the `cronjob` tool.

- Create: `cronjob(action="create", ...)` with the schedule + the task prompt.
- List: `cronjob(action="list")` (read-only, run autonomously).
- Pause / resume: `cronjob(action="pause"|"resume", id=...)` (reversible).
- Run now: `cronjob(action="run", id=...)`.
- DELETE (destructive): `cronjob(action="remove", id=...)`. State exactly which
  job and that removal is permanent, then proceed. The system will also surface a
  confirmation card before it executes; that is a backstop, not a substitute for
  telling the user first.

Report the result by name (e.g. "Paused cron job morning-brief").
