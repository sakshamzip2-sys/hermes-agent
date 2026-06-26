---
name: ig-read
description: Read Instagram data via OpenCLI — profiles, user posts, explore, search, followers, following, saved posts, media download.
tags: [instagram, read, profile, explore, search, followers, saved, download, opencli]
version: 1.0.0
---

# Instagram — Read & Search

Fetch profiles, posts, explore feed, followers, saved posts, and media from Instagram using OpenCLI.

## When to Use This Skill

- Looking up a user's profile info
- Fetching a user's recent posts
- Browsing the explore/discover feed
- Searching for users
- Getting follower/following lists
- Viewing saved posts and collections
- Downloading media from posts/reels
- Checking current auth status

## Prerequisites

- OpenCLI installed and authenticated
- Chrome lifecycle: see **x-post § Chrome Lifecycle**

## Commands

### Profile

```bash
opencli instagram profile username -f json
```

Returns: name, bio, followers count, following count, post count, verified status, profile URL.

### User Posts

```bash
# Recent posts (default 12)
opencli instagram user username -f json

# With limit
opencli instagram user username --limit 30 -f json
```

Returns per post: index, caption, likes, comments, type (image/video/carousel), date.

### Explore (Trending/Discover)

```bash
# Default 20 posts
opencli instagram explore -f json

# With limit
opencli instagram explore --limit 50 -f json
```

Returns: rank, user, caption, likes, comments, type.

### Search Users

```bash
opencli instagram search "query" -f json
```

Returns: name, username, url, private status, verified status, rank (relevance — mutuals/close connections rank higher).

### Followers

```bash
opencli instagram followers username -f json

# With limit
opencli instagram followers username --limit 100 -f json
```

### Following

```bash
opencli instagram following username -f json

# With limit
opencli instagram following username --limit 100 -f json
```

### Saved Posts

```bash
# All saved posts (default 20)
opencli instagram saved -f json

# With higher limit
opencli instagram saved --limit 100 -f json

# From a specific collection
opencli instagram saved --collection "Collection Name" -f json
```

Returns: index, user, caption, likes, comments, type.

### Download Media

```bash
# Download from a post/reel URL
opencli instagram download "https://www.instagram.com/p/ABC123/" -f json

# Custom download directory
opencli instagram download "https://www.instagram.com/p/ABC123/" --path /tmp/ig-media -f json
```

Default download path: `~/Downloads/Instagram`

### Who Am I

```bash
opencli instagram whoami -f json
```

Returns: logged_in, site, user_id, username, full_name.

## Output Format

Always use `-f json`. Profile example:
```json
[
  {
    "bio": "Building things",
    "followers": 1234,
    "following": 567,
    "name": "Laser Magic India",
    "posts": 42,
    "url": "https://www.instagram.com/lasermagicindia",
    "username": "lasermagicindia",
    "verified": "No"
  }
]
```

User posts example:
```json
[
  {
    "index": 1,
    "caption": "Post caption...",
    "likes": 89,
    "comments": 12,
    "type": "image",
    "date": "2026-06-15"
  }
]
```

## Common Patterns

### Get engagement stats for a user
```bash
opencli instagram profile username -f json | python3 -c "
import sys, json
d = json.load(sys.stdin)[0]
print(f'Followers: {d[\"followers\"]}, Following: {d[\"following\"]}, Posts: {d[\"posts\"]}')
ratio = d['following'] / d['followers'] if d['followers'] > 0 else 0
print(f'Follow ratio: {ratio:.2f}')
"
```

### Find top posts from a user by likes
```bash
opencli instagram user username --limit 30 -f json | python3 -c "
import sys, json
posts = sorted(json.load(sys.stdin), key=lambda p: p.get('likes', 0), reverse=True)
for p in posts[:5]:
    print(f'{p[\"likes\"]} likes | {p.get(\"caption\", \"\")[:60]}')
"
```

### Search and get profile in one flow
```bash
# Find user
opencli instagram search "John Doe" -f json
# Then get their profile
opencli instagram profile johndoe -f json
```

## Pitfalls

1. **Username is positional, no @** — `profile username` not `profile @username` or `profile "url"`.
2. **Private accounts** — `user`, `followers`, `following` may return empty or limited data for private accounts you don't follow.
3. **Search returns users only** — no hashtag search or post search. Only user search.
4. **Saved posts default to 20** — use `--limit` to get more.
5. **Download takes a URL, not username** — `download "https://..."` not `download username`.
6. **Default download path** — `~/Downloads/Instagram`. Use `--path` to override.
7. **Followers/following can be slow** — large accounts take time to paginate. Use `--limit` to cap.
8. **Chrome lifecycle** — see x-post § Chrome Lifecycle for browser troubleshooting.
