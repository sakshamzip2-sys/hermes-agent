#!/usr/bin/env bash
set -euo pipefail

ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
LOOP_DIR="$ROOT/scripts/linear_pipeline_loop"
STATE="$LOOP_DIR/STATE.md"
BLOCKED="$LOOP_DIR/BLOCKED.md"
MAX_ITERATIONS="${MAX_ITERATIONS:-6}"
MAX_SECONDS="${MAX_SECONDS:-1800}"
STALL_LIMIT="${STALL_LIMIT:-3}"
SLEEP_SECONDS="${SLEEP_SECONDS:-0}"
STARTED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
START_EPOCH="$(date +%s)"

state_metric() {
  python3 - "$STATE" <<'PY'
import re
import sys
from pathlib import Path

path = Path(sys.argv[1])
if not path.exists():
    print("missing-state")
    raise SystemExit(0)
text = path.read_text(encoding="utf-8", errors="replace")
status = re.search(r"^status:\s*(.+?)\s*$", text, re.M)
metric = re.search(r"^champion_metric:\s*(.+?)\s*$", text, re.M)
blocker = re.search(r"^blocker:\s*(.+?)\s*$", text, re.M)
print("|".join([
    status.group(1) if status else "unknown-status",
    metric.group(1) if metric else "unknown-metric",
    blocker.group(1) if blocker else "unknown-blocker",
]))
PY
}

state_is_green() {
  [[ -f "$STATE" ]] || return 1
  local latest_evidence
  latest_evidence="$(python3 - "$STATE" <<'PY'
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

commit_loop_state() {
  local message="$1"
  git add agent.md "$LOOP_DIR" >/dev/null 2>&1 || true
  if ! git diff --cached --quiet; then
    git commit -m "$message"
  fi
}

write_blocked() {
  local reason="$1"
  local latest_metric="$2"
  local next_action="$3"
  python3 - "$BLOCKED" "$reason" "$latest_metric" "$next_action" "$STARTED_AT" <<'PY'
import sys
from pathlib import Path

path, reason, metric, next_action, started_at = sys.argv[1:]
Path(path).write_text(
    "\n".join([
        "# Maya Linear Pipeline Blocked",
        "",
        f"reason: {reason}",
        f"started_at: {started_at}",
        f"stopped_at: __NOW__",
        f"champion_metric: {metric}",
        "",
        "## Next Action",
        "",
        next_action,
        "",
    ]).replace("__NOW__", __import__("time").strftime("%Y-%m-%dT%H:%M:%SZ", __import__("time").gmtime())),
    encoding="utf-8",
)
PY
}

if state_is_green; then
  rm -f "$BLOCKED"
  commit_loop_state "Clear stale Maya linear pipeline blocked marker"
  echo "Loop already green: $(state_metric)"
  exit 0
fi

last_metric="$(state_metric)"
stall_count=0

for ((iteration = 1; iteration <= MAX_ITERATIONS; iteration++)); do
  elapsed=$(( $(date +%s) - START_EPOCH ))
  if (( elapsed > MAX_SECONDS )); then
    metric="$(state_metric)"
    write_blocked "wall_clock_limit" "$metric" "Inspect the latest evidence, then rerun with a larger MAX_SECONDS only if there is a concrete new unblocker."
    commit_loop_state "Record Maya linear pipeline wall-clock stop"
    echo "Loop stopped by wall-clock cap after ${elapsed}s: $metric" >&2
    exit 124
  fi

  run_id="$(date -u +%Y%m%dT%H%M%SZ)"
  echo "== iteration $iteration/$MAX_ITERATIONS run_id=$run_id =="
  set +e
  RUN_ID="$run_id" "$LOOP_DIR/run_maya_linear_pipeline_loop.sh"
  rc=$?
  set -e

  commit_loop_state "Record Maya linear pipeline loop iteration $run_id"

  if state_is_green; then
    rm -f "$BLOCKED"
    commit_loop_state "Clear stale Maya linear pipeline blocked marker"
    echo "Loop PASS after iteration $iteration: $(state_metric)"
    exit 0
  fi

  metric="$(state_metric)"
  if [[ "$metric" == "$last_metric" ]]; then
    stall_count=$((stall_count + 1))
  else
    stall_count=0
    last_metric="$metric"
  fi

  if (( stall_count >= STALL_LIMIT )); then
    write_blocked "stall" "$metric" "Champion metric was unchanged for $STALL_LIMIT consecutive iterations. Inspect STATE.md and the latest runs/*/evidence.json before restarting."
    commit_loop_state "Record Maya linear pipeline stall stop"
    echo "Loop stopped by stall rule: $metric" >&2
    exit 75
  fi

  if (( iteration == MAX_ITERATIONS )); then
    write_blocked "iteration_limit" "$metric" "Reached MAX_ITERATIONS without hitting 15/15. Inspect the latest evidence and choose a new unblocker."
    commit_loop_state "Record Maya linear pipeline iteration cap"
    echo "Loop stopped by iteration cap: $metric" >&2
    exit "$rc"
  fi

  if (( SLEEP_SECONDS > 0 )); then
    sleep "$SLEEP_SECONDS"
  fi
done
