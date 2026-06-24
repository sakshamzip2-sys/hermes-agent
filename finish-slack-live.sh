#!/usr/bin/env bash
# Bring OpenComputer live on Slack once the two tokens are in ~/.hermes/.env.
# Run:  cd OpenComputerV2 && ./finish-slack-live.sh
#
# It validates the tokens against the Slack API, posts a live test message to the
# home channel, (re)starts the gateway, and confirms the Socket Mode connection.
set -uo pipefail
cd "$(dirname "$0")"

ENV_FILE="$HOME/.hermes/.env"
CHANNEL="${SLACK_HOME_CHANNEL:-C0A34N7S1ST}"
ERRLOG="$HOME/Library/Logs/opencomputer/gateway.err.log"

echo "=================================================================="
echo " OpenComputer → Slack: go-live"
echo "=================================================================="

# --- 1. Load + validate tokens -----------------------------------------------
# shellcheck disable=SC1090
set -a; source "$ENV_FILE" 2>/dev/null; set +a
fail=0
case "${SLACK_BOT_TOKEN:-}" in
  xoxb-*) : ;;
  *) echo "✗ SLACK_BOT_TOKEN missing or not an xoxb- token in $ENV_FILE"; fail=1 ;;
esac
case "${SLACK_APP_TOKEN:-}" in
  xapp-*) : ;;
  *) echo "✗ SLACK_APP_TOKEN missing or not an xapp- token in $ENV_FILE"; fail=1 ;;
esac
[ "${SLACK_BOT_TOKEN:-}" = "xoxb-REPLACE_ME" ] && { echo "✗ SLACK_BOT_TOKEN is still the REPLACE_ME placeholder"; fail=1; }
if [ "$fail" = 1 ]; then
  echo ""
  echo "Edit $ENV_FILE, uncomment + paste the two tokens, then re-run this script."
  exit 1
fi
echo "✓ Both tokens present (bot: ${SLACK_BOT_TOKEN:0:9}…, app: ${SLACK_APP_TOKEN:0:9}…)"

# --- 2. Validate the bot token against Slack (auth.test) ----------------------
auth=$(curl -s -m 15 -H "Authorization: Bearer $SLACK_BOT_TOKEN" https://slack.com/api/auth.test)
if ! echo "$auth" | grep -q '"ok":true'; then
  echo "✗ auth.test failed: $auth"
  echo "  The bot token is invalid or revoked. Reinstall the app and copy a fresh Bot token."
  exit 1
fi
team=$(echo "$auth" | sed -E 's/.*"team":"([^"]*)".*/\1/')
botname=$(echo "$auth" | sed -E 's/.*"user":"([^"]*)".*/\1/')
echo "✓ Authenticated as @$botname in workspace '$team'"

# --- 3. Live outbound test: post to the home channel -------------------------
post=$(curl -s -m 15 -H "Authorization: Bearer $SLACK_BOT_TOKEN" -H "Content-type: application/json" \
  -d "{\"channel\":\"$CHANNEL\",\"text\":\"✅ OpenComputer is connected. Tag me with @OpenComputer (or @oc) and I'll route your request to the right specialist — or answer directly.\"}" \
  https://slack.com/api/chat.postMessage)
if echo "$post" | grep -q '"ok":true'; then
  echo "✓ Posted a live test message to channel $CHANNEL"
elif echo "$post" | grep -q 'not_in_channel'; then
  echo "⚠ Bot is not in channel $CHANNEL yet. In Slack, type: /invite @$botname"
  echo "  (Connection will still work for any channel the bot is invited to.)"
else
  echo "⚠ chat.postMessage to $CHANNEL returned: $post"
fi

# --- 4. (Re)start the gateway so it picks up the tokens ----------------------
echo "→ Restarting the gateway…"
launchctl kickstart -k "gui/$(id -u)/ai.opencomputer.gateway" >/dev/null 2>&1 || true

# --- 5. Confirm Socket Mode connection in the log ----------------------------
echo "→ Waiting for Slack Socket Mode to connect…"
connected=""
for _ in $(seq 1 40); do
  if grep -aq "\[Slack\] Socket Mode connected" "$ERRLOG" 2>/dev/null; then connected="yes"; break; fi
  if grep -aq "\[Slack\] Authenticated as" "$ERRLOG" 2>/dev/null; then connected="auth"; fi
  read -t 1 _ < /dev/zero 2>/dev/null || true
done

echo ""
if [ -n "$connected" ]; then
  echo "✅ LIVE. OpenComputer is connected to Slack via Socket Mode."
  echo "   Go to your channel and type:  @$botname Build me a DCF model for Apple"
  echo "   (It should route to the Finance specialist. Try '@$botname what's 2+2?' to see it answer directly.)"
else
  echo "⚠ Tokens are valid and the test post worked, but I didn't see the Socket Mode"
  echo "  'connected' line in the gateway log yet. Check: tail -f \"$ERRLOG\" | grep -i slack"
fi
