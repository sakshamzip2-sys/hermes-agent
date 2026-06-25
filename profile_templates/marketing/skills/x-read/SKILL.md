---
name: x-read
description: Read and search X/Twitter data via OpenCLI — search, trending, profiles, timelines, threads, notifications, followers, lists, bookmarks, media download.
tags: [x, twitter, read, search, profile, timeline, notifications, lists, bookmarks, opencli]
version: 1.0.0
---

# X/Twitter — Read & Search

Fetch tweets, profiles, timelines, notifications, lists, bookmarks, and media from X/Twitter using OpenCLI.

## When to Use This Skill

- Searching tweets by keyword, user, or filter
- Reading trending topics
- Fetching user profiles or tweet history
- Reading timelines (home or user)
- Fetching threads
- Checking notifications
- Getting follower/following lists
- Managing and reading bookmarks and bookmark folders
- Working with X lists (read, create, manage)
- Downloading media
- Fetching articles (long-form X content)
- Checking current auth status

## Prerequisites

- OpenCLI installed and authenticated
- Chrome lifecycle: see **x-post § Chrome Lifecycle**

## Commands

### Search

```bash
opencli twitter search "your query" -f json
```

**Filtered search:**
```bash
# Latest/live results (chronological)
opencli twitter search "AI agents" --product live -f json

# From specific user
opencli twitter search "announcement" --from elonmusk -f json

# With media
opencli twitter search "landscape photography" --has images -f json

# Exclude retweets
opencli twitter search "OpenAI" --exclude retweets -f json

# Combined filters
opencli twitter search "machine learning" --from user --has images --exclude retweets --product live -f json
```

**Search options:**
- `--product`: `top` (default), `live` (latest/chronological)
- `--from`: filter by author username (no @)
- `--has`: `images`, `videos`, `links`
- `--exclude`: `retweets`, `replies`
- `--limit`: max results (default varies)

### Trending Topics

```bash
opencli twitter trending -f json
```

### Profile

```bash
# Specific user
opencli twitter profile elonmusk -f json

# Logged-in user (no arg)
opencli twitter profile -f json
```

Returns: bio, follower/following counts, tweet count, join date, verification status.

### Timeline

```bash
# Home timeline (algorithmic "For You")
opencli twitter timeline -f json

# Chronological "Following" feed
opencli twitter timeline --type following -f json

# With limit
opencli twitter timeline --limit 20 -f json
```

### User Tweets

```bash
# Specific user's recent tweets
opencli twitter tweets elonmusk -f json

# Logged-in user's tweets
opencli twitter tweets -f json

# With limit
opencli twitter tweets username --limit 50 -f json
```

### Thread

```bash
# By tweet ID or full URL
opencli twitter thread "1234567890" -f json
opencli twitter thread "https://x.com/user/status/1234567890" -f json
```

### Notifications

```bash
opencli twitter notifications -f json

# With limit
opencli twitter notifications --limit 20 -f json
```

Returns: likes, replies, follows, mentions — newest first.

### Followers & Following

```bash
# Your followers
opencli twitter followers -f json

# Specific user's followers
opencli twitter followers username -f json

# With limit
opencli twitter followers username --limit 100 -f json

# Accounts you follow
opencli twitter following -f json

# Accounts a user follows
opencli twitter following username -f json
```

### Likes

```bash
# Your liked tweets
opencli twitter likes -f json

# Specific user's likes
opencli twitter likes username -f json

# With limit
opencli twitter likes --limit 50 -f json
```

### Bookmarks

```bash
# All bookmarks (newest first)
opencli twitter bookmarks -f json

# With limit
opencli twitter bookmarks --limit 20 -f json
```

### Bookmark Folders

```bash
# List all bookmark folders
opencli twitter bookmark-folders -f json

# Read tweets in a specific folder
opencli twitter bookmark-folder "folder-id" -f json
```

### Lists

