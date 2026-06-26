---
name: x-reply-engine
description: Automated notification processing and intelligent reply workflow for X/Twitter. References x-read, x-post, and x-engage for commands.
tags: [x, twitter, reply, automation, notifications, engagement, workflow]
version: 1.0.0
---

# X/Twitter — Reply Engine

Automated workflow for processing notifications and generating contextual replies on X/Twitter.

## When to Use This Skill

- Processing and responding to notifications in bulk
- Setting up automated reply workflows
- Building engagement loops (reply → like → follow)
- Managing high-volume notification inboxes
- Prioritizing which mentions deserve replies

## Prerequisites

- OpenCLI installed and authenticated
- Chrome lifecycle: see **x-post § Chrome Lifecycle**
- Notification fetching: see **x-read** (owns `notifications`)
- Reply posting: see **x-post** (owns `reply`)
- Engagement actions: see **x-engage** (owns `like`, `hide-reply`)

## Reply Engine Architecture

```
┌────────────────┐     ┌─────────────────┐     ┌──────────────┐
│ Fetch Notifs   │────▶│  Classify &     │────▶│  Execute     │
│ (x-read)       │     │  Prioritize     │     │  Response    │
└────────────────┘     └─────────────────┘     └──────────────┘
                              │                        │
                              ▼                        ▼
                       ┌─────────────┐         ┌─────────────┐
                       │  Skip/Hide  │         │ Reply + Like│
                       │  (x-engage) │         │ (x-post +   │
                       └─────────────┘         │  x-engage)  │
                                               └─────────────┘
```

## Notification Classification

### Priority Tiers

| Priority | Type | Action |
|---|---|---|
| P1 — High | Direct question, collab request, high-follower mention | Reply thoughtfully within 1 hour |
| P2 — Medium | Positive mention, quote tweet, genuine reply | Reply or like within 4 hours |
| P3 — Low | Generic like, follow notification | Like back, no reply needed |
| P4 — Ignore | Spam, bots, hate, irrelevant | Hide reply or block |

### Classification Rules

```bash
# P1 indicators:
# - Contains "?" (question)
# - Author has > 5000 followers
# - Contains "DM", "collab", "work together", "interview"
# - Is a reply to your thread (engaged reader)

# P4 indicators:
# - Author has < 10 followers and account < 30 days old
# - Contains spam patterns (crypto, "check my pin", link farms)
# - Repeated identical messages
```

## Reply Engine Script

```bash
#!/bin/bash
# /root/.hermes/scripts/x-reply-engine.sh
# Process notifications and generate appropriate responses

STATE_FILE="/root/.hermes/state/x-reply-engine-last-id.txt"
LOG_FILE="/root/.hermes/logs/x-reply-engine.log"
PROCESSED_DIR="/root/.hermes/state/x-processed-notifs"

mkdir -p "$(dirname $STATE_FILE)" "$PROCESSED_DIR"

# 1. Fetch notifications (see x-read for command)
notifications=$(opencli twitter notifications --limit 15 -f json 2>&1)
if [ $? -ne 0 ]; then
  echo "[$(date -Iseconds)] ERROR fetching notifications" >> "$LOG_FILE"
  exit 1
fi

# 2. Get last processed ID
last_id=""
[ -f "$STATE_FILE" ] && last_id=$(cat "$STATE_FILE")

# 3. Process each new notification
echo "$notifications" | jq -c '.[]' | while read -r notif; do
  id=$(echo "$notif" | jq -r '.id')

  # Skip already processed
  [ "$id" = "$last_id" ] && break
  [ -f "$PROCESSED_DIR/$id" ] && continue

  type=$(echo "$notif" | jq -r '.type // "unknown"')
  author=$(echo "$notif" | jq -r '.author // "unknown"')
  url=$(echo "$notif" | jq -r '.url // ""')
  text=$(echo "$notif" | jq -r '.text // ""')

  echo "[$(date -Iseconds)] Processing: type=$type author=@$author" >> "$LOG_FILE"

  case "$type" in
    reply|mention)
      # Like the mention (see x-engage)
      if [ -n "$url" ]; then
        opencli twitter like "$url" -f json > /dev/null 2>&1
        echo "[$(date -Iseconds)] Liked mention from @$author" >> "$LOG_FILE"
      fi

      # Flag for manual reply if it contains a question
      if echo "$text" | grep -q "?"; then
        echo "[$(date -Iseconds)] NEEDS REPLY (question): @$author $url" >> "$LOG_FILE"
      fi
      ;;

    follow)
      echo "[$(date -Iseconds)] New follower: @$author" >> "$LOG_FILE"
      ;;

    like|retweet)
      # Just log, no action needed
      echo "[$(date -Iseconds)] $type from @$author" >> "$LOG_FILE"
      ;;
  esac

  # Mark as processed
  touch "$PROCESSED_DIR/$id"
done

# 4. Update state
newest=$(echo "$notifications" | jq -r '.[0].id // empty')
[ -n "$newest" ] && echo "$newest" > "$STATE_FILE"

# 5. Cleanup old processed markers (keep 7 days)
find "$PROCESSED_DIR" -mtime +7 -delete 2>/dev/null
```

