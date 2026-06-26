---
name: x-thread-craft
description: X/Twitter thread content strategy — structure, hooks, pacing, and engagement patterns. References x-post for posting mechanics.
tags: [x, twitter, thread, content, strategy, writing, engagement]
version: 1.0.0
---

# X/Twitter — Thread Craft

Strategy and structure for high-performing X/Twitter threads. For actual posting commands, see **x-post**.

## When to Use This Skill

- Planning a multi-tweet thread
- Writing thread hooks and structure
- Deciding thread length and pacing
- Optimizing threads for engagement
- Converting long-form content into threads

## Thread Anatomy

### Structure Template

```
Tweet 1 (Hook):     Stop the scroll. Bold claim, question, or promise.
Tweet 2 (Context):  Why this matters. Set up the story.
Tweet 3-N (Body):   Deliver value. One idea per tweet.
Tweet N+1 (CTA):    Ask for engagement. Retweet, follow, bookmark.
Tweet N+2 (Plug):   Optional self-promo. Link to newsletter, product, profile.
```

### Optimal Length
- **5-7 tweets:** Sweet spot for most topics
- **10-15 tweets:** Deep dives, tutorials, case studies
- **3-4 tweets:** Quick insights, hot takes with evidence
- **20+:** Only for truly exceptional content (lists, mega-threads)

## Hook Formulas (Tweet 1)

The hook determines 80% of thread performance. Formulas that work:

1. **Contrarian claim:** "Most people think X. They're wrong. Here's why:"
2. **Numbered promise:** "7 lessons from [experience] that changed how I [outcome]:"
3. **Story opener:** "In 2024, I [did thing]. It [unexpected result]. Here's the full story:"
4. **Question:** "[Provocative question]? I spent [time] figuring it out. Thread:"
5. **Bold stat:** "[Surprising number/stat]. Here's what nobody tells you about it:"
6. **Before/after:** "6 months ago I [before state]. Now I [after state]. Here's exactly what I did:"

## Writing Rules

### Per-Tweet Rules
- **One idea per tweet** — if you need "and" you need two tweets
- **Each tweet works standalone** — readers join mid-thread
- **Short sentences** — max 2 sentences per tweet, aim for 1
- **No filler words** — cut "basically", "actually", "just", "really"
- **Visual breaks** — use line breaks within tweets for readability

### Thread-Level Rules
- **Front-load value** — best insights in tweets 2-4 (before drop-off)
- **Vary tweet length** — alternate long/short for rhythm
- **Use proof** — screenshots, numbers, examples > theory
- **End strong** — CTA tweet should feel earned, not begged

## Formatting Techniques

### Lists within tweets
```
The 3 pillars of [topic]:

1. [Point] — [brief explanation]
2. [Point] — [brief explanation]
3. [Point] — [brief explanation]
```

### Story beats
```
Tweet 3: The problem I faced
Tweet 4: What I tried first (failed)
Tweet 5: The breakthrough moment
Tweet 6: The result
```

### Evidence tweets
```
Don't just say "it works."

Show:
- Screenshots of results
- Before/after numbers
- Testimonials
- Data
```

## Posting Threads

To post a thread, use the **x-post** skill. Thread syntax:

```bash
opencli twitter post "Tweet 1 (hook)\n\n---\n\nTweet 2 (context)\n\n---\n\nTweet 3 (value)\n\n---\n\nTweet 4 (CTA)" -f json
```

The delimiter `\n\n---\n\n` separates each tweet in the thread.

## Thread Types & Templates

### Tutorial Thread (7 tweets)
1. Hook: "How to [achieve outcome] in [timeframe]:"
2. Context: Why this approach works
3. Step 1
4. Step 2
5. Step 3
6. Common mistakes to avoid
7. CTA: "Bookmark this for later. Follow for more [topic]."

### Story Thread (6 tweets)
1. Hook: Inciting incident or surprising outcome
2. Background: Setup context
3. Conflict: What went wrong / the challenge
4. Turning point: The insight or pivot
5. Resolution: The result with proof
6. Lesson + CTA

### Listicle Thread (10 tweets)
1. Hook: "10 [things] that [benefit]:"
2-9. One item per tweet with brief explanation
10. CTA: "Which one resonated most? Reply below."

### Breakdown Thread (5 tweets)
1. Hook: "[Person/company] did [impressive thing]. Here's how:"
2. The strategy/framework they used
3. Specific tactic 1 with evidence
4. Specific tactic 2 with evidence
5. Key takeaway + CTA

## Engagement Optimization

- **Post time:** Threads perform best 8-10am audience timezone (weekdays)
- **Self-reply boost:** Like and retweet your own thread's first tweet immediately
- **Quote your hook:** 2-4 hours after posting, quote-tweet your hook with a one-line summary
- **Pin thread:** If evergreen, pin to profile
- **Add context tweet:** Reply to your own thread with "If you found this useful, you'll love my [thing]"

## Pitfalls

1. **Hook is everything** — spend 50% of effort on tweet 1. Bad hook = nobody reads the rest.
2. **Don't number tweets** — "1/12" or "(thread)" in the hook reduces engagement. X shows thread indicator automatically.
3. **Thread delimiter** — must be exactly `\n\n---\n\n` when posting via x-post. Not `---` alone.
4. **Don't repeat the hook in tweet 2** — many people rephrase their hook. Move forward immediately.
5. **Avoid walls of text** — if a single tweet is > 200 chars, consider splitting it.
6. **CTA placement** — put CTA in second-to-last tweet AND last tweet (different CTAs). Many readers skip the last tweet.
7. **For posting mechanics** — see **x-post** skill. This skill is strategy only.
