# Linear/Kanban Bridge Rubric

Pass requires all checks:

- Maya host evidence exists.
- Linear MCP OAuth is available on Maya.
- Linear read/write is performed through `mcp__linear__*` tools in this run; read-only
  validation of an old sidecar link is not enough for pass.
- Kanban tasks are read from the Maya Kanban DB.
- At least one Kanban task is already linked or mirrored into Linear.
- The bridge sidecar DB records the Kanban task to Linear issue mapping.
- Bitwarden is not in the broken enabled-without-token state.
- No raw Linear GraphQL path is used.
- Maya `STATE.md` and evidence JSON are written; local fetched state is kept in the
  ignored per-run evidence directory.
- Task body, result, and event detail text are not mirrored by default.

Allowed blocked states:

- `linear_oauth_missing`
- `linear_mcp_failed`
- `kanban_read_failed`
- `no_kanban_tasks`
- `bitwarden_enabled_without_token`
- `linear_sync_failed`
- `local_verifier_failed`
