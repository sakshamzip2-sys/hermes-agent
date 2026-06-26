---
name: x-mention-monitor
description: Cron-based X/Twitter mention and keyword monitoring workflow. References x-read for data fetching and x-post/x-engage for responses.
tags: [x, twitter, mentions, monitoring, cron, notifications, automation]
version: 1.0.0
---

# X/Twitter — Mention Monitor

Automated monitoring of mentions, keywords, and notifications on X/Twitter using cron-scheduled checks.

## When to Use This Skill

- Setting up automated mention monitoring
- Creating keyword alert workflows
- Building notification processing pipelines
- Scheduling periodic X/Twitter checks
- Monitoring brand mentions or competitor activity

## Prerequisites

- OpenCLI installed and authenticated
- Cron access on the Hermes VM
- Chrome lifecycle: see **x-post § Chrome Lifecycle**
- Data fetching commands: see **x-read** (owns `notifications`, `search`)

## Monitoring Workflow Architecture

```
┌─────────────┐     ┌──────────────┐     ┌─────────────────┐
│  Cron Job   │────▶│  Fetch Data  │────▶│  Process & Act  │
│  (schedule) │     │  (x-read)    │     │  (x-post/engage)│
└─────────────┘     └──────────────┘     └─────────────────┘
                           │
                           ▼
                    ┌──────────────┐
                    │  State File  │
                    │  (last seen) │
                    └──────────────┘
```

## Setup: Mention Monitoring Script

Create a monitoring script that tracks what's been seen:

```bash
#!/bin/bash
# /root/.hermes/scripts/x-mention-monitor.sh

STATE_FILE="/root/.hermes/state/x-last-notification-id.txt"
LOG_FILE="/root/.hermes/logs/x-mentions.log"

mkdir -p /root/.hermes/state /root/.hermes/logs

# Fetch recent notifications (see x-read for command details)
notifications=$(opencli twitter notifications --limit 10 -f json 2>&1)

if [ $? -ne 0 ]; then
  echo "[$(date -Iseconds)] ERROR: Failed to fetch notifications: $notifications" >> "$LOG_FILE"
  exit 1
fi

# Get last seen ID
last_seen=""
[ -f "$STATE_FILE" ] && last_seen=$(cat "$STATE_FILE")

# Process new notifications
echo "$notifications" | jq -c '.[]' | while read -r notif; do
  notif_id=$(echo "$notif" | jq -r '.id')

  # Skip already-seen
  if [ -n "$last_seen" ] && [ "$notif_id" = "$last_seen" ]; then
    break
  fi

  notif_type=$(echo "$notif" | jq -r '.type // "unknown"')
  notif_user=$(echo "$notif" | jq -r '.author // .username // "unknown"')
  notif_url=$(echo "$notif" | jq -r '.url // ""')

  echo "[$(date -Iseconds)] NEW: type=$notif_type user=$notif_user url=$notif_url" >> "$LOG_FILE"

  # Action based on type (customize as needed)
  case "$notif_type" in
    mention|reply)
      echo "[$(date -Iseconds)] MENTION from @$notif_user — review needed" >> "$LOG_FILE"
      ;;
    follow)
      echo "[$(date -Iseconds)] NEW FOLLOWER: @$notif_user" >> "$LOG_FILE"
      ;;
  esac
done

# Update state with newest ID
newest_id=$(echo "$notifications" | jq -r '.[0].id // empty')
if [ -n "$newest_id" ]; then
  echo "$newest_id" > "$STATE_FILE"
fi
```

## Setup: Keyword Monitoring Script

Monitor specific keywords or competitor mentions:

