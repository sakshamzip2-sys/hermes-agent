---
name: ig-content-strategy
description: Instagram content strategy — reels, stories, carousels, posting cadence, and hashtag playbooks. References ig-post for commands.
tags: [instagram, content, strategy, reels, stories, carousel, hashtags]
version: 1.0.0
---

# Instagram — Content Strategy

Strategy and planning for Instagram content types. For actual posting commands, see **ig-post**.

## When to Use This Skill

- Planning what type of content to post (reel vs story vs feed)
- Structuring carousel posts
- Reel content strategy
- Story sequence planning
- Hashtag strategy
- Posting cadence and timing

## Content Type Decision Tree

```
What are you sharing?
│
├── Video (15s-90s) ──────────► REEL
│   Best for: reach, discovery, going viral
│
├── Video/Image (temporary) ──► STORY
│   Best for: daily engagement, behind-the-scenes, polls
│
├── Multiple images/videos ───► CAROUSEL (feed post)
│   Best for: educational content, step-by-step, before/after
│
├── Single image ─────────────► FEED POST
│   Best for: portfolio, announcements, quotes
│
├── Quick thought (60 chars) ─► NOTE
│   Best for: status updates, conversation starters
│
└── Engage with someone ──────► COMMENT
    Best for: building relationships, visibility
```

## Reel Strategy

### What Works
- **Hook in first 1-2 seconds** — text overlay or surprising visual
- **15-30 seconds optimal** — shorter = higher completion rate = more reach
- **Trending audio** — check explore tab for what's popular
- **Text overlays** — most people watch on mute
- **Call to action** — "Follow for more", "Save this", "Share with someone"

### Reel Structure Template
```
0-2s:   Hook (text + visual that stops scroll)
2-5s:   Context (what this is about)
5-25s:  Value delivery (the actual content)
25-30s: CTA (follow, save, share)
```

### Posting (see ig-post):
```bash
opencli instagram reel "Caption with hashtags" --video "/tmp/reel.mp4" -f json
```

## Carousel Strategy

### What Works
- **Cover slide = hook** — must compel swipe
- **One idea per slide** — don't cram
- **5-7 slides optimal** — enough depth without losing attention
- **Last slide = CTA** — "Save this", "Follow @thearchitsakri"
- **Consistent design** — same font, colors, layout across slides

### Carousel Templates

**Educational (7 slides):**
1. Hook title: "5 things I wish I knew about [topic]"
2. Point 1 with visual
3. Point 2 with visual
4. Point 3 with visual
5. Point 4 with visual
6. Point 5 with visual
7. CTA: "Save for later. Follow for more."

**Before/After (4 slides):**
1. "Before" state
2. What changed / the process
3. "After" state
4. Key takeaway + CTA

**Story/Journey (6 slides):**
1. Hook: surprising outcome
2. Starting point
3. Challenge faced
4. Turning point
5. Result with proof
6. Lesson + CTA

### Posting (see ig-post):
```bash
opencli instagram post "Caption here" --media "/tmp/slide1.jpg,/tmp/slide2.jpg,/tmp/slide3.jpg" -f json
```

## Story Strategy

### Daily Story Framework
- **Morning:** Quick thought, question, or behind-the-scenes
- **Midday:** Value content, tip, or insight
- **Evening:** Casual/personal, poll, or engagement prompt

### Story Types
- **Behind the scenes** — humanizes your brand
- **Quick tips** — 1 actionable insight per story
- **Polls/questions** — drives engagement metrics
- **Reposts** — share when someone mentions you
- **Countdowns** — build anticipation for launches

### Posting (see ig-post):
```bash
opencli instagram story --media "/tmp/story.jpg" -f json
```

## Hashtag Strategy

### Structure (per post)
- **3-5 hashtags total** (Instagram's own recommendation as of 2025+)
- Mix of:
  - 1 broad (> 1M posts): `#technology`
  - 2 medium (100K-1M posts): `#aistartup`, `#techfounder`
  - 1-2 niche (< 100K posts): `#aiagents`, `#buildingpublicly`

### Placement
- **In caption** (not first comment) — Instagram now recommends this
- **After the main caption text**, separated by line breaks:

```
Your main caption text here.

More detail or story.

#hashtag1 #hashtag2 #hashtag3
```

### Hashtags to Avoid
- Banned/flagged hashtags (IG shadowbans posts using them)
- Irrelevant high-volume hashtags (#love #instagood on tech content)
- More than 10 hashtags (looks spammy, reduces reach)

## Posting Cadence

### Recommended Schedule
| Content Type | Frequency | Best Time |
|---|---|---|
| Feed post / Carousel | 3-4x per week | 8-10am or 7-9pm |
| Reel | 3-5x per week | 9am, 12pm, or 7pm |
| Story | Daily (1-5 per day) | Spread throughout day |
| Note | 1-2x per week | Morning |

### Consistency > Volume
- Better to post 3x/week consistently than 7x one week and 0 the next
- Algorithm rewards accounts that post regularly
- Batch-create content, schedule mentally, execute via CLI

## Caption Writing

### Structure
```
Hook line (stops the scroll)

Body (value, story, or insight — 2-3 short paragraphs)

CTA (question, instruction, or prompt)

#hashtag1 #hashtag2 #hashtag3
```

### Caption Length
- **Short (< 125 chars):** Best for single images, quotes
- **Medium (125-500 chars):** Best for most posts
- **Long (500-2200 chars):** Best for carousels, storytelling

## Pitfalls

1. **Reels > everything for reach** — Instagram's algorithm heavily favors reels for discovery.
2. **Don't post and ghost** — engage with comments in the first 30 minutes after posting.
3. **Carousel first slide is everything** — if the cover doesn't compel a swipe, other slides don't matter.
4. **Stories disappear in 24h** — use highlights to preserve important ones.
5. **Hashtag research changes** — what works this month may not work next. Check explore feed regularly.
6. **Command reference** — for actual posting commands, see **ig-post**. This skill is strategy only.
7. **Chrome lifecycle** — see x-post § Chrome Lifecycle for browser troubleshooting.
