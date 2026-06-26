---
name: ig-post
description: Post feed images, carousels, reels, stories, notes, and comments on Instagram via OpenCLI.
tags: [instagram, post, reel, story, note, comment, opencli]
version: 1.0.0
---

# Instagram — Post, Reel, Story, Note, Comment

Create content on Instagram using OpenCLI browser automation.

## When to Use This Skill

- Posting a feed image or carousel
- Posting a reel (video)
- Posting a story (image or video)
- Publishing a note (text bubble on profile pic in DMs)
- Commenting on someone's post

## Prerequisites

- OpenCLI installed and authenticated (`opencli instagram whoami` returns `@thearchitsakri`)
- Chrome lifecycle: see **x-post § Chrome Lifecycle**

## Commands

### Post (Feed Image / Carousel)

```bash
# Single image with caption
opencli instagram post "Your caption here" --media "/tmp/photo.jpg" -f json

# Carousel (up to 10 images/videos, comma-separated)
opencli instagram post "Swipe through these" --media "/tmp/img1.jpg,/tmp/img2.jpg,/tmp/video.mp4" -f json

# Caption only (no media) — not supported, media is required
```

**Options:**
- `--media` (required): comma-separated paths to images/videos, max 10
- `--timeout`: max seconds, default 300

### Reel (Video)

```bash
opencli instagram reel "Reel caption here" --video "/tmp/reel.mp4" -f json
```

**Options:**
- `--video` (required): path to a single `.mp4` video file
- `--timeout`: max seconds, default 600 (reels take longer to process)

### Story (Image or Video)

```bash
# Image story
opencli instagram story --media "/tmp/story.jpg" -f json

# Video story
opencli instagram story --media "/tmp/story.mp4" -f json
```

**Note:** Stories have NO caption positional — only `--media` is accepted.

**Options:**
- `--media` (required): path to a single image or video file
- `--timeout`: max seconds, default 300

### Note (Text Bubble)

```bash
opencli instagram note "What's on your mind" -f json
```

**Max 60 characters.** Notes appear as a bubble on your profile picture in the DMs/inbox area.

**Options:**
- `--timeout`: max seconds, default 120

### Comment

```bash
# Comment on a user's most recent post
opencli instagram comment username "Great post!" -f json

# Comment on their 3rd most recent post
opencli instagram comment username "Love this one" --index 3 -f json
```

**Positional args:** `<username> <text>`
**Options:**
- `--index`: post index, 1 = most recent (default 1)

## Output Format

Always use `-f json`. Typical response:
```json
{
  "status": "success",
  "detail": "Posted",
  "url": "https://www.instagram.com/p/ABC123/"
}
```

## Content Limits

| Type | Limit |
|---|---|
| Feed caption | 2,200 characters |
| Carousel media | Up to 10 images/videos |
| Reel video | Single .mp4 file |
| Story media | Single image or video |
| Note text | 60 characters max |
| Comment text | 2,200 characters |
| Hashtags per post | 30 max (IG limit), 3-5 recommended |

## Common Patterns

### Post with error handling
```bash
result=$(opencli instagram post "Caption" --media "/tmp/photo.jpg" -f json 2>&1)
if echo "$result" | python3 -c "import sys,json; d=json.load(sys.stdin); exit(0 if d.get('status')=='success' else 1)" 2>/dev/null; then
  echo "Posted successfully"
else
  echo "Failed: $result"
fi
```

### Post carousel from a directory
```bash
# Collect all images in a dir, comma-separate them
media=$(ls /tmp/carousel/*.jpg | tr '\n' ',' | sed 's/,$//')
opencli instagram post "Check out this series" --media "$media" -f json
```

## UI-Driven Commands

`post`, `reel`, and `story` are marked as `[ui]` commands — they drive the actual Instagram web UI rather than a backend API. This means:
- They're **slower** than cookie/API commands (expect 15-60 seconds)
- They may fail if Instagram changes their UI layout
- The `--timeout` option matters — increase it for large media uploads
- Chrome must have the Instagram tab visible and loaded

## Pitfalls

1. **`--media` for post/story, `--video` for reel** — don't mix them up. Post and story use `--media`, reel uses `--video`.
2. **Story has no caption** — `opencli instagram story "text" --media ...` will error. Only `--media` is accepted.
3. **Username for comment, not URL** — `comment username "text"` not `comment "https://..."`. Use `--index` to target specific posts.
4. **Note is 60 chars max** — longer text silently truncates or errors.
5. **Carousel order** — media items appear in the order listed in the comma-separated `--media` value.
6. **UI commands are slow** — post/reel/story drive the browser UI. Allow 15-60 seconds. Set `--timeout` higher for large files.
7. **Absolute paths** — always use absolute paths for media files. Relative paths may fail.
8. **Chrome lifecycle** — see x-post § Chrome Lifecycle for browser troubleshooting.
