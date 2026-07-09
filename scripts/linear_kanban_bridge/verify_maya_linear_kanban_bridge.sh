#!/usr/bin/env bash
set -euo pipefail

EVIDENCE="${1:-}"
if [[ -z "$EVIDENCE" || ! -f "$EVIDENCE" ]]; then
  echo "usage: $0 <evidence.json>" >&2
  exit 64
fi

python3 - "$EVIDENCE" <<'PY'
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
data = json.loads(path.read_text())
checks = data.get("verifier_checks") or {}
details = data.get("details") or {}
violations = []

if not data.get("host"):
    violations.append("missing host evidence")
raw_graphql_url = "api.linear.app" + "/graphql"
if raw_graphql_url in json.dumps(data).lower():
    violations.append("raw Linear GraphQL appeared in evidence")

if data.get("status") == "pass":
    required = [
        "maya_host",
        "linear_mcp_connected",
        "linear_mcp_rw",
        "kanban_read",
        "kanban_backlog_drained",
        "mirrored_or_linked_tasks",
        "linear_state_verified",
        "linear_marker_verified",
        "linear_run_marker_verified",
        "linear_team_verified",
        "linear_project_verified",
        "sidecar_db",
        "bitwarden_not_broken",
        "raw_graphql_avoided",
        "state_written",
    ]
    for key in required:
        if not checks.get(key):
            violations.append(f"pass status but verifier check failed: {key}")
    if int(data.get("linked_total") or 0) < 1:
        violations.append("pass status but no linked Linear issues were recorded")
    token = details.get("linear_token") or {}
    if not token.get("access_token_present"):
        violations.append("pass status but Linear OAuth token was not present on Maya")
    team_requested = details.get("linear_team_requested")
    team_details = details.get("linear_team_details") or {}
    if team_requested and team_details.get("matched_requested") is not True:
        violations.append("pass status but requested Linear team was not matched exactly")
    if int(details.get("linear_write_proof_items") or 0) < 1:
        violations.append("pass status but no run-scoped Linear write proof item was recorded")
    proof_items = list(details.get("sync_results") or []) + list(details.get("link_validations") or [])
    if not proof_items:
        violations.append("pass status but no sync or validation proof items were recorded")
    for item in details.get("sync_results") or []:
        if item.get("linear_write_performed") is True and item.get("linear_run_marker_verified") is not True:
            violations.append(f"pass status but Linear run marker readback failed: {item.get('task_id')}")
    for item in proof_items:
        if item.get("current_kanban_task", True) is not True:
            violations.append(f"pass status but linked task is not current in Kanban: {item.get('task_id')}")
        if item.get("linear_state_match") is not True:
            violations.append(f"pass status but Linear state does not match Kanban mapping: {item.get('task_id')}")
        if item.get("description_has_marker") is not True:
            violations.append(f"pass status but Linear issue lacks Hermes-Kanban-Link marker: {item.get('task_id')}")
        if item.get("linear_team_match") is not True:
            violations.append(f"pass status but Linear issue is outside requested team: {item.get('task_id')}")
        if item.get("linear_project_match") is not True:
            violations.append(f"pass status but Linear issue is outside requested project: {item.get('task_id')}")
else:
    allowed = {
        "linear_oauth_missing",
        "linear_mcp_failed",
        "kanban_read_failed",
        "kanban_event_backlog",
        "no_kanban_tasks",
        "bitwarden_enabled_without_token",
        "linear_sync_failed",
        "local_verifier_failed",
        "remote_state_stale_or_missing",
    }
    if data.get("blocker") not in allowed:
        violations.append(f"blocked with unsupported blocker: {data.get('blocker')}")
    if not data.get("next_action"):
        violations.append("blocked without next_action")

if violations:
    print("VERIFY_FAIL")
    for item in violations:
        print(f"- {item}")
    sys.exit(1)

if data.get("status") == "pass":
    print("VERIFY_PASS")
    sys.exit(0)

print(f"VERIFY_BLOCKED blocker={data.get('blocker')}")
sys.exit(2)
PY
