# Slack: the four token types (and which scope each needs)

Slack has several token types that are easy to confuse. Getting them straight is most of
what makes Slack onboarding hard. This is the map.

| Token | Prefix | Where it comes from | What it is for | Critical scope |
|-------|--------|---------------------|----------------|----------------|
| Bot token | `xoxb-` | Install App → Install to Workspace | Messaging: read/post messages, react, upload files | the bot scopes in the manifest |
| App-level token | `xapp-` | Basic Information → App-Level Tokens → Generate | Opening the Socket Mode WebSocket | **`connections:write`** |
| Config access token | `xoxe.xoxp-` | api.slack.com/reference/manifests#config-tokens | App Management API (create/update/export the app via manifest) | `app_configurations:write` |
| Config refresh token | `xoxe-` | same page, paired with the access token | Rotating the (12h) config access token | n/a |

Runtime (what the gateway needs to RUN): `xoxb-` + `xapp-`.
Automation (what configures the APP without clicking): `xoxe.xoxp-` + `xoxe-`.

## The single most common mistake

Generating the app-level token with `app_configurations:write` instead of
`connections:write`. They sound similar; only `connections:write` opens Socket Mode.
Symptom: `missing_scope, needed: connections:write, provided: app_configurations:write`.

## Where each token lives in OpenComputer

All in `~/.hermes/.env` (gitignored — never committed):

```
SLACK_BOT_TOKEN=xoxb-...
SLACK_APP_TOKEN=xapp-...
SLACK_HOME_CHANNEL=C0XXXXXXX        # optional: default delivery channel
SLACK_CONFIG_ACCESS_TOKEN=xoxe.xoxp-...   # only if automating app config
SLACK_CONFIG_REFRESH_TOKEN=xoxe-...
SLACK_APP_ID=A0XXXXXXX                     # written by setup_slack_app.py
```

`config.py` auto-enables the Slack platform when `SLACK_BOT_TOKEN` is present; the gateway
then starts the Slack adapter and connects Socket Mode using `SLACK_APP_TOKEN`.

## The manifest

`hermes slack manifest --write` writes `~/.hermes/slack-manifest.json` pre-configured with:
- app + bot display name **OpenComputer** (so `@OpenComputer` works natively),
- all required bot scopes (`app_mentions:read`, `channels:history`, `chat:write`, …),
- event subscriptions (`app_mention`, `message.channels`, `message.groups`, `message.im`),
- `socket_mode_enabled: true`.

It does NOT (cannot) include the app-level token or install the app — those are the two
manual/OAuth steps that mint `xapp-` and `xoxb-` respectively.

## App Management API quick reference (used by setup_slack_app.py)

All POST to `https://slack.com/api/<method>` with the `xoxe.xoxp-` access token:
- `apps.manifest.validate` — check a manifest (and the token) without changing anything.
- `apps.manifest.create` — create a new app from a manifest → returns `app_id` + credentials.
- `apps.manifest.update` — apply a manifest to an existing `app_id`.
- `apps.manifest.export` — read back the current manifest (ground-truth verification).
- `apps.manifest.delete` — delete an app (clean up duplicates).
- `tooling.tokens.rotate` — exchange the `xoxe-` refresh token for a fresh access token.

There is no public API to mint app-level (`xapp-`) tokens or to perform the workspace install
(`xoxb-`); both require the operator in the browser.
