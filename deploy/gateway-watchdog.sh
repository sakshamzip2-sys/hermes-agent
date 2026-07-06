#!/bin/bash
# Auto-restart the local gateway launchd job if it stops actually completing
# requests. /health alone is insufficient: this exact daemon has been
# observed listening on :8642 and returning /health=200 while every real
# chat-completion call still failed (a stale/corrupted in-process import of
# agent.display.build_tool_label). This does a real, cheap completion call
# instead, and only restarts after 2 consecutive failures to avoid
# kickstarting over a single transient blip.
#
# 2026-07-06 hardening (fresh-context review finding): the original 15s
# timeout was SHORTER than a measured healthy-but-throttled completion
# (13.5-18.9s when the shared router returns 429s and the gateway retries
# with backoff), so the watchdog restarted a healthy process. Two changes:
#   1. 60s timeout — a healthy slow completion now passes.
#   2. Status discrimination — any HTTP response (429/5xx included) proves
#      the gateway is ALIVE and processing; upstream throttling/errors are
#      logged but never counted toward a restart. Only "no response at all"
#      (curl code 000: hang/refused/timeout) counts as a gateway failure.
#      The stale-import hang this watchdog exists for produced hung calls,
#      not error responses.

set -u

GATEWAY_URL="http://127.0.0.1:8642"
API_KEY="oc-hermes-local-test"
LABEL="ai.opencomputer.gateway"
STATE_FILE="/tmp/oc-gateway-watchdog.failcount"
LOG_FILE="$HOME/Library/Logs/opencomputer/gateway-watchdog.log"

mkdir -p "$(dirname "$LOG_FILE")"
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" >> "$LOG_FILE"; }

# Echoes the HTTP status ("000" = no response: hang, refusal, or timeout).
completion_status() {
  curl -s -m 60 -o /dev/null -w "%{http_code}" \
    -X POST "$GATEWAY_URL/v1/chat/completions" \
    -H "Content-Type: application/json" \
    -H "Authorization: Bearer $API_KEY" \
    -d '{"model":"claude-haiku-4-5","messages":[{"role":"user","content":"reply with just: ok"}],"stream":false,"max_tokens":10}' \
    2>/dev/null
}

fail_count=0
[ -f "$STATE_FILE" ] && fail_count=$(cat "$STATE_FILE" 2>/dev/null || echo 0)

status=$(completion_status)

if [ "$status" = "200" ]; then
  if [ "$fail_count" != "0" ]; then
    log "Recovered after $fail_count failed check(s)."
  fi
  echo 0 > "$STATE_FILE"
  exit 0
fi

if [ "$status" != "000" ]; then
  # The gateway answered — it is alive. Upstream throttling (429) or an
  # upstream/model error (5xx) is not a gateway hang; restarting here is
  # exactly the false positive this script used to produce.
  log "Completion returned HTTP $status — gateway alive, not counting toward restart."
  echo 0 > "$STATE_FILE"
  exit 0
fi

fail_count=$((fail_count + 1))
echo "$fail_count" > "$STATE_FILE"
log "Completion check FAILED with no response (consecutive: $fail_count)."

if [ "$fail_count" -ge 2 ]; then
  log "Restarting $LABEL after $fail_count consecutive no-response failures."
  launchctl kickstart -k "gui/$(id -u)/$LABEL"
  echo 0 > "$STATE_FILE"
fi
