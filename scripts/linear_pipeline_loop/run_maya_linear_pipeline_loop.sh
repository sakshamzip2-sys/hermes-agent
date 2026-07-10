#!/usr/bin/env bash
set -euo pipefail

ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
LOOP_DIR="$ROOT/scripts/linear_pipeline_loop"
MAYA_HOST="${MAYA_HOST:-root@100.124.164.84}"
REMOTE_DIR="${REMOTE_DIR:-/root/.hermes/linear-pipeline-loop}"
RUN_ID="${RUN_ID:-$(date -u +%Y%m%dT%H%M%SZ)}"
GOAL="${GOAL:-Prove Maya Linear-visible orchestration pipeline from Claude planner to Hermes to Codex xhigh to Claude tester to production smoke and monitor feedback.}"
LINEAR_TEAM_ID="${LINEAR_TEAM_ID:-5404cefa-e136-4083-adbe-16ba09598acd}"
LINEAR_TEAM_KEY="${LINEAR_TEAM_KEY:-OC}"
LINEAR_PROJECT="${LINEAR_PROJECT-auto}"
LINEAR_PROJECT="${LINEAR_PROJECT:-Open Computer}"
LOCAL_RUN_DIR="$LOOP_DIR/runs/$RUN_ID"
LOCAL_EVIDENCE="$LOCAL_RUN_DIR/evidence.json"
REMOTE_EVIDENCE="$REMOTE_DIR/runs/$RUN_ID/evidence.json"
REMOTE_STATE="$REMOTE_DIR/STATE.md"
LOCAL_GOAL="$LOCAL_RUN_DIR/goal.txt"
FORCE="${FORCE:-0}"

state_is_green() {
  [[ -f "$LOOP_DIR/STATE.md" ]] || return 1
  local latest_evidence
  latest_evidence="$(python3 - "$LOOP_DIR/STATE.md" <<'PY'
import re
import sys
from pathlib import Path

text = Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace")
if not (re.search(r"^status:\s*pass\s*$", text, re.M) and re.search(r"champion_metric:\s*15/15\b", text)):
    raise SystemExit(1)
match = re.search(r"^latest_evidence:\s*(.+?)\s*$", text, re.M)
if not match:
    raise SystemExit(1)
print(match.group(1))
PY
)"
  [[ -n "$latest_evidence" && -f "$latest_evidence" ]] || return 1
  "$LOOP_DIR/verify_maya_linear_pipeline_loop.sh" "$latest_evidence" >/dev/null 2>&1
}

evidence_is_green() {
  "$LOOP_DIR/verify_maya_linear_pipeline_loop.sh" "$LOCAL_EVIDENCE" >/dev/null 2>&1
}

if [[ "$FORCE" != "1" ]] && state_is_green; then
  rm -f "$LOOP_DIR/BLOCKED.md"
  echo "Loop already PASS according to $LOOP_DIR/STATE.md; set FORCE=1 to rerun on Maya."
  exit 0
fi

mkdir -p "$LOCAL_RUN_DIR"
printf '%s\n' "$GOAL" >"$LOCAL_GOAL"

echo "== Maya Linear pipeline loop $RUN_ID =="
echo "host: $MAYA_HOST"
echo "remote_dir: $REMOTE_DIR"
echo "linear_team_id: $LINEAR_TEAM_ID"
echo "linear_team_key: $LINEAR_TEAM_KEY"
echo "linear_project: $LINEAR_PROJECT"

ssh -o BatchMode=yes "$MAYA_HOST" "mkdir -p '$REMOTE_DIR/runs/$RUN_ID'"
scp -q "$LOOP_DIR/linear_pipeline_runner.py" "$MAYA_HOST:$REMOTE_DIR/linear_pipeline_runner.py"
scp -q "$ROOT/scripts/linear_project_routing.py" "$MAYA_HOST:$REMOTE_DIR/linear_project_routing.py"
scp -q "$LOOP_DIR/CLAUDE.md" "$MAYA_HOST:$REMOTE_DIR/CLAUDE.md"
scp -q "$LOOP_DIR/RUBRIC.md" "$MAYA_HOST:$REMOTE_DIR/RUBRIC.md"
scp -q "$LOCAL_GOAL" "$MAYA_HOST:$REMOTE_DIR/runs/$RUN_ID/goal.txt"

