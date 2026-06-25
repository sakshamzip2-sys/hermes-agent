---
name: cross-platform-post
description: Orchestrate posting across X/Twitter, LinkedIn, and Instagram with platform-specific formatting, image generation, and content repurposing.
tags: [x, twitter, linkedin, instagram, cross-platform, post, content, automation, unipile, image]
version: 4.0.0
---

# Cross-Platform Post — X + LinkedIn + Instagram Orchestration

Publish content across X/Twitter, LinkedIn, and Instagram with platform-appropriate formatting, AI-generated images, and content repurposing strategies.

## When to Use This Skill

- Publishing the same idea across X, LinkedIn, and/or Instagram
- Repurposing long-form content for multiple platforms
- Coordinating simultaneous multi-platform posts
- Adapting tone, format, and media per platform
- Deciding which platforms suit which content
- Generating images to accompany posts

## Prerequisites

- OpenCLI authenticated for X/Twitter (see **x-post** for commands)
- OpenCLI authenticated for Instagram (see **ig-post** for commands)
- Unipile MCP connected for LinkedIn (see **li-post** for tools)
- Chrome lifecycle: see **x-post § Chrome Lifecycle**
- Image generation: `image_generate` tool enabled (OpenAI provider, model `gpt-image-2-low`)

## Image Generation

Generate images to accompany posts on any platform using the built-in `image_generate` tool.

### Tool: `image_generate`

```
Parameters:
  prompt: string (required) — Detailed description of the image to generate
  aspect_ratio: string (optional) — "square" (1:1), "landscape" (16:9), or "portrait" (9:16)
```

Returns: `{ success: true, image: "/root/.hermes/cache/images/xxx.png", ... }`

### Aspect Ratio by Platform

| Platform | Best Aspect Ratio | image_generate value |
|---|---|---|
| X/Twitter | 16:9 | `"landscape"` |
| LinkedIn | 1.91:1 (close to 16:9) | `"landscape"` |
| Instagram feed | 1:1 | `"square"` |
| Instagram story/reel | 9:16 | `"portrait"` |
| **Universal safe** | 1:1 | `"square"` |

### Image Generation Best Practices

- **Be specific in prompts:** Describe style, colors, composition, mood. More detail = better results.
- **No text in images:** AI-generated text in images is unreliable. Add text overlays separately if needed.
- **Review before posting:** Use `vision_analyze` to verify the image looks right before attaching to a post.
- **One image per generation:** Each `image_generate` call produces one image. For multi-image posts, call it multiple times.
- **Reuse across platforms:** Generate once, post to multiple platforms. The file path works for all tools.

### Image Prompt Template (for post illustrations)
```
[Style]: Professional digital illustration / minimalist flat design / photorealistic render
[Subject]: What the image shows, tied to the post topic
[Composition]: Close-up / wide shot / centered / split view
[Colors]: Specific palette that matches brand or mood
[Mood]: Modern, energetic, contemplative, bold
[Constraints]: No text, no watermarks, high quality
```

## Platform Formatting Rules

### X/Twitter
- **Max length:** 280 chars (25,000 with Premium)
- **Tone:** Concise, punchy, conversational
- **Hashtags:** 1-2 max, inline or at end
- **Line breaks:** Use for readability, each line a standalone thought
- **Hook:** First line must stop the scroll (question, bold claim, or number)
- **CTA:** End with engagement prompt (reply, retweet, bookmark)
- **Media:** Up to 4 images or 1 video per tweet. Best at 16:9.

### LinkedIn
- **Max length:** 3,000 chars
- **Tone:** Professional but human, storytelling works
- **Hashtags:** 3-5 at the bottom
- **Line breaks:** Short paragraphs (1-2 sentences), generous whitespace
- **Hook:** First 2 lines visible before "see more" (~210 chars) — must compel clicks
- **CTA:** End with a question to drive comments
- **Tool:** `mcp_unipile_unipile_create_linkedin_post` (see **li-post**)

