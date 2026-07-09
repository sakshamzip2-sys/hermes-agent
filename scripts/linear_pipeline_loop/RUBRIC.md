# Maya Linear Pipeline Rubric

The loop passes only when all checks are true:

1. Running host is Maya over Tailscale.
2. Linear MCP is authenticated and can create/read/comment issues.
3. A root Linear issue and stage Linear issues exist for the run.
4. The VNC Chrome service is configured to open the Linear active board and is active.
5. Runtime model policy matches the required defaults:
   - root default `claude-sonnet-5`
   - cron model `claude-haiku-4-5`
   - live `engineering` and `engineering-ops` profiles use `claude-opus-4-8` and `xhigh`
6. Claude Code planner stage succeeds through the configured router.
7. Hermes orchestrator stage succeeds from the Linear handoff.
8. Codex executor stage succeeds with `gpt-5.5` and `reasoning effort: xhigh`.
9. Claude Code tester stage succeeds through the configured router.
10. Maya gateway restart/smoke succeeds under the deploy gate. Codex may execute an approved deploy or rollback playbook, but human approval and independent verification are required.
11. Monitor probes succeed and write feedback to Linear. Monitoring is deterministic or cheap-model triage, not a persistent Codex session.
12. Command evidence contains no raw Kanban database access; Kanban-linked execution is allowed.
13. Every Codex session spawned by the run has a captured session id, final message, and terminal outcome in evidence.
14. Codex is never the approval authority or sole production verifier. Monitor-triggered Codex work must be a bounded remediation session linked to a Linear issue.

Allowed blocked states:

- `linear_oauth_missing`
- `linear_oauth_invalid`
- `linear_mcp_failed`
- `linear_viewer_failed`
- `model_policy_failed`
- `claude_code_auth`
- `planner_failed`
- `hermes_orchestrator_failed`
- `codex_auth`
- `codex_execution_failed`
- `tester_failed`
- `promotion_failed`
- `monitor_failed`
- `codex_session_unmonitored`

Every blocked run must write `BLOCKED.md` and a `next_action`.
