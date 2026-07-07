# Maya Linear/Kanban Bridge Loop

This loop keeps Hermes Kanban as the execution queue while mirroring durable
task state into Linear for human visibility.

Rules:

- Use Linear MCP tools only. Do not use raw Linear GraphQL or copied Linear API
  credentials as proof for this workflow.
- Read Kanban through durable `task_events` plus current task rows. Do not depend
  on process-local Kanban hooks for synchronization.
- Do not dispatch work, restart the gateway, or modify production services from
  this bridge. It is a visibility sync only.
- Keep a sidecar bridge DB for Linear issue links and cursors. Do not add Linear
  columns to `kanban.db`.
- If Bitwarden secrets are enabled without `BWS_ACCESS_TOKEN`, block the proof
  until Maya is put into one explicit state: disabled or correctly configured.
- A passing run must perform a live Linear MCP write and then verify readback; stale
  sidecar validation is not enough.
- Do not mirror task body, result, or event detail text unless an operator opts in.

Loop stop rule:

- Stop after three consecutive runs with the same blocker and no new evidence.
- Each run must write evidence JSON and update Maya `STATE.md`; local fetched state
  belongs in the ignored per-run evidence directory.
