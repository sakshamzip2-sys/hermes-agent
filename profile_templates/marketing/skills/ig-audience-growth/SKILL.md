---
name: ig-audience-growth
description: Instagram audience growth strategy — owns follow and unfollow commands. Targeting, follow-back ratios, and growth playbooks.
tags: [instagram, growth, follow, unfollow, audience, strategy]
version: 1.0.0
---

# Instagram — Audience Growth

Strategic audience growth on Instagram. This skill owns the `follow` and `unfollow` commands and provides targeting strategies.

## When to Use This Skill

- Following or unfollowing users
- Building a targeted audience
- Follow-back ratio management
- Identifying high-value accounts to follow
- Unfollowing non-followers

## Prerequisites

- OpenCLI installed and authenticated
- Chrome lifecycle: see **x-post § Chrome Lifecycle**
- Profile/follower data: see **ig-read** (owns `profile`, `followers`, `following`)

## Commands

### Follow a User

```bash
opencli instagram follow username -f json
```

### Unfollow a User

```bash
opencli instagram unfollow username -f json
```

**Note:** Unlike X/Twitter, Instagram has no `follow-batch` command. Batch follows must be scripted manually with delays.

## Output Format

Always use `-f json`. Typical response:
```json
{
  "status": "success",
  "username": "target_user"
}
```

## Batch Follow Script

Since there's no native batch command, script it with delays:

```bash
#!/bin/bash
# /root/.hermes/scripts/ig-batch-follow.sh
# Usage: ./ig-batch-follow.sh "user1,user2,user3"

USERNAMES="$1"
DELAY=60  # seconds between follows — Instagram is stricter than X

IFS=',' read -ra USERS <<< "$USERNAMES"
for user in "${USERS[@]}"; do
  echo "[$(date -Iseconds)] Following @$user..."
  result=$(opencli instagram follow "$user" -f json 2>&1)
  echo "[$(date -Iseconds)] Result: $result"
  sleep "$DELAY"
done
```

## Growth Strategy Playbooks

### Playbook 1: Niche Targeting

1. **Find niche leaders** via search (see **ig-read**):
   ```bash
   opencli instagram search "AI engineer" -f json
   ```

2. **Check their followers for active users** (see **ig-read**):
   ```bash
   opencli instagram followers niche_leader --limit 50 -f json
   ```

3. **Filter for quality** — look for:
   - Non-private accounts (can see their content)
   - Active posters (check with `opencli instagram user username --limit 3 -f json`)
   - Reasonable follower/following ratio

4. **Follow curated list with delays:**
   ```bash
   for user in target1 target2 target3; do
     opencli instagram follow "$user" -f json
     sleep 60
   done
   ```

### Playbook 2: Follow-Back Ratio Management

```bash
# Check current ratio (see ig-read for profile command)
opencli instagram profile thearchitsakri -f json | python3 -c "
import sys, json
d = json.load(sys.stdin)[0]
ratio = d['following'] / d['followers'] if d['followers'] > 0 else 0
print(f'Following: {d[\"following\"]}')
print(f'Followers: {d[\"followers\"]}')
print(f'Ratio: {ratio:.2f} (aim for < 1.0)')
"
```

### Playbook 3: Engage-Then-Follow

Higher follow-back rate when they recognize your name:

1. Like 2-3 of their recent posts (see **ig-engage**)
2. Comment on one post (see **ig-post**)
3. Wait a day
4. Follow them

## Rate Limits & Safety

Instagram is **much stricter** than X/Twitter:

| Action | Safe Limit | Aggressive (risky) |
|---|---|---|
| Follows/day | 20-30 | 50-60 |
| Unfollows/day | 20-30 | 50-60 |
| Spacing between follows | 60 seconds | 30 seconds |
| New accounts (< 3 months) | 10/day | 20/day |

**Action blocks:** Instagram issues temporary action blocks (24h-48h) if you follow too fast. Signs:
- "Try again later" errors
- Follows silently not registering
- Temporary inability to like/comment

**Recovery:** Stop all actions for 24-48 hours. Do not try to push through blocks.

## Targeting Criteria

**High-value follows** (likely to follow back):
- Follower/following ratio near 1.0
- Posts regularly (last post < 7 days)
- Engages with others (comments on similar accounts)
- 500-10,000 followers (accessible, not celebrity)
- Public account (can see content quality)

**Avoid following:**
- Private accounts with no posts visible
- Inactive > 30 days
- Following/follower ratio > 3.0 (follow hoarder, won't follow back)
- Very high follower count (> 100K won't notice)
- Obvious bot/spam accounts

## Pitfalls

1. **No batch command** — unlike X's `follow-batch`, IG must be scripted with manual delays.
2. **Instagram is stricter than X** — 20-30 follows/day is safe. X allows 400/day.
3. **60-second minimum between follows** — anything faster risks action blocks.
4. **Username, not URL** — `follow username` not `follow "https://..."`. No @ prefix.
5. **Unfollow timing** — wait at least 3 days after following before unfollowing (IG tracks this pattern).
6. **Action blocks are silent** — follows may appear to succeed but not register. Verify by checking the profile.
7. **Chrome lifecycle** — see x-post § Chrome Lifecycle for browser troubleshooting.
