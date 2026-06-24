#!/usr/bin/env bash
# Bring OpenComputer live on Slack once the runtime tokens are in ~/.hermes/.env.
#   SLACK_BOT_TOKEN=xoxb-...     (from installing the app)
#   SLACK_APP_TOKEN=xapp-...     (App-Level Token, scope connections:write)
#   SLACK_HOME_CHANNEL=C...      (optional; the channel for the test post)
#
# Idempotent + self-verifying: ensures the Slack libraries are installed in the
# gateway venv, validates both tokens against the Slack API, posts a live test
# message, restarts the gateway, and confirms the Socket Mode connection.
set -uo pipefail

ENV_FILE="$HOME/.hermes/.env"
ERRLOG="$HOME/Library/Logs/opencomputer/gateway.err.log"

# Resolve the gateway venv python (repo .venv preferred; fall back to PATH).
REPO_ROOT="$(cd "$(dirname "$0")/../../.." 2>/dev/null && pwd)"
VENV_PY=""
for cand in "$REPO_ROOT/.venv/bin/python3" "$REPO_ROOT/venv/bin/python3"; do
  [ -x "$cand" ] && VENV_PY="$cand" && break
done
[ -z "$VENV_PY" ] && VENV_PY="$(command -v python3)"

echo "=================================================================="
echo " OpenComputer → Slack: go-live"
echo "=================================================================="

# --- 0. Ensure Slack libraries are in the gateway venv ----------------------
# Missing slack-bolt = the adapter silently never starts (zero [Slack] log lines).
if ! "$VENV_PY" -c "import slack_bolt, slack_sdk, aiohttp" >/dev/null 2>&1; then
  echo "→ Installing Slack libraries into the gateway venv…"
  if command -v uv >/dev/null 2>&1; then
    uv pip install --python "$VENV_PY" "slack-bolt==1.27.0" "slack-sdk==3.40.1" "aiohttp==3.13.4" >/dev/null 2>&1
  else
    "$VENV_PY" -m pip install "slack-bolt==1.27.0" "slack-sdk==3.40.1" "aiohttp==3.13.4" >/dev/null 2>&1
  fi
fi
"$VENV_PY" -c "import slack_bolt, slack_sdk, aiohttp" >/dev/null 2>&1 \
  && echo "✓ Slack libraries present" \
  || { echo "✗ could not import slack_bolt after install — check the venv"; exit 1; }

# --- 1. Load + validate tokens ----------------------------------------------
# shellcheck disable=SC1090
set -a; source "$ENV_FILE" 2>/dev/null; set +a
CHANNEL="${SLACK_HOME_CHANNEL:-}"
fail=0
case "${SLACK_BOT_TOKEN:-}" in xoxb-*) : ;; *) echo "✗ SLACK_BOT_TOKEN missing/not xoxb- in $ENV_FILE"; fail=1 ;; esac
case "${SLACK_APP_TOKEN:-}" in xapp-*) : ;; *) echo "✗ SLACK_APP_TOKEN missing/not xapp- in $ENV_FILE"; fail=1 ;; esac
[ "$fail" = 1 ] && { echo "Fill the two tokens in $ENV_FILE and re-run."; exit 1; }
echo "✓ Both runtime tokens present"

# --- 2. Validate the bot token (auth.test) ----------------------------------
auth=$(curl -s -m 15 -H "Authorization: Bearer $SLACK_BOT_TOKEN" https://slack.com/api/auth.test)
echo "$auth" | grep -q '"ok":true' || { echo "✗ auth.test failed: $auth"; echo "  Reinstall the app and copy a fresh Bot token."; exit 1; }
botname=$(echo "$auth" | sed -E 's/.*"user":"([^"]*)".*/\1/')
team=$(echo "$auth" | sed -E 's/.*"team":"([^"]*)".*/\1/')
echo "✓ Authenticated as @$botname in workspace '$team'"

# --- 3. Validate the app-level token's Socket Mode scope --------------------
# apps.connections.open needs connections:write; the wrong scope fails here.
conn=$(curl -s -m 15 -H "Authorization: Bearer $SLACK_APP_TOKEN" -X POST https://slack.com/api/apps.connections.open)
if echo "$conn" | grep -q '"ok":true'; then
  echo "✓ App-level token has Socket Mode access (connections:write)"
elif echo "$conn" | grep -q 'missing_scope'; then
  echo "✗ App-level token is missing the 'connections:write' scope."
  echo "  Regenerate it: Basic Information → App-Level Tokens → Generate (scope: connections:write)."
  exit 1
else
  echo "⚠ apps.connections.open returned: $conn"
fi

# --- 4. Live outbound test post ---------------------------------------------
if [ -n "$CHANNEL" ]; then
  post=$(curl -s -m 15 -H "Authorization: Bearer $SLACK_BOT_TOKEN" -H "Content-type: application/json" \
    -d "{\"channel\":\"$CHANNEL\",\"text\":\"✅ OpenComputer is connected. Tag me with @$botname and I'll route to the right specialist — or answer directly.\"}" \
    https://slack.com/api/chat.postMessage)
  if echo "$post" | grep -q '"ok":true'; then echo "✓ Posted a live test message to $CHANNEL"
  elif echo "$post" | grep -q 'not_in_channel'; then echo "⚠ Bot not in $CHANNEL yet — in Slack: /invite @$botname"
  else echo "⚠ chat.postMessage returned: $post"; fi
fi

# --- 5. Restart the gateway --------------------------------------------------
echo "→ Restarting the gateway…"
if launchctl print "gui/$(id -u)/ai.opencomputer.gateway" >/dev/null 2>&1; then
  launchctl kickstart -k "gui/$(id -u)/ai.opencomputer.gateway" >/dev/null 2>&1 || true
else
  echo "  (no launchd gateway; restart your 'hermes gateway run' process manually)"
fi

# --- 6. Confirm Socket Mode connection in the log ---------------------------
echo "→ Waiting for Slack Socket Mode to connect…"
connected=""
for _ in $(seq 1 40); do
  grep -aq "\[Slack\] Socket Mode connected" "$ERRLOG" 2>/dev/null && { connected=yes; break; }
  read -t 1 _ </dev/zero 2>/dev/null || true
done
echo ""
if [ -n "$connected" ]; then
  echo "✅ LIVE. Go to your channel and type:  @$botname Build me a DCF model for Apple"
  echo "   (routes to Finance)   ·   @$botname what's 2+2?   (answers directly)"
else
  echo "⚠ Tokens valid but no 'Socket Mode connected' line yet."
  echo "  Watch: tail -f \"$ERRLOG\" | grep -i slack"
fi