### Instagram
- **Max caption length:** 2,200 chars
- **Tone:** Visual-first, casual, community-oriented
- **Hashtags:** 3-5, at end of caption
- **Hook:** First line visible under photo — must compel "more" tap
- **CTA:** "Save this", "Share with a friend", "Drop a comment"
- **Media is mandatory** — IG is visual. No text-only posts.

## Platform Selection Matrix

| Content Type | X | LinkedIn | Instagram |
|---|---|---|---|
| Quick thought / hot take | Best | OK | Skip (no text-only) |
| Announcement | Good | Best | Good (with graphic) |
| Tutorial / how-to | Thread | Good | Best (carousel) |
| Behind the scenes | OK | Skip | Best (story/reel) |
| Data / stats | Good | Best | Good (infographic) |
| Industry insight | Good | Best | OK |
| Personal story | Thread | Best | Good (carousel) |

## Content Repurposing Workflows

### Long-form to All Three Platforms

Given a blog post, article, or idea:

1. **Extract the core insight** — one sentence that captures the value
2. **X version:** Hook + insight + one supporting point + CTA (< 280 chars)
3. **LinkedIn version:** Hook + story/context + insight + 2-3 supporting points + CTA
4. **Instagram version:** Create a visual (infographic/carousel) + caption with hook + insight + hashtags

### X Thread to LinkedIn Post

1. Merge thread segments into flowing paragraphs
2. Add professional context and hashtags
3. Post on LinkedIn (see **li-post** for tool usage)

## Execution Patterns

### Three-Platform Post (text only)

```
# 1. Post to X (see x-post for full command reference)
opencli twitter post "Your X-formatted content here" -f json

# 2. Post to LinkedIn via Unipile MCP (see li-post)
mcp_unipile_unipile_create_linkedin_post(account_id="RGAN3OJoQ5q4J9mXSxppbA", text="Your LinkedIn-formatted content here")

# 3. Post to Instagram (see ig-post — requires media)
opencli instagram post "Your IG caption with hashtags" --media "/tmp/visual.jpg" -f json
```

### Three-Platform Post with Generated Image (recommended)

```
# 1. Generate an image that works across platforms
image_generate(prompt="Professional illustration of [topic]. Modern, clean, bold colors, no text.", aspect_ratio="square")
→ returns image path e.g. /root/.hermes/cache/images/xxx.png

# 2. Verify image quality
vision_analyze(image_url="/root/.hermes/cache/images/xxx.png")

# 3. Post to X with image
opencli twitter post "X caption — short and punchy" --images "/root/.hermes/cache/images/xxx.png" -f json

# 4. Post to LinkedIn with image
mcp_unipile_unipile_create_linkedin_post(
  account_id="RGAN3OJoQ5q4J9mXSxppbA",
  text="LinkedIn caption — professional with context and story\n\n#hashtag1 #hashtag2",
  image_path="/root/.hermes/cache/images/xxx.png"
)

# 5. Post to Instagram with image
opencli instagram post "IG caption — casual, visual-first\n\n#hashtag1 #hashtag2 #hashtag3" --media "/root/.hermes/cache/images/xxx.png" -f json
```

### LinkedIn-Only Post with Custom Image

```
# 1. Generate landscape image for LinkedIn
image_generate(prompt="...", aspect_ratio="landscape")
→ returns /root/.hermes/cache/images/xxx.png

# 2. Post to LinkedIn
mcp_unipile_unipile_create_linkedin_post(
  account_id="RGAN3OJoQ5q4J9mXSxppbA",
  text="Post content...",
  image_path="/root/.hermes/cache/images/xxx.png"
)
```

### Research-Driven Post (Archit's preferred flow)

