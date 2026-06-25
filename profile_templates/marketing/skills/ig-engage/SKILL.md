---
name: ig-engage
description: Engage with Instagram content via OpenCLI — like, unlike, save, unsave, manage collections.
tags: [instagram, engage, like, save, collection, opencli]
version: 1.0.0
---

# Instagram — Engagement Actions

Perform engagement actions on Instagram content using OpenCLI.

## When to Use This Skill

- Liking or unliking posts
- Saving or unsaving (bookmarking) posts
- Creating or deleting saved-post collections

## Prerequisites

- OpenCLI installed and authenticated
- Chrome lifecycle: see **x-post § Chrome Lifecycle**

## Commands

### Like / Unlike

```bash
# Like a user's most recent post
opencli instagram like username -f json

# Like their 3rd most recent post
opencli instagram like username --index 3 -f json

# Unlike
opencli instagram unlike username -f json
opencli instagram unlike username --index 3 -f json
```

### Save / Unsave (Bookmark)

```bash
# Save a user's most recent post
opencli instagram save username -f json

# Save their 2nd most recent post
opencli instagram save username --index 2 -f json

# Unsave
opencli instagram unsave username -f json
opencli instagram unsave username --index 2 -f json
```

### Collection Management

```bash
# Create a new saved-posts collection
opencli instagram collection-create "Inspiration" -f json

# Delete a collection by name (case-insensitive)
opencli instagram collection-delete "Inspiration" -f json

# Delete by collection ID
opencli instagram collection-delete "12345678" -f json
```

## Output Format

Always use `-f json`. Typical response:
```json
{
  "status": "success",
  "user": "username",
  "post": "https://www.instagram.com/p/ABC123/"
}
```

Collection create response:
```json
{
  "status": "success",
  "collectionId": "12345678",
  "collectionName": "Inspiration",
  "mediaCount": 0
}
```

## Key Difference from X/Twitter

Instagram engagement commands use **username + index**, not URLs:
- X: `opencli twitter like "https://x.com/user/status/123"` (URL)
- IG: `opencli instagram like username --index 1` (username + post index)

The `--index` defaults to 1 (most recent post). Index 2 = second most recent, etc.

## Common Patterns

### Like and save in sequence
```bash
opencli instagram like username -f json
opencli instagram save username -f json
```

### Curate a collection
```bash
# Create collection
opencli instagram collection-create "AI Art" -f json

# Save posts to it (note: save command saves to default "All Posts" —
# saving to a specific collection requires the IG app/UI)
opencli instagram save ai_artist --index 1 -f json
opencli instagram save ai_artist --index 2 -f json
```

### Like multiple recent posts from a user
```bash
for i in 1 2 3; do
  opencli instagram like username --index $i -f json
  sleep 5  # Rate limit spacing
done
```

## Pitfalls

1. **Username, not URL** — `like username` not `like "https://..."`. No @ prefix.
2. **`--index` is 1-based** — 1 = most recent, 2 = second most recent. Default is 1.
3. **Private accounts** — can only like/save posts of accounts you follow.
4. **Rate limits** — Instagram is strict. Space engagement actions at least 5 seconds apart. More than ~60 likes/hour risks temporary blocks.
5. **Collection save limitation** — the `save` command saves to "All Posts". Saving directly into a specific collection is not supported via CLI.
6. **collection-delete is permanent** — no undo. Posts that were in the collection stay saved in "All Posts".
7. **Chrome lifecycle** — see x-post § Chrome Lifecycle for browser troubleshooting.
