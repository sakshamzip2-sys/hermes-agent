---
name: x-post
description: Post, reply, quote-tweet, and delete on X/Twitter via OpenCLI. Owns Chrome lifecycle management.
tags: [x, twitter, post, reply, quote, delete, opencli, chrome]
version: 1.0.0
---

# X/Twitter — Post, Reply, Quote, Delete

Create and delete content on X/Twitter using OpenCLI browser automation.

## When to Use This Skill

- Posting a new tweet or thread
- Replying to a tweet
- Quote-tweeting
- Deleting a tweet
- Any operation that needs Chrome lifecycle management

## Prerequisites

- OpenCLI installed and authenticated (`opencli twitter whoami` returns `@thearchitsakri`)
- Chrome available on the VM (launched on-demand by OpenCLI)
- `xdotool` installed (`apt-get install -y xdotool`)

## Chrome Lifecycle

OpenCLI launches a headed Chrome instance for each command. On this VM:

```bash
# Chrome is at /root/.agent-browser/browsers/chrome-150.0.7871.24/chrome
# OpenCLI manages launch/teardown automatically per command
# No manual chrome start/stop needed
```

### Stale Window Cleanup (Graceful)

OpenCLI can leave stale `about:blank` windows after commands finish. These waste RAM (~200-400MB each). **Never use `pkill -f chrome`** — it force-kills Chrome and causes crash recovery (`about:blank` restore prompt) on next launch.

Instead, use `xdotool` to send `Alt+F4` which Chrome treats as a normal user close:

```bash
# Close all stale about:blank windows (keeps other Chrome windows alive)
DISPLAY=:1 xdotool search --name "about:blank" | while read wid; do
  DISPLAY=:1 xdotool windowactivate "$wid" && sleep 0.3 && DISPLAY=:1 xdotool key alt+F4
done
```

To close a specific window by title pattern:
```bash
DISPLAY=:1 xdotool search --name "about:blank" | head -1 | while read wid; do
  DISPLAY=:1 xdotool windowactivate "$wid" && sleep 0.3 && DISPLAY=:1 xdotool key alt+F4
done
```

To see what Chrome windows are currently open:
```bash
DISPLAY=:1 xdotool search --class "Chromium-browser" | while read wid; do
  echo -n "$wid: "; DISPLAY=:1 xprop -id "$wid" WM_NAME 2>&1 | cut -d= -f2
done
```

### What the Chrome Windows Are

OpenCLI creates multiple windows — here's what each is:

| Window | Purpose | Can close? |
|---|---|---|
| **OpenCLI Adapter** | Extension bridge tab — receives CLI commands. **Must stay open.** | NO |
| **OpenCLI Browser** | Session window for `opencli browser <session>` commands. Stale after use. | YES |
| **about:blank** | Empty windows left over from completed commands. | YES |
| **Home / X** (or site tab) | Active site session with auth cookies. | Only if done with that site |

**Rule:** Keep the window containing the "OpenCLI Adapter" tab. Close `about:blank` and stale session windows freely.

### Nuclear Option (Last Resort Only)

If Chrome is completely stuck (frozen, unresponsive to xdotool):
```bash
pkill -f chrome
# WARNING: Next launch will show crash recovery. To prevent restore prompt,
# clear the session state before restarting:
rm -f /root/.hermes/opencli-chrome-profile/Default/Preferences
# OpenCLI will recreate it on next command
```

### Stale Lock Files

If OpenCLI errors with "profile in use", clear the lock:
```bash
rm -f /tmp/.org.chromium.Chromium.* /root/.hermes/opencli-chrome-profile/SingletonLock 2>/dev/null
```

### Display

The VM runs with a virtual display (Xtigervnc on :1). If commands fail with display errors:
```bash
export DISPLAY=:1
```

## Commands

### Post a Tweet

```bash
opencli twitter post "Your tweet text here" -f json
```

**With images** (up to 4, comma-separated paths or URLs):
```bash
opencli twitter post "Check this out" --images "/tmp/img1.png,/tmp/img2.jpg" -f json
```

**Thread** (use `\n\n---\n\n` as delimiter between tweets):
```bash
opencli twitter post "First tweet\n\n---\n\nSecond tweet\n\n---\n\nThird tweet" -f json
```

### Reply to a Tweet

```bash
opencli twitter reply "https://x.com/user/status/123456" "Your reply text" -f json
```

**With image** (single image, `--image` singular):
```bash
opencli twitter reply "https://x.com/user/status/123456" "Nice post!" --image "/tmp/reply.png" -f json
```

### Quote-Tweet

```bash
opencli twitter quote "https://x.com/user/status/123456" "My commentary on this" -f json
```

**With image:**
```bash
opencli twitter quote "https://x.com/user/status/123456" "With visual context" --image "/tmp/quote.png" -f json
```

### Delete a Tweet

```bash
opencli twitter delete "https://x.com/thearchitsakri/status/123456" -f json
```

## Output Format

Always use `-f json` for machine-readable output. Typical post response:
```json
{
  "status": "success",
  "url": "https://x.com/thearchitsakri/status/1234567890"
}
```

## Character Limits

- Single tweet: 280 characters (X Premium: 25,000)
- Thread: each segment within the limit
- Images: max 4 per tweet (post), 1 per reply/quote

## Image Generation for Posts

Generate images to attach to tweets using the built-in `image_generate` tool before posting.

```
# 1. Generate an image
image_generate(prompt="Detailed description of desired image", aspect_ratio="landscape")
→ returns { image: "/root/.hermes/cache/images/xxx.png" }

# 2. Verify it looks good
vision_analyze(image_url="/root/.hermes/cache/images/xxx.png")

# 3. Post with the generated image
opencli twitter post "Your tweet" --images "/root/.hermes/cache/images/xxx.png" -f json
```

**Aspect ratios:** `"landscape"` (16:9, optimal for X timeline), `"square"` (1:1), `"portrait"` (9:16).

**Tips:**
- Be specific in prompts: describe style, colors, composition, mood
- Avoid requesting text in images — AI-generated text is unreliable
- Always `vision_analyze` before posting to catch artifacts
- For threads, generate one image for the first tweet (most visible)

## Common Patterns

### Post with error handling
```bash
result=$(opencli twitter post "Hello world" -f json 2>&1)
if echo "$result" | jq -e '.status == "success"' > /dev/null 2>&1; then
  echo "Posted: $(echo "$result" | jq -r '.url')"
else
  echo "Failed: $result"
fi
```

### Reply to the latest mention
```bash
# Get latest notification (see x-read skill)
tweet_url=$(opencli twitter notifications --limit 1 -f json | jq -r '.[0].url')
opencli twitter reply "$tweet_url" "Thanks for the mention!" -f json
```

## Pitfalls

1. **Positional args, not flags** — `post "text"` not `post --text "text"`. Same for reply and quote.
2. **`--images` (plural) for post, `--image` (singular) for reply/quote** — mixing them up causes silent failures.
3. **Shell quoting** — Always double-quote tweet text. Escape internal quotes: `"He said \"hello\""`.
4. **Rate limits** — X rate-limits posting. Space posts at least 30 seconds apart for safety.
5. **Thread delimiter** — Must be exactly `\n\n---\n\n` (newline-dash-newline), not just `---`.
6. **Never `pkill -f chrome`** — use `xdotool` graceful close instead (see Chrome Lifecycle above). Force-kill causes crash recovery on next launch.
7. **Image paths** — Must be absolute paths or URLs. Relative paths may fail silently.
8. **Stale windows eat RAM** — after bulk operations, run the xdotool cleanup to close leftover `about:blank` windows.
