---
name: slack-onboarding
description: This skill should be used when the user asks to "connect to Slack", "set up Slack", "add OpenComputer to Slack", "install the Slack app", "go live on Slack", "create the Slack app", "@oc / @OpenComputer in Slack isn't responding", or mentions Slack tokens (xoxb/xapp), Socket Mode, or the Slack app manifest. Walks an operator end to end from zero to a live, @-mentionable OpenComputer in their Slack workspace, and fixes the common failures.
version: 1.0.0
platforms: [linux, macos, windows]
metadata:
  opencomputer:
    tags: [slack, messaging, onboarding, gateway, socket-mode, setup]
    related_skills: [gateway-control, verification-before-completion]
---

# Slack Onboarding

Take OpenComputer from zero to a live, `@OpenComputer` / `@oc`-mentionable agent in a
Slack workspace, with automatic routing to specialist profiles. This skill captures the
exact, tested path plus the failures that bite every first-timer. It does NOT cover writing
new Slack features — only connecting an existing OpenComputer install to a workspace.

## What "done" looks like

Tagging `@OpenComputer hi` in a Slack channel gets a reply; a domain request like
`@OpenComputer build me a DCF model` routes to the Finance specialist; a general question
is answered directly. The gateway log shows `[Slack] Socket Mode connected`.

## Prerequisites

- OpenComputer installed with a working gateway (`hermes`/`oc` CLI on PATH; `gateway run`
  works). Confirm with `curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8642/v1/models`.
- Admin access to the target Slack workspace (creating an app requires it).
- `~/.hermes/.env` writable (tokens are stored here, never committed).

## The five required pieces (and the gotcha for each)

1. **A Slack app** configured from the OpenComputer manifest (scopes, events, Socket Mode).
2. **Bot token** `xoxb-…` — from installing the app. Used for messaging.
3. **App-level token** `xapp-…` — generated with scope **`connections:write`** (NOT
   `app_configurations:write`). This is the #1 failure: the wrong scope yields
   `missing_scope, needed: connections:write` and Socket Mode never connects.
4. **The `slack-bolt` library** installed in the gateway venv. If missing, the Slack adapter
   silently never starts and there are ZERO `[Slack]` lines in the log.
5. **The bot invited** to each target channel (`/invite @OpenComputer`), or it cannot post.

## Procedure

### Step 1 — Generate the manifest

```bash
hermes slack manifest --write   # writes ~/.hermes/slack-manifest.json (Socket Mode + all scopes/events)
```

### Step 2 — Create/configure the app

