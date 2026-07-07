# Hermes Kanban to Linear Bridge

Hermes Kanban can remain the agent execution queue while Linear mirrors task
state for humans. This is useful when agents already know Kanban well but the
operator wants a visible Linear board.

Run on Maya from this repo:

```bash
scripts/linear_kanban_bridge/run_maya_linear_kanban_bridge.sh
```

What the bridge does:

- Reads durable Kanban `task_events` and current task rows.
- Creates or updates Linear issues through Linear MCP tools.
- Stores Kanban-to-Linear links in `/root/.hermes/linear-kanban-bridge/bridge.db`.
- Performs a live Linear MCP write in each passing run, then verifies Linear readback.
- Writes evidence and state for loop verification. The authoritative state lives on
  Maya at `/root/.hermes/linear-kanban-bridge/STATE.md`; local copies are kept
  under the ignored per-run `scripts/linear_kanban_bridge/runs/` directory.
- Keeps task body, result, and event detail mirroring disabled by default to avoid
  exposing secrets or customer data in Linear descriptions/comments.

What the bridge does not do:

- It does not dispatch workers.
- It does not restart the gateway.
- It does not use raw Linear GraphQL or copied Linear tokens.
- It does not modify the Kanban schema.

If the run blocks with `bitwarden_enabled_without_token`, put Maya into one
explicit state: either configure `BWS_ACCESS_TOKEN` correctly or disable the
Bitwarden secret source with `oc secrets bitwarden disable`.
