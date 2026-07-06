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
commands = json.dumps(data.get("commands") or [])

violations = []
if "oc kanban" in commands or "kanban.db" in commands or "/kanban/boards/" in commands:
    violations.append("Kanban usage appeared in execution command log")
if not data.get("host"):
    violations.append("missing Maya host evidence")
if data.get("status") == "pass":
    required = [
        "maya_host",
        "linear_mcp_connected",
        "linear_mcp_rw",
        "linear_issues",
        "workers_sourced_from_linear",
        "no_kanban_execution",
        "worker_terminal",
        "state_written",
    ]
    for key in required:
        if not checks.get(key):
            violations.append(f"pass status but verifier check failed: {key}")
else:
    allowed = {
        "linear_oauth_missing",
        "linear_oauth_invalid",
        "linear_mcp_failed",
        "router_capacity",
        "worker_profile_auth",
        "worker_timeout",
        "worker_execution_failed",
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