Two paths. Prefer the automated one when the operator can supply Slack **app-configuration
tokens** (an `xoxe.xoxp-…` access token + `xoxe-…` refresh token from
https://api.slack.com/reference/manifests#config-tokens).

- **Automated (no clicking):** run `scripts/setup_slack_app.py`. It reads the config tokens
  from `~/.hermes/.env` (`SLACK_CONFIG_ACCESS_TOKEN`, `SLACK_CONFIG_REFRESH_TOKEN`),
  validates + applies the manifest via the Slack App Management API
  (`apps.manifest.create`/`update`), rotates the access token if expired, and writes
  `SLACK_APP_ID` to `.env`. Pass `--app-id A0…` to update an existing app instead of creating one.
- **Manual:** at https://api.slack.com/apps → Create New App → From an app manifest → pick the
  workspace → paste the contents of `~/.hermes/slack-manifest.json` → Create.

### Step 3 — App-level token (`xapp-`, scope `connections:write`)

Basic Information → App-Level Tokens → Generate Token and Scopes → add scope
**`connections:write`** → Generate → copy the `xapp-…`. Save it:
`SLACK_APP_TOKEN=xapp-…` in `~/.hermes/.env`. (App-level token scopes cannot be edited after
creation — regenerate if the scope is wrong.)

### Step 4 — Install the app → bot token (`xoxb-`)

Install App → Install to Workspace → Allow → copy the **Bot User OAuth Token** `xoxb-…`. Save
it: `SLACK_BOT_TOKEN=xoxb-…` in `~/.hermes/.env`. If the Install button is greyed out with
"Add at least one permission scope," the page is stale — reload it (the manifest already added
the scopes; confirm with `apps.manifest.export`).

### Step 5 — Go live (one command, self-verifying)

```bash
skills/slack-onboarding/scripts/go_live.sh
```

It: ensures `slack-bolt`/`slack-sdk`/`aiohttp` are in the gateway venv (installs the pinned
versions if missing — the silent-no-Slack-lines fix), validates both runtime tokens against
the Slack API, posts a live "connected" message to `SLACK_HOME_CHANNEL`, restarts the gateway,
and confirms `[Slack] Socket Mode connected` in the log. Then invite the bot
(`/invite @OpenComputer`) in any channel and test with `@OpenComputer hi`.

### Step 6 — Enable automatic routing (optional but recommended)

In `~/.hermes/config.yaml`:

```yaml
personas:
  auto_route: { enabled: true, platforms: [slack], confidence: 0.6, sticky: true, announce: true, timeout: 8 }
```

Then restart the gateway. Domain prompts route to specialists; general prompts answer directly.
See `website/docs/user-guide/messaging/slack.md` for the full routing reference.

## Verification

```bash
# Socket Mode up?
grep -a "\[Slack\] Socket Mode connected" ~/Library/Logs/opencomputer/gateway.err.log | tail -1
# Tokens valid?
curl -s -H "Authorization: Bearer $SLACK_BOT_TOKEN" https://slack.com/api/auth.test
```

Then, in Slack: `@OpenComputer hi` → expect a reply. If no reply, see
`references/troubleshooting.md` (it maps every symptom to its fix).

## Pitfalls (the ones that actually happen)

- **No `[Slack]` lines at all** → `slack-bolt` not installed in the gateway venv. `go_live.sh`
  fixes this; or `uv pip install "slack-bolt==1.27.0" "slack-sdk==3.40.1" "aiohttp==3.13.4"`.
- **`missing_scope, needed: connections:write`** → the app-level token has the wrong scope.
  Regenerate it with `connections:write` (Step 3).
- **`not_in_channel` when posting** → invite the bot: `/invite @OpenComputer`.
- **Connected but ignores @mentions, log says `Unauthorized user: U… on slack`** → an allowlist for
  another platform (e.g. `TELEGRAM_ALLOWED_USERS`) puts the gateway in allowlist mode for ALL
  platforms. Add the Slack user IDs (printed in the warning): `SLACK_ALLOWED_USERS=U0XXXX,U0YYYY` in
  `~/.hermes/.env`, then restart. (`SLACK_ALLOW_ALL_USERS=true` opens it to the whole workspace — only
  on a trusted one.)
- **Restarts do nothing / "Gateway already running (PID …)" / stale-looking logs** → an orphan
  manually-started gateway holds port :8642 and the lock. Kill it (`kill -9 <pid>`) and make the
  launchd gateway run `oc gateway run --replace` so it always takes over cleanly. Active logs are the
  newest-mtime files in `~/Library/Logs/opencomputer/`.
- **Config changes ignored after editing `~/.hermes/config.yaml` or `.env`** → the gateway
  reads them at startup; restart it: `launchctl kickstart -k gui/$(id -u)/ai.opencomputer.gateway`
  (macOS) or restart `hermes gateway run`.
- **Greyed-out Install button** → stale browser page; reload.

## What is preconfigured for clones/forks vs. what stays local

Committed (so any clone is ready): the manifest generator (`hermes slack manifest`), this
skill, `go_live.sh`, `setup_slack_app.py`, and the `personas.auto_route` config shape in docs.
NEVER committed: the tokens themselves (`SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`,
`SLACK_CONFIG_*`) — those live only in each operator's `~/.hermes/.env`. Each new operator runs
this skill once to mint their own tokens.

## Additional resources

- `scripts/setup_slack_app.py` — create/configure the Slack app via the App Management API.
- `scripts/go_live.sh` — install libs, validate tokens, post test, restart, verify connection.
- `references/troubleshooting.md` — symptom → cause → fix for every known failure.
- `references/manifest-and-tokens.md` — the four Slack token types explained (xoxb, xapp,
  xoxe.xoxp, xoxe) and which scope each needs.