```bash
# Your lists (owned + subscribed)
opencli twitter lists -f json

# Tweets from a list
opencli twitter list-tweets "list-id" -f json
opencli twitter list-tweets "list-id" --limit 30 -f json
```

### List Management (CRUD)

```bash
# Create a list
opencli twitter list-create "AI Researchers" -f json
opencli twitter list-create "Tech News" --description "Top tech news sources" -f json

# Add user to list
opencli twitter list-add "list-id" username -f json

# Add multiple users
opencli twitter list-add-batch "list-id" "user1,user2,user3" -f json

# Remove user from list
opencli twitter list-remove "list-id" username -f json

# Remove multiple users
opencli twitter list-remove-batch "list-id" "user1,user2,user3" -f json

# Delete a list
opencli twitter list-delete "list-id" -f json
```

### Article (Long-form Content)

```bash
opencli twitter article "tweet-id" -f json
```

Returns article content as Markdown.

### Download Media

```bash
# All media from a user's profile
opencli twitter download username --limit 10 --output /tmp/media -f json

# Single tweet's media
opencli twitter download --tweet-url "https://x.com/user/status/123456" --output /tmp/media -f json
```

### Who Am I

```bash
opencli twitter whoami -f json
```

Returns the currently authenticated account.

## Output Format

Always use `-f json` for structured data. Common response shape:
```json
[
  {
    "id": "1234567890",
    "text": "Tweet content...",
    "author": "username",
    "url": "https://x.com/username/status/1234567890",
    "created_at": "2026-06-19T12:00:00Z",
    "likes": 42,
    "retweets": 7,
    "replies": 3
  }
]
```

## Common Patterns

### Search and summarize recent discussion
```bash
# Step 1: save to file (never pipe directly to python3 — triggers security block)
opencli twitter search "topic" --product live --limit 20 -f json > /tmp/tweets.json

# Step 2: filter and display with jq
jq '.[] | select(.text | length > 80) | select(.text | startswith("http") | not) | "@\(.author) (\(.likes) likes): \(.text[:300])"' /tmp/tweets.json
```

### Get engagement stats for a user
```bash
opencli twitter profile username -f json | jq '{followers: .followers_count, following: .following_count, tweets: .tweet_count}'
```

### Export a thread to markdown
```bash
opencli twitter thread "tweet-id" -f json | jq -r '.[] | "---\n\(.text)\n"'
```

## Pitfalls

1. **Generic search terms return noise** — searching "AI" returns unrelated posts in multiple languages. Use specific multi-word queries like "artificial intelligence agents LLM" or "Claude GPT model release" to get signal. Combine with `--exclude retweets` to filter further.
2. **Link-only tweets pollute results** — many accounts tweet bare URLs with no body text. After fetching, filter for substantive posts: `len(text) > 80 and not text.startswith('http')`. Without this filter, a search returning 15 results may yield zero readable tweets.
3. **Never pipe opencli output to python3 -c** — Hermes blocks `opencli ... | python3 -c` as a pipe-to-interpreter security pattern and stalls execution waiting for approval. Always redirect to a temp file first (`opencli twitter search ... -f json > /tmp/out.json`), then parse with read_file or jq in a separate step.
4. **Positional args** — `search "query"` not `search --query "query"`. Same for `profile username`, `thread tweet-id`.
5. **`--product live`** not `--type latest` — for chronological search results.
6. **`--from` without @** — `--from elonmusk` not `--from @elonmusk`.
7. **Followers/following default to logged-in user** — omitting username returns your own data.
8. **List IDs are numeric strings** — get them from `opencli twitter lists -f json` first.
9. **Download requires `--output` dir** — defaults to current directory if omitted.
10. **Rate limits** — read operations are less restricted than writes but still rate-limited. Space bulk reads.
11. **Chrome lifecycle** — see x-post § Chrome Lifecycle for troubleshooting browser issues.
