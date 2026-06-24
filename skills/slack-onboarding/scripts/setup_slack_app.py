#!/usr/bin/env python3
"""Create or update the OpenComputer Slack app via the Slack App Management API.

Uses app-configuration tokens (no browser clicking) to apply the OpenComputer
manifest to a Slack app: correct scopes, event subscriptions, Socket Mode, and the
"OpenComputer" display name. Rotates the access token automatically if expired.

Prerequisites in ~/.hermes/.env:
  SLACK_CONFIG_ACCESS_TOKEN=xoxe.xoxp-...   # app-configuration access token
  SLACK_CONFIG_REFRESH_TOKEN=xoxe-...       # app-configuration refresh token
Generate both at https://api.slack.com/reference/manifests#config-tokens

And the manifest at ~/.hermes/slack-manifest.json (run: hermes slack manifest --write).

Usage:
  python3 setup_slack_app.py                 # create a new app from the manifest
  python3 setup_slack_app.py --app-id A0XXX  # update an existing app instead
  python3 setup_slack_app.py --delete A0YYY  # delete an app (e.g. a duplicate)

Does NOT mint runtime tokens: the bot token (xoxb-) still needs an install, and the
app-level token (xapp-) is generated in Basic Information with scope connections:write.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.parse
import urllib.request

ENV = os.path.expanduser("~/.hermes/.env")
MANIFEST = os.path.expanduser("~/.hermes/slack-manifest.json")


def _read_env() -> dict:
    out = {}
    if os.path.isfile(ENV):
        for line in open(ENV, encoding="utf-8"):
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.strip().split("=", 1)
                out[k] = v
    return out


def _set_env(key: str, value: str) -> None:
    txt = open(ENV, encoding="utf-8").read() if os.path.isfile(ENV) else ""
    txt = re.sub(rf"(?m)^{re.escape(key)}=.*\n", "", txt)
    if not txt.endswith("\n"):
        txt += "\n"
    open(ENV, "w", encoding="utf-8").write(txt + f"{key}={value}\n")


def call(method: str, params: dict) -> dict:
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(f"https://slack.com/api/{method}", data=data)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def _rotate(refresh: str) -> str | None:
    rot = call("tooling.tokens.rotate", {"refresh_token": refresh})
    if not rot.get("ok"):
        print(f"  token rotate failed: {rot.get('error')}", file=sys.stderr)
        return None
    _set_env("SLACK_CONFIG_ACCESS_TOKEN", rot["token"])
    if rot.get("refresh_token"):
        _set_env("SLACK_CONFIG_REFRESH_TOKEN", rot["refresh_token"])
    print("  rotated + saved fresh config tokens")
    return rot["token"]


def _ensure_access(env: dict) -> str:
    access = env.get("SLACK_CONFIG_ACCESS_TOKEN", "")
    refresh = env.get("SLACK_CONFIG_REFRESH_TOKEN", "")
    if not access:
        sys.exit("SLACK_CONFIG_ACCESS_TOKEN not in ~/.hermes/.env. Get config tokens at "
                 "https://api.slack.com/reference/manifests#config-tokens")
    # Probe with a harmless validate; rotate on expiry.
    manifest = open(MANIFEST, encoding="utf-8").read()
    v = call("apps.manifest.validate", {"token": access, "manifest": manifest})
    if not v.get("ok") and v.get("error") in ("token_expired", "invalid_auth", "not_authed"):
        if not refresh:
            sys.exit("Access token expired and no SLACK_CONFIG_REFRESH_TOKEN to rotate with.")
        print("→ access token expired; rotating…")
        access = _rotate(refresh) or sys.exit("could not rotate config token")
    return access


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--app-id", help="update this existing app instead of creating one")
    ap.add_argument("--delete", help="delete this app id and exit")
    args = ap.parse_args()

    if not os.path.isfile(MANIFEST):
        sys.exit(f"Manifest not found at {MANIFEST}. Run: hermes slack manifest --write")
    env = _read_env()
    access = _ensure_access(env)
    manifest = open(MANIFEST, encoding="utf-8").read()

    if args.delete:
        d = call("apps.manifest.delete", {"token": access, "app_id": args.delete})
        print("delete ok:", d.get("ok"), "| error:", d.get("error"))
        return 0 if d.get("ok") else 1

    if args.app_id:
        r = call("apps.manifest.update", {"token": access, "app_id": args.app_id, "manifest": manifest})
        print("update ok:", r.get("ok"), "| error:", r.get("error"))
        if r.get("ok"):
            _set_env("SLACK_APP_ID", args.app_id)
        else:
            print(json.dumps(r.get("errors", r), indent=1)[:1200])
            return 1
        app_id = args.app_id
    else:
        r = call("apps.manifest.create", {"token": access, "manifest": manifest})
        print("create ok:", r.get("ok"), "| error:", r.get("error"))
        if not r.get("ok"):
            print(json.dumps(r, indent=1)[:1200])
            return 1
        app_id = r.get("app_id")
        _set_env("SLACK_APP_ID", app_id)
        print("APP_ID:", app_id)

    # Confirm the applied config via export (ground truth).
    e = call("apps.manifest.export", {"token": access, "app_id": app_id})
    if e.get("ok"):
        m = e["manifest"]
        scopes = (m.get("oauth_config", {}).get("scopes", {}) or {}).get("bot", [])
        print(f"  name={m.get('display_information', {}).get('name')} "
              f"bot_scopes={len(scopes)} socket_mode={m.get('settings', {}).get('socket_mode_enabled')}")
    print("\nNext:")
    print(f"  1. App-level token: https://api.slack.com/apps/{app_id}/general "
          "→ App-Level Tokens → Generate (scope: connections:write) → SLACK_APP_TOKEN")
    print(f"  2. Install: https://api.slack.com/apps/{app_id}/install-on-team "
          "→ Install to Workspace → copy Bot token → SLACK_BOT_TOKEN")
    print("  3. Run: skills/slack-onboarding/scripts/go_live.sh")
    return 0


if __name__ == "__main__":
    sys.exit(main())
