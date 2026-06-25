---
name: x-audience-growth
description: X/Twitter audience growth strategy — owns follow, unfollow, follow-batch commands. Targeting, follow-back ratios, and growth playbooks.
tags: [x, twitter, growth, follow, unfollow, audience, strategy]
version: 1.0.0
---

# X/Twitter — Audience Growth

Strategic audience growth on X/Twitter. This skill owns the `follow`, `unfollow`, and `follow-batch` commands and provides targeting strategies.

## When to Use This Skill

- Following or unfollowing users
- Batch follow operations
- Building a targeted audience
- Follow-back ratio management
- Identifying high-value accounts to follow
- Unfollowing non-followers

## Prerequisites

- OpenCLI installed and authenticated
- Chrome lifecycle: see **x-post § Chrome Lifecycle**

## Commands

### Follow a User

```bash
opencli twitter follow username -f json
```

### Unfollow a User

```bash
opencli twitter unfollow username -f json
```

### Batch Follow

Follow multiple users from a comma-separated list:
```bash
opencli twitter follow-batch "user1,user2,user3,user4,user5" -f json
```

**With delay between follows** (to avoid rate limits):
```bash
opencli twitter follow-batch "user1,user2,user3" --delay 30 -f json
```

## Output Format

Always use `-f json`. Typical response:
```json
{
  "status": "success",
  "action": "follow",
  "username": "target_user"
}
```

Batch response:
```json
{
  "results": [
    {"username": "user1", "status": "success"},
    {"username": "user2", "status": "success"},
    {"username": "user3", "status": "already_following"}
  ]
}
```

## Growth Strategy Playbooks

### Playbook 1: Niche Targeting

1. **Identify niche leaders** — search for top voices in your topic:
   ```bash
   # Find accounts posting about your topic (see x-read for search)
   opencli twitter search "AI agents" --product live -f json | jq '.[].author' | sort | uniq -c | sort -rn | head -20
   ```

2. **Follow their engaged followers** — people who reply/quote are more likely to follow back:
   ```bash
   # Get followers of a niche leader (see x-read for followers)
   opencli twitter followers niche_leader --limit 50 -f json | jq -r '.[].username'
   ```

3. **Batch follow curated list:**
   ```bash
   opencli twitter follow-batch "user1,user2,user3,user4,user5" -f json
   ```

### Playbook 2: Follow-Back Ratio Management

Maintain a healthy following/follower ratio (aim for < 1.0):

1. **Check current ratio:**
   ```bash
   opencli twitter profile -f json | jq '{following: .following_count, followers: .followers_count, ratio: (.following_count / .followers_count)}'
   ```

2. **Find non-followers to unfollow:**
   ```bash
   # Get your following list (see x-read)
   opencli twitter following --limit 200 -f json > /tmp/following.json
   # Get your followers
   opencli twitter followers --limit 200 -f json > /tmp/followers.json
   # Diff to find non-followers (manual analysis needed)
   ```

3. **Unfollow non-followers who haven't engaged:**
   ```bash
   opencli twitter unfollow inactive_user -f json
   ```

### Playbook 3: Engagement-First Growth

Follow users who are actively engaging with content in your niche:

1. **Find active repliers** on trending tweets in your niche
2. **Follow them** — they're likely to notice and check your profile
3. **Engage with their content** before/after following (see **x-engage** for like/retweet)

## Rate Limits & Safety

- **Follow limit:** ~400 follows/day (X enforces this strictly)
- **Unfollow limit:** ~400 unfollows/day
- **Spacing:** Minimum 30 seconds between individual follow/unfollow actions
- **Batch delay:** Use `--delay 30` or higher for batch operations
- **New accounts:** Much stricter limits (~50/day for first 30 days)
- **Aggressive following triggers suspensions** — never follow more than 50 accounts in an hour

## Daily Growth Routine

1. **Morning:** Check who followed you overnight (see **x-read** notifications)
2. **Research:** Find 10-20 high-value accounts to follow
3. **Batch follow:** Follow curated list with delays
4. **Engage:** Like/reply to new follows' content (see **x-engage**, **x-post**)
5. **Weekly:** Audit follow-back ratio, unfollow non-engagers

## Targeting Criteria

**High-value follows** (likely to follow back and engage):
- Active in your niche (posted in last 7 days)
- Following/follower ratio near 1.0 (follows back)
- Engages with others (replies, quotes)
- 500-50,000 followers (accessible, not celebrity)

**Low-value follows** (avoid):
- Inactive > 30 days
- Following/follower ratio > 2.0 (doesn't follow back)
- Egg/default avatars
- Extremely high follower count (won't notice you)

## Pitfalls

1. **Username, not URL** — `follow username` not `follow "https://x.com/username"`. No @ prefix.
2. **Rate limits are strict** — X will temporarily restrict your account if you follow too aggressively. Stay under 50/hour.
3. **follow-batch comma-separated** — `"user1,user2,user3"` with no spaces after commas.
4. **Unfollow timing** — wait at least 24-48 hours after following before unfollowing (otherwise X may flag as spam).
5. **Don't automate blindly** — always curate your follow lists. Mass following random accounts hurts more than helps.
6. **Chrome lifecycle** — see x-post § Chrome Lifecycle for browser troubleshooting.
