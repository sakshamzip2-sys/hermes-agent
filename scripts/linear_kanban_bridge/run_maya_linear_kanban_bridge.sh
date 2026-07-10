#!/usr/bin/env bash
set -euo pipefail

ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
LOOP_DIR="$ROOT/scripts/linear_kanban_bridge"
MAYA_HOST="${MAYA_HOST:-root@100.124.164.84}"
REMOTE_DIR="${REMOTE_DIR:-/root/.hermes/linear-kanban-bridge}"
RUN_ID="${RUN_ID:-$(date -u +%Y%m%dT%H%M%SZ)}"
BOARD="${BOARD:-default}"
LIMIT="${LIMIT:-50}"
LINEAR_TEAM_ID="${LINEAR_TEAM_ID:-5404cefa-e136-4083-adbe-16ba09598acd}"
LINEAR_PROJECT="${LINEAR_PROJECT-auto}"
LINEAR_PROJECT="${LINEAR_PROJECT:-Open Computer}"
LOCAL_RUN_DIR="$LOOP_DIR/runs/$RUN_ID"
LOCAL_EVIDENCE="$LOCAL_RUN_DIR/evidence.json"
LOCAL_STATE="$LOCAL_RUN_DIR/STATE.md"
LOCAL_WRAPPER_STATE="$LOCAL_RUN_DIR/WRAPPER_STATE.md"
REMOTE_EVIDENCE="$REMOTE_DIR/runs/$RUN_ID/evidence.json"
REMOTE_STATE="$REMOTE_DIR/STATE.md"

case "$BOARD" in
  (*[!a-z0-9_-]* | "" | _* | -*) echo "invalid BOARD: $BOARD" >&2; exit 64 ;;
esac
case "$LIMIT" in
  (*[!0-9]* | "") echo "invalid LIMIT: $LIMIT" >&2; exit 64 ;;
esac
case "$LINEAR_TEAM_ID" in
  (*[!A-Za-z0-9_-]* | "" | _* | -*) echo "invalid LINEAR_TEAM_ID: $LINEAR_TEAM_ID" >&2; exit 64 ;;
esac
case "$RUN_ID" in
  (*[!A-Za-z0-9_-]* | "" | .* | *..* | -*) echo "invalid RUN_ID: $RUN_ID" >&2; exit 64 ;;
esac
case "$MAYA_HOST" in
  (*[!A-Za-z0-9_.@:-]* | "" | -*) echo "invalid MAYA_HOST: $MAYA_HOST" >&2; exit 64 ;;
