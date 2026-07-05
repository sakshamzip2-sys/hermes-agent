#!/bin/bash
# Auto-restart the local gateway launchd job if it stops actually completing
# requests. /health alone is insufficient: this exact daemon has been
# observed listening on :8642 and returning /health=200 while every real
# chat-completion call still failed (a stale/corrupted in-process import of
# agent.display.build_tool_label). This does a real, cheap completion call
# instead, and only restarts after 2 consecutive failures to avoid
# kickstarting over a single transient blip.

set -u

GATEWAY_URL="http://127.0.0.1:8642"
API_KEY="oc-hermes-local-test"
LABEL="ai.opencomputer.gateway"
STATE_FILE="/tmp/oc-gateway-watchdog.failcount"
LOG_FILE="$HOME/Library/Logs/opencomputer/gateway-watchdog.log"

mkdir -p "$(dirname "$LOG_FILE")"
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" >> "$LOG_FILE"; }

check_ok() {
  local resp
  resp=$(curl -s -m 15 -o /dev/null -w "%{http_code}" \
    -X POST "$GATEWAY_URL/v1/chat/completions" \
    -H "Content-Type: application/json" \
    -H "Authorization: Bearer $API_KEY" \
    -d '{"model":"claude-sonnet-4-6","messages":[{"role":"user","content":"reply with just: ok"}],"stream":false,"max_tokens":10}' \
    2>/dev/null)
  [ "$resp" = "200" ]
}

fail_count=0
[ -f "$STATE_FILE" ] && fail_count=$(cat "$STATE_FILE" 2>/dev/null || echo 0)

if check_ok; then
  if [ "$fail_count" != "0" ]; then
    log "Recovered after $fail_count failed check(s)."
  fi
  echo 0 > "$STATE_FILE"
  exit 0
fi

fail_count=$((fail_count + 1))
echo "$fail_count" > "$STATE_FILE"
log "Completion check FAILED (consecutive: $fail_count)."

if [ "$fail_count" -ge 2 ]; then
  log "Restarting $LABEL after $fail_count consecutive failures."
  launchctl kickstart -k "gui/$(id -u)/$LABEL"
  echo 0 > "$STATE_FILE"
fi
