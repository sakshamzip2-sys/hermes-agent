# Frozen Verifier Rubric

The verifier passes the loop only when all conditions below are true:

1. The evidence was produced on Maya.
2. `oc mcp test linear` connected to `https://mcp.linear.app/mcp` and reported discovered tools.
3. Linear GraphQL accepted the MCP OAuth access token for a `viewer` query.
4. At least one Linear root issue and two Linear worker issues were created or reused and recorded with URLs.
5. Worker execution was sourced from Linear issue URLs, not from Hermes Kanban.
6. The command log contains no `oc kanban`, `kanban.db`, or `/kanban/boards/` usage in the execution path.
7. Worker execution reached a terminal success state, or the loop wrote `BLOCKED.md` naming the exact external blocker.
8. `STATE.md` points to the latest evidence JSON and names the next concrete action.

Blocked is an acceptable loop outcome only when the blocker is one of:

- `linear_oauth_missing`
- `linear_oauth_invalid`
- `linear_graphql_failed`
- `router_capacity`
- `worker_profile_auth`

Blocked is not a pass for the migration goal; it is only a correct loop stop.