esac
case "$REMOTE_DIR" in
  (/*) ;;
  (*) echo "REMOTE_DIR must be absolute" >&2; exit 64 ;;
esac
case "$REMOTE_DIR" in
  (*[!A-Za-z0-9_./:-]*) echo "invalid REMOTE_DIR: $REMOTE_DIR" >&2; exit 64 ;;
esac

mkdir -p "$LOCAL_RUN_DIR"

echo "== Maya Linear/Kanban bridge loop $RUN_ID =="
echo "host: $MAYA_HOST"
echo "board: $BOARD"
echo "remote_dir: $REMOTE_DIR"
echo "linear_team_id: $LINEAR_TEAM_ID"
echo "linear_project: $LINEAR_PROJECT"

ssh -o BatchMode=yes -- "$MAYA_HOST" bash -s -- "$REMOTE_DIR" "$RUN_ID" <<'REMOTE'
set -euo pipefail
remote_dir="$1"
run_id="$2"
mkdir -p "$remote_dir/runs/$run_id"
REMOTE
scp -q -- "$LOOP_DIR/linear_kanban_bridge_runner.py" "$MAYA_HOST:$REMOTE_DIR/linear_kanban_bridge_runner.py"
scp -q -- "$ROOT/scripts/linear_project_routing.py" "$MAYA_HOST:$REMOTE_DIR/linear_project_routing.py"
scp -q -- "$LOOP_DIR/CLAUDE.md" "$MAYA_HOST:$REMOTE_DIR/CLAUDE.md"
scp -q -- "$LOOP_DIR/RUBRIC.md" "$MAYA_HOST:$REMOTE_DIR/RUBRIC.md"

set +e
ssh -o BatchMode=yes -- "$MAYA_HOST" bash -s -- \
  "$REMOTE_DIR" "$BOARD" "$LIMIT" "$RUN_ID" "$REMOTE_STATE" "$REMOTE_EVIDENCE" "$LINEAR_TEAM_ID" "$LINEAR_PROJECT" \
  >"$LOCAL_RUN_DIR/remote.stdout" 2>&1 <<'REMOTE'
set -euo pipefail
remote_dir="$1"
board="$2"
limit="$3"
run_id="$4"
remote_state="$5"
remote_evidence="$6"
linear_team_id="$7"
linear_project="$8"
cd "$remote_dir"
HERMES_HOME=/root/.hermes HERMES_HOME_MODE=0710 python3 linear_kanban_bridge_runner.py \
  --board "$board" \
  --linear-team-id "$linear_team_id" \
  --linear-project "$linear_project" \
  --limit "$limit" \
  --run-id "$run_id" \
  --state "$remote_state" \
  --evidence "$remote_evidence" \
  --include-archived
REMOTE
REMOTE_RC=$?
set -e

scp -q -- "$MAYA_HOST:$REMOTE_EVIDENCE" "$LOCAL_EVIDENCE"
scp -q -- "$MAYA_HOST:$REMOTE_STATE" "$LOCAL_STATE"

if [[ ! -f "$LOCAL_EVIDENCE" ]]; then
  echo "Remote runner did not produce evidence. Remote stdout:" >&2
  sed -n '1,220p' "$LOCAL_RUN_DIR/remote.stdout" >&2
  exit 1
fi

set +e
"$LOOP_DIR/verify_maya_linear_kanban_bridge.sh" "$LOCAL_EVIDENCE" | tee "$LOCAL_RUN_DIR/verify.stdout"
VERIFY_RC=${PIPESTATUS[0]}
set -e

set +e
python3 - "$LOCAL_STATE" "$LOCAL_EVIDENCE" "$RUN_ID" "$REMOTE_RC" "$VERIFY_RC" "$LOCAL_WRAPPER_STATE" <<'PY'
import json
import sys
from pathlib import Path

state_path = Path(sys.argv[1])
evidence_path = Path(sys.argv[2])
run_id = sys.argv[3]
remote_rc = sys.argv[4]
verify_rc = sys.argv[5]
wrapper_state_path = Path(sys.argv[6])
data = json.loads(evidence_path.read_text())
state_text = state_path.read_text(encoding="utf-8")
checks = data.get("verifier_checks") or {}
passed = sum(1 for ok in checks.values() if ok)
total = len(checks)
status = data.get("status")
blocker = data.get("blocker") or "none"
next_action = str(data.get("next_action") or "Review evidence and rerun.")
state_current = f"latest_run: {run_id}" in state_text and f"latest_evidence: {data.get('evidence_path')}" in state_text
if verify_rc != "0" and status == "pass":
    status = "blocked"
    blocker = "local_verifier_failed"
    next_action = "Fix the bridge evidence mismatch reported by the verifier, then rerun."
if remote_rc != "0":
    status = "blocked"
    blocker = "remote_nonzero_exit"
    next_action = "The remote bridge runner exited nonzero; inspect remote.stdout and rerun after fixing the blocker."
if not state_current:
    status = "blocked"
    blocker = "remote_state_stale_or_missing"
    next_action = "Fetched remote STATE.md did not match this evidence run; inspect Maya bridge state and rerun."
wrapper_state_path.write_text(
    "\n".join([
        "# Maya Linear/Kanban Bridge Wrapper State",
        "",
        f"status: {status}",
        f"blocker: {blocker}",
        f"latest_run: {run_id}",
        f"latest_evidence: {evidence_path}",
        f"remote_rc: {remote_rc}",
        f"verify_rc: {verify_rc}",
        f"fetched_remote_state: {state_path}",
        f"fetched_remote_state_current: {str(state_current).lower()}",
        f"board: {data.get('board')}",
        f"tasks_seen: {data.get('tasks_seen')}",
        f"mirrored_this_run: {data.get('mirrored_this_run')}",
        f"linked_total: {data.get('linked_total')}",
        f"champion_metric: {passed}/{total} verifier checks passing",
        "",
        "## Next Action",
        "",
        next_action,
    ]) + "\n",
    encoding="utf-8",
)
if not state_current:
    sys.exit(1)
PY
STATE_VERIFY_RC=$?
set -e

if [[ "$VERIFY_RC" -eq 0 && "$REMOTE_RC" -eq 0 && "$STATE_VERIFY_RC" -eq 0 ]]; then
  echo "Bridge PASS: $LOCAL_EVIDENCE"
  exit 0
fi

echo "Bridge blocked or failed: $LOCAL_EVIDENCE"
if [[ "$REMOTE_RC" -ne 0 && "$VERIFY_RC" -eq 0 ]]; then
  exit "$REMOTE_RC"
fi
if [[ "$STATE_VERIFY_RC" -ne 0 ]]; then
  exit "$STATE_VERIFY_RC"
fi
exit "$VERIFY_RC"
