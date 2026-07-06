#!/usr/bin/env bash
set -euo pipefail

EVIDENCE="${1:-}"
if [[ -z "$EVIDENCE" || ! -f "$EVIDENCE" ]]; then
  echo "usage: $0 <evidence.json>" >&2
  exit 64
fi

python3 - "$EVIDENCE" <<'PY'
import json
import re
import sys
from pathlib import Path

path = Path(sys.argv[1])
data = json.loads(path.read_text())
checks = data.get("verifier_checks") or {}
commands = json.dumps(data.get("commands") or [])
stage_results = data.get("stage_results") or {}

violations = []
if re.search(r"\boc\s+kanban\b|kanban\.db|/kanban/boards/", commands):
    violations.append("Kanban dispatch appeared in command evidence")
if not data.get("host"):
    violations.append("missing host evidence")

if data.get("status") == "pass":
    required = [
        "maya_host",
        "linear_mcp_connected",
        "linear_mcp_rw",
        "linear_issues",
        "linear_viewer",
        "model_policy",
        "claude_planner",
        "hermes_orchestrator",
        "codex_executor_xhigh",
        "codex_session_monitored",
        "claude_tester",
        "production_promotion",
        "monitor_feedback",
        "no_kanban_dispatch",
        "state_written",
    ]
    for key in required:
        if not checks.get(key):
            violations.append(f"pass status but verifier check failed: {key}")
    expected_stages = [
        "planner",
        "orchestrator",
        "codex_executor",
        "tester",
        "production_promotion",
        "monitor",
    ]
    for stage in expected_stages:
        if (stage_results.get(stage) or {}).get("outcome") != "completed":
            violations.append(f"pass status but stage did not complete: {stage}")
    codex = stage_results.get("codex_executor") or {}
    if not codex.get("session_id") or not codex.get("session_monitored"):
        violations.append("pass status but Codex session was not monitored")
    codex_text = json.dumps(codex)
    if "reasoning effort: xhigh" not in codex_text or "CODEX_EXECUTOR_OK" not in codex_text:
        violations.append("pass status but Codex xhigh/marker evidence is missing")
    tester = stage_results.get("tester") or {}
    tester_text = str(tester.get("final_text") or "") + "\n" + str(tester.get("output") or "")
    if not re.search(r'"pass_fail"\s*:\s*"pass"', tester_text):
        violations.append("pass status but tester pass_fail=pass evidence is missing")
    if re.search(r'"status"\s*:\s*"blocked"|blocked_for_execution|stages_blocked', tester_text):
        violations.append("pass status but tester reported a blocked state")
else:
    allowed = {
        "linear_oauth_missing",
        "linear_oauth_invalid",
        "linear_mcp_failed",
        "linear_viewer_failed",
        "model_policy_failed",
        "claude_code_auth",
        "planner_failed",
        "hermes_orchestrator_failed",
        "codex_auth",
        "codex_execution_failed",
        "tester_failed",
        "promotion_failed",
        "monitor_failed",
        "codex_session_unmonitored",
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