## Reply Best Practices

### Reply Framework (ARQA)
1. **Acknowledge** — show you read their message
2. **Respond** — answer their question or address their point
3. **Question** — ask a follow-up to continue the conversation
4. **Add value** — share an insight, resource, or perspective

### Reply Templates by Situation

**To a question:**
```
[Direct answer in 1-2 sentences]

[Optional: brief elaboration or nuance]

[Follow-up question or "hope that helps!"]
```

**To a positive mention:**
```
[Appreciation — not just "thanks"]

[Add value — share related insight or context]
```

**To constructive criticism:**
```
[Acknowledge the point — don't get defensive]

[Your perspective or what you'd do differently]

[Genuine question showing openness]
```

**To a quote-tweet of your content:**
```
[Engage with their commentary specifically]

[Add context they might not have]
```

## Engagement Loop Pattern

For maximum growth, combine reply engine with engagement:

1. **Someone replies to you** → Like their reply + reply back (keeps thread active)
2. **Someone quotes you** → Like + reply to their quote (shows you're engaged)
3. **New follower** → Check their recent tweets, like 1-2 (they'll notice)
4. **Someone asks a question** → Reply + like (reply shows in their mentions AND your timeline)

## Automated Response Safety

**Never auto-reply without human review for:**
- Controversial topics
- Personal attacks (don't engage)
- Questions requiring nuanced answers
- Anything from verified/high-follower accounts

**Safe to auto-act:**
- Liking mentions (always safe)
- Liking replies to your threads
- Hiding obvious spam replies
- Logging for later review

## Cron Schedule

```bash
# Run reply engine every 20 minutes during active hours
*/20 8-23 * * * /bin/bash /root/.hermes/scripts/x-reply-engine.sh

# Don't run overnight (1am-7am) to save rate limits
```

## Pitfalls

1. **Don't auto-reply to everything** — auto-like is safe, auto-reply is risky. Flag for review.
2. **Rate limits compound** — reply engine + mention monitor + keyword monitor all hit API. Stagger schedules.
3. **Chrome conflicts** — only one script can use Chrome at a time. Use lockfiles or stagger by 5+ min.
4. **Reply ≠ new post** — replies use `opencli twitter reply "url" "text"` (see **x-post**), not `post`.
5. **Like before replying** — liking first signals you read their message. Better engagement.
6. **Command ownership** — this skill defines the *workflow*. Commands used:
   - Notifications: see **x-read**
   - Reply: see **x-post**
   - Like, hide-reply: see **x-engage**
7. **Chrome lifecycle** — see x-post § Chrome Lifecycle for browser troubleshooting.
