# Slack Onboarding — Troubleshooting (symptom → cause → fix)

Every entry here was hit during a real go-live. Map the symptom, apply the fix.

## `@OpenComputer` / `@oc` gets no reply, and there are ZERO `[Slack]` lines in the log
**Cause:** `slack-bolt` is not installed in the gateway venv, so the Slack adapter never
starts (it fails to import silently and the gateway runs other platforms only).
**Check:** `<gateway-venv>/bin/python3 -c "import slack_bolt"` → ModuleNotFoundError.
**Fix:** `uv pip install --python <gateway-venv>/bin/python "slack-bolt==1.27.0" "slack-sdk==3.40.1" "aiohttp==3.13.4"` then restart the gateway. `go_live.sh` does this automatically.

## Socket Mode never connects; log/test shows `missing_scope, needed: connections:write, provided: app_configurations:write`
**Cause:** the app-level token (`xapp-`) was generated with the wrong scope. Socket Mode opens
its WebSocket via `apps.connections.open`, which requires **`connections:write`**.
`app_configurations:write` is for the App Management API, not Socket Mode.
**Fix:** Basic Information → App-Level Tokens → Generate Token and Scopes → add
**`connections:write`** → Generate → copy the new `xapp-` → set `SLACK_APP_TOKEN` →
re-run `go_live.sh`. (Scopes on an existing app-level token cannot be edited; generate a new one.)
**Verify a token before trusting it:**
`curl -s -H "Authorization: Bearer $SLACK_APP_TOKEN" -X POST https://slack.com/api/apps.connections.open`
→ expect `"ok":true`.

## Posting fails with `not_in_channel`
**Cause:** the bot is not a member of the channel.
**Fix:** in that Slack channel, type `/invite @OpenComputer`. DMs never need this.

## Gateway connected to Slack but ignores @mentions: `WARNING gateway.run: Unauthorized user: U... on slack`
**Cause:** an allowlist exists for ANY platform (e.g. `TELEGRAM_ALLOWED_USERS` is set), which puts
the gateway in allowlist mode for ALL platforms. With no `SLACK_ALLOWED_USERS`, every Slack user is
denied. The Slack adapter IS connected (`gateway_state.json` slack state = "connected"); messages
are received then rejected.
**Find the user's Slack ID:** it is printed in the warning, e.g. `Unauthorized user: U0BAL0LUTGX`.
**Fix (scoped, preferred):** add the IDs to `~/.hermes/.env`:
`SLACK_ALLOWED_USERS=U0XXXXXXX,U0YYYYYYY` then restart the gateway.
**Fix (open workspace, broader — only if intended):** `SLACK_ALLOW_ALL_USERS=true`. This lets ANY
workspace member invoke a shell-capable agent; use only on a trusted workspace.

## Restarts seem to do nothing; logs look stale; "❌ Gateway already running (PID …)"
**Cause:** a gateway started manually via `oc gateway restart` (or an old run) diverged from the
launchd-managed one and holds port :8642 with a stale lock. `launchctl kickstart` then spawns a
launchd gateway that fails to bind the port and exits (crash-loops), so config/token/library changes
never take effect — and you may be reading a stale log file while the live process logs elsewhere.
**Diagnose:**
- `lsof -nP -iTCP:8642 -sTCP:LISTEN` → the PID actually serving.
- `ps -o pid,lstart -p <pid>` → if it started long before your changes, it is stale.
- `ls -lat ~/Library/Logs/opencomputer/` → the log with the newest mtime is the ACTIVE one
  (`gateway.out.log` for stdout/banner, `gateway.err.log` for Python logging/warnings).
**Fix:**
1. Kill the stale process: `kill -9 <pid>` (verify with `ps -p <pid>`; a `ZN <defunct>` is dead).
2. Make the launchd gateway self-healing so this cannot recur: ensure its plist runs
   `oc gateway run --replace` (the `--replace` flag makes it take over any stale lock instead of
   aborting). Edit `~/Library/LaunchAgents/ai.opencomputer.gateway.plist` ProgramArguments, then
   `launchctl bootout gui/$(id -u)/ai.opencomputer.gateway && launchctl bootstrap gui/$(id -u) <plist>`.
3. After that, logs always land in `~/Library/Logs/opencomputer/gateway.{out,err}.log`.

## Install button greyed out: "Add at least one permission scope to install this app"
**Cause:** stale browser page rendered before the manifest applied the scopes (or the app
genuinely has no bot scopes).
**Fix:** reload the page (⌘R). Confirm scopes really exist via the API:
`apps.manifest.export` should list 14 bot scopes. If it does, it is purely a stale page.

## Edited `~/.hermes/config.yaml` or `~/.hermes/.env` but nothing changed
**Cause:** the gateway reads config and `.env` once at startup; there is no hot reload.
**Fix (macOS launchd):** `launchctl kickstart -k gui/$(id -u)/ai.opencomputer.gateway`.
**Fix (foreground):** restart the `hermes gateway run` process.

## `auth.test` fails with `invalid_auth` / `not_authed`
**Cause:** the bot token is wrong, revoked, or from a different app.
**Fix:** Install App page → copy the current **Bot User OAuth Token** (`xoxb-`) → update
`SLACK_BOT_TOKEN`. After any scope change you must reinstall, which rotates the bot token.

## App-configuration token expired (automation path)
**Symptom:** `apps.manifest.*` returns `token_expired`.
**Cause:** `xoxe.xoxp-` access tokens expire ~12h; refresh with the `xoxe-` refresh token.
**Fix:** `setup_slack_app.py` rotates automatically via `tooling.tokens.rotate` and saves the
new pair to `.env`. Manually: `tooling.tokens.rotate` with `refresh_token=<xoxe-…>`.

## Two apps / duplicate "OpenComputer" apps
**Cause:** created via both the UI and the API, or created twice.
**Fix:** keep the one whose `xapp-`/`xoxb-` you are using; delete the other:
`setup_slack_app.py --delete A0XXXXXXX`.

## Telegram errors flooding the log while debugging Slack
**Cause:** unrelated — a separate platform's connectivity issue. It does not affect Slack.
**Fix:** ignore for Slack purposes; filter with `grep -i slack`.

## langfuse / opentelemetry "Exception ignored" spam on restart
**Cause:** unrelated pre-existing telemetry library version interaction; benign shutdown noise.
**Fix:** none required for Slack; the gateway is healthy if `:8642/v1/models` returns 200.