```bash
#!/bin/bash
# /root/.hermes/scripts/x-keyword-monitor.sh

KEYWORDS="thearchitsakri,your-brand,competitor-name"
STATE_DIR="/root/.hermes/state/keywords"
LOG_FILE="/root/.hermes/logs/x-keywords.log"

mkdir -p "$STATE_DIR"

IFS=',' read -ra TERMS <<< "$KEYWORDS"
for term in "${TERMS[@]}"; do
  state_file="$STATE_DIR/${term}-last-id.txt"
  last_seen=""
  [ -f "$state_file" ] && last_seen=$(cat "$state_file")

  # Search for keyword (see x-read for search command)
  results=$(opencli twitter search "$term" --product live --limit 5 -f json 2>&1)

  if [ $? -ne 0 ]; then
    echo "[$(date -Iseconds)] ERROR searching '$term': $results" >> "$LOG_FILE"
    continue
  fi

  newest_id=$(echo "$results" | jq -r '.[0].id // empty')
  if [ -n "$newest_id" ] && [ "$newest_id" != "$last_seen" ]; then
    new_count=$(echo "$results" | jq -r --arg last "$last_seen" '[.[] | select(.id != $last)] | length')
    echo "[$(date -Iseconds)] KEYWORD '$term': $new_count new results" >> "$LOG_FILE"
    echo "$newest_id" > "$state_file"
  fi
done
```

## Cron Schedule Setup

```bash
# Edit crontab
crontab -e

# Check mentions every 15 minutes
*/15 * * * * /bin/bash /root/.hermes/scripts/x-mention-monitor.sh

# Check keywords every 30 minutes
*/30 * * * * /bin/bash /root/.hermes/scripts/x-keyword-monitor.sh
```

**Using Hermes cron (if available):**
```python
cronjob(action='create', name='x-mention-check',
        script='x-mention-monitor.sh',
        schedule='*/15 * * * *',
        deliver='origin')
```

## Alert Integration

### Send alerts to Telegram
Add to the monitoring script after detecting new mentions:
```bash
# Uses direct Bot API (see messaging-gateway skill for token setup)
send_alert() {
  local message="$1"
  local token=$(grep TELEGRAM_BOT_TOKEN /root/.hermes/.env | cut -d= -f2)
  local chat_id=$(grep TELEGRAM_ALLOWED_USERS /root/.hermes/.env | cut -d= -f2)
  curl -s -X POST "https://api.telegram.org/bot${token}/sendMessage" \
    -H "Content-Type: application/json" \
    -d "{\"chat_id\":\"${chat_id}\",\"text\":\"${message}\",\"parse_mode\":\"HTML\"}" > /dev/null
}

# In the notification processing loop:
send_alert "New X mention from @${notif_user}: ${notif_url}"
```

## Monitoring Targets

| What to Monitor | Command (see x-read) | Frequency |
|---|---|---|
| Direct mentions | `notifications --limit 10` | Every 15 min |
| Brand keywords | `search "brand" --product live` | Every 30 min |
| Competitor activity | `search "competitor" --product live` | Every hour |
| Niche keywords | `search "keyword" --product live` | Every hour |
| Follower changes | `followers --limit 50` | Every 6 hours |

## State Management

- **State files** live in `/root/.hermes/state/`
- Store the **last seen tweet/notification ID** to avoid reprocessing
- Compare chronologically — X IDs are time-ordered (higher = newer)
- If state file is missing/empty, process only the latest batch (don't backfill)

## Pitfalls

1. **Don't run too frequently** — `notifications` and `search` use Chrome + API calls. Every 15 min is the minimum safe interval.
2. **Chrome conflicts** — if two cron jobs run simultaneously, they'll fight over Chrome. Stagger schedules or use a lockfile.
3. **State file atomicity** — write to a temp file then `mv` to avoid corruption on crash.
4. **Rate limits** — searching multiple keywords in rapid succession can trigger rate limits. Add `sleep 10` between searches.
5. **Command reference** — this skill defines the *workflow*. For actual command syntax, see **x-read** (data fetching) and **x-post** / **x-engage** (actions).
6. **Chrome lifecycle** — see x-post § Chrome Lifecycle for browser troubleshooting.
