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