set +e
ssh -o BatchMode=yes "$MAYA_HOST" \
  "cd '$REMOTE_DIR' && GOAL_TEXT=\$(cat 'runs/$RUN_ID/goal.txt') && HERMES_HOME=/root/.hermes HERMES_HOME_MODE=0710 LINEAR_TEAM_ID='$LINEAR_TEAM_ID' LINEAR_TEAM_KEY='$LINEAR_TEAM_KEY' LINEAR_PROJECT='$LINEAR_PROJECT' python3 linear_pipeline_runner.py --goal \"\$GOAL_TEXT\" --run-id '$RUN_ID' --state '$REMOTE_STATE' --evidence '$REMOTE_EVIDENCE' --team-id '$LINEAR_TEAM_ID' --team-key '$LINEAR_TEAM_KEY' --project '$LINEAR_PROJECT'" \
  >"$LOCAL_RUN_DIR/remote.stdout" 2>&1
REMOTE_RC=$?
set -e

scp -q "$MAYA_HOST:$REMOTE_EVIDENCE" "$LOCAL_EVIDENCE" 2>/dev/null || true
scp -q "$MAYA_HOST:$REMOTE_STATE" "$LOOP_DIR/STATE.md" 2>/dev/null || true
scp -q "$MAYA_HOST:$REMOTE_DIR/BLOCKED.md" "$LOOP_DIR/BLOCKED.md" 2>/dev/null || true

if [[ -f "$LOCAL_EVIDENCE" ]] && evidence_is_green; then
  rm -f "$LOOP_DIR/BLOCKED.md"
  ssh -o BatchMode=yes "$MAYA_HOST" "rm -f '$REMOTE_DIR/BLOCKED.md'" >/dev/null 2>&1 || true
fi

if [[ ! -f "$LOCAL_EVIDENCE" ]]; then
  echo "Remote runner did not produce evidence. Remote stdout:" >&2
  sed -n '1,220p' "$LOCAL_RUN_DIR/remote.stdout" >&2
  exit 1
fi

set +e
"$LOOP_DIR/verify_maya_linear_pipeline_loop.sh" "$LOCAL_EVIDENCE" | tee "$LOCAL_RUN_DIR/verify.stdout"
VERIFY_RC=${PIPESTATUS[0]}
set -e

python3 - "$LOOP_DIR/STATE.md" "$LOCAL_EVIDENCE" "$RUN_ID" "$REMOTE_RC" "$VERIFY_RC" <<'PY'
import json
import sys
from pathlib import Path

state_path = Path(sys.argv[1])
evidence_path = Path(sys.argv[2])
run_id = sys.argv[3]
remote_rc = sys.argv[4]
verify_rc = sys.argv[5]
data = json.loads(evidence_path.read_text())
checks = data.get("verifier_checks") or {}
passed = sum(1 for ok in checks.values() if ok)
total = len(checks) or 14
status = data.get("status")
blocker = data.get("blocker") or "none"
next_action = str(data.get("next_action") or "Review evidence and rerun.")
if remote_rc != "0":
    # HIGH-2: never persist a durable pass when the remote oc run exited nonzero.
    # This is exactly what previously let a crashed run (rc -6) be written as a
    # 15/15 pass and then short-circuit every future run via state_is_green().
    status = "blocked"
    blocker = "remote_nonzero_exit"
    next_action = "The remote oc run exited nonzero; do not treat as pass. Root-cause before rerun."
if verify_rc != "0":
    status = "blocked"
    blocker = "local_verifier_failed"
    next_action = "Fix the runner/evidence mismatch reported by verify_maya_linear_pipeline_loop.sh, then rerun."
state_path.write_text(
    "\n".join([
        "# Maya Linear Pipeline Loop State",
        "",
        f"status: {status}",
        f"blocker: {blocker}",
        f"latest_run: {run_id}",
        f"latest_evidence: {evidence_path}",
        f"remote_rc: {remote_rc}",
        f"verify_rc: {verify_rc}",
        f"champion_metric: {passed}/{total} verifier checks passing",
        "",
        "## Next Action",
        "",
        next_action,
    ]) + "\n",
    encoding="utf-8",
)
PY

if [[ "$VERIFY_RC" -eq 0 && "$REMOTE_RC" -eq 0 ]]; then
  echo "Loop PASS: $LOCAL_EVIDENCE"
  exit 0
fi

echo "Loop blocked or failed: $LOCAL_EVIDENCE"
if [[ "$REMOTE_RC" -ne 0 && "$VERIFY_RC" -eq 0 ]]; then
  exit "$REMOTE_RC"
fi
exit "$VERIFY_RC"
