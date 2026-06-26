---
name: x-engage
description: Engage with X/Twitter content via OpenCLI — like, unlike, retweet, unretweet, bookmark, unbookmark, hide replies, block, unblock.
tags: [x, twitter, engage, like, retweet, bookmark, block, opencli]
version: 1.0.0
---

# X/Twitter — Engagement Actions

Perform engagement actions on X/Twitter content using OpenCLI.

## When to Use This Skill

- Liking or unliking tweets
- Retweeting or undoing retweets
- Bookmarking or unbookmarking tweets
- Hiding spam/bot replies on your tweets
- Blocking or unblocking users

## Prerequisites

- OpenCLI installed and authenticated
- Chrome lifecycle: see **x-post § Chrome Lifecycle**

## Commands

### Like / Unlike

```bash
opencli twitter like "https://x.com/user/status/123456" -f json
opencli twitter unlike "https://x.com/user/status/123456" -f json
```

### Retweet / Unretweet

```bash
opencli twitter retweet "https://x.com/user/status/123456" -f json
opencli twitter unretweet "https://x.com/user/status/123456" -f json
```

### Bookmark / Unbookmark

```bash
opencli twitter bookmark "https://x.com/user/status/123456" -f json
opencli twitter unbookmark "https://x.com/user/status/123456" -f json
```

### Hide Reply

Hide a reply on your own tweet (moves it behind "Show more replies"):
```bash
opencli twitter hide-reply "https://x.com/replier/status/789012" -f json
```

### Block / Unblock

```bash
opencli twitter block username -f json
opencli twitter unblock username -f json
```

Note: `block` and `unblock` take a **username** (no @), not a tweet URL.

## Output Format

Always use `-f json`. Typical response:
```json
{
  "status": "success",
  "action": "like",
  "url": "https://x.com/user/status/123456"
}
```

## Common Patterns

### Like and retweet in sequence
```bash
url="https://x.com/user/status/123456"
opencli twitter like "$url" -f json
opencli twitter retweet "$url" -f json
```

### Bookmark for later reading
```bash
# Save interesting tweets from search results (see x-read for search)
opencli twitter bookmark "https://x.com/user/status/123456" -f json
```

### Clean up spam replies
```bash
# Hide bot replies on your tweet
opencli twitter hide-reply "https://x.com/spammer/status/789" -f json
opencli twitter block spammer_username -f json
```

## Pitfalls

1. **URL required** — like, unlike, retweet, unretweet, bookmark, unbookmark, and hide-reply all take a full tweet URL.
2. **Username for block/unblock** — `block username` not `block "url"`. No @ prefix.
3. **Idempotent actions** — liking an already-liked tweet or retweeting an already-retweeted tweet may return success or a no-op. Check state first if needed.
4. **Rate limits** — engagement actions are rate-limited. Space bulk operations (e.g., liking multiple tweets) at least 5 seconds apart.
5. **hide-reply only works on replies to YOUR tweets** — cannot hide replies on other people's tweets.
6. **Chrome lifecycle** — see x-post § Chrome Lifecycle for browser troubleshooting.