```
# 1. Research current signal from Twitter
opencli twitter search "topic" --product live --exclude retweets --limit 15 -f json
→ extract data points, hot takes, trends

# 2. Generate a compelling image
image_generate(prompt="[topic-specific illustration]", aspect_ratio="landscape")

# 3. Verify image
vision_analyze(image_url=<path>)

# 4. Post to X (punchy, data-driven)
opencli twitter post "[hook]\n\n[data point from research]\n\n[insight]\n\n[CTA]" --images <path> -f json

# 5. Post to LinkedIn (expanded, professional)
mcp_unipile_unipile_create_linkedin_post(
  account_id="RGAN3OJoQ5q4J9mXSxppbA",
  text="[hook — bold claim]\n\n[story/context]\n\n[data from research]\n\n[what's changing]\n\n[implication for reader]\n\n[CTA question]\n\n#hashtag1 #hashtag2 #hashtag3",
  image_path=<path>
)
```

## Content Templates

### Announcement
- **X:** `[one-liner]. [Brief detail]. [CTA]`
- **LinkedIn:** `[Hook]\n\n[Story behind it]\n\n[What it means]\n\n[CTA question]\n\n#hashtags`
- **Instagram:** Visual announcement graphic + `[Hook]\n\n[Context]\n\n[CTA: save/share]\n\n#hashtags`

### Insight/Lesson
- **X:** `[Contrarian statement].\n\n[Brief explanation].\n\n[Takeaway].`
- **LinkedIn:** `[Hook]\n\nHere's what I learned:\n\n[Point 1]\n\n[Point 2]\n\n[Point 3]\n\n[CTA]\n\n#hashtags`
- **Instagram:** Carousel with one point per slide + `[Hook caption]\n\nSave this for later.\n\n#hashtags`

## Timing Strategy

- **X:** Post anytime audience is active. Tweets have short half-life (~18 min).
- **LinkedIn:** Tuesday-Thursday, 8-10am audience timezone. Posts have 24-48hr lifecycle.
- **Instagram:** Weekdays 8-10am or 7-9pm. Reels can peak over 48-72 hours.
- **Stagger:** Post X first (immediate), LinkedIn 1-2 hours later, Instagram 2-4 hours later.

## Important: Platform Tool Mapping

| Platform | Tool/CLI | Skill Reference |
|---|---|---|
| X/Twitter | `opencli twitter` | **x-post**, **x-read**, **x-engage** |
| LinkedIn | `mcp_unipile_unipile_*` (MCP) | **li-post**, **li-read**, **li-engage** |
| Instagram | `opencli instagram` | **ig-post**, **ig-read**, **ig-engage** |
| Image Gen | `image_generate` (built-in) | this skill |
| Image Review | `vision_analyze` (built-in) | this skill |

**LinkedIn uses Unipile MCP, NOT OpenCLI.** Never use `opencli linkedin` — always use `mcp_unipile_unipile_create_linkedin_post` and related Unipile tools.

## Pitfalls

1. **Don't copy-paste verbatim** — each platform has different expectations. Same content, different format.
2. **Instagram requires media** — you cannot make a text-only IG post. Always prepare a visual.
3. **LinkedIn "see more" fold** — first ~210 characters visible. Front-load the hook.
4. **LinkedIn tool prefix** — use `mcp_unipile_unipile_*` (full prefix). Short form `unipile_*` will NOT work.
5. **Archit's LinkedIn account_id** — `RGAN3OJoQ5q4J9mXSxppbA`. No need to call `mcp_unipile_unipile_get_accounts` when posting for Archit.
6. **Hashtag counts differ** — X: 1-2. LinkedIn: 3-5. Instagram: 3-5.
7. **Image dimensions differ** — use `"square"` aspect ratio for universal compatibility, `"landscape"` for X/LinkedIn optimal.
8. **Stagger posts** — don't post all three simultaneously. Space them 1-2 hours apart.
9. **Review generated images** — always `vision_analyze` before posting. AI images can have artifacts.
10. **No text in AI images** — AI-generated text in images is unreliable. If you need text overlays, note this limitation.
11. **Command reference** — for actual posting commands, see **x-post** (X), **ig-post** (Instagram), and **li-post** (LinkedIn). This skill is orchestration.
