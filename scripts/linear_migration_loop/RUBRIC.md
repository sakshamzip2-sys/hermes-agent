# Frozen Verifier Rubric

The verifier passes the loop only when all conditions below are true:

1. The evidence was produced on Maya.
2. `oc mcp test linear` connected to `https://mcp.linear.app/mcp` and reported discovered tools.
3. Linear MCP read/write tools created, read, and commented on Linear issues.
4. At least one Linear root issue and two Linear worker issues were created or reused and recorded with URLs.
5. Worker execution is linked to Linear issue URLs while Hermes Kanban remains the execution queue.
6. The command log contains no raw `kanban.db` or `/kanban/boards/` access in the execution path.
7. Worker execution reached a terminal success state, or the loop wrote `BLOCKED.md` naming the exact external blocker.
8. `STATE.md` points to the latest evidence JSON and names the next concrete action.

Blocked is an acceptable loop outcome only when the blocker is one of:

- `linear_oauth_missing`
- `linear_oauth_invalid`
- `linear_mcp_failed`
- `router_capacity`
- `worker_profile_auth`
- `worker_timeout`
- `worker_execution_failed`

Blocked is not a pass for the migration goal; it is only a correct loop stop.
