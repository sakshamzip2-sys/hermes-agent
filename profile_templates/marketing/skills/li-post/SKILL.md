---
name: li-post
description: Create LinkedIn posts and reply to comments via Unipile MCP tools. NOT OpenCLI — LinkedIn uses Unipile.
tags: [linkedin, post, comment, reply, unipile, mcp]
version: 2.0.0
---

# LinkedIn — Post & Comment

Create posts and reply to comments on LinkedIn using the **Unipile MCP tools**. LinkedIn operations go through Unipile, NOT OpenCLI.

## When to Use This Skill

- Creating a LinkedIn post (text, with optional image)
- Replying to comments on LinkedIn posts
- Adding a new top-level comment on a post

## Prerequisites

- Unipile MCP server running and connected (`hermes mcp test unipile`)
- LinkedIn account connected in Unipile

## Tools

> **Tool naming:** All Unipile tools are prefixed `mcp_unipile_` by Hermes.
> Use the full name exactly as shown below (e.g. `mcp_unipile_unipile_create_linkedin_post`).
> Do NOT use the short form (`unipile_create_linkedin_post`) — it will fail.

### Create a LinkedIn Post

**Tool:** `mcp_unipile_unipile_create_linkedin_post`

```
Parameters:
  account_id: string (required) — LinkedIn account ID from mcp_unipile_unipile_get_accounts
  text: string (required) — Post content
  image_path: string (optional) — Local absolute file path to an image to attach
```

**Usage pattern:**
1. First get your LinkedIn account ID:
   - Call `mcp_unipile_unipile_get_accounts` → find the LinkedIn account → note the `account_id`
   - **Shortcut:** Laser Magic India's LinkedIn account_id is `uj_Eamc_STWRykk_L5jW4Q` — skip the lookup when posting for LMI.
2. Then create the post:
   - Call `mcp_unipile_unipile_create_linkedin_post` with `account_id` and `text`

**Example flow:**
```
Step 1: mcp_unipile_unipile_get_accounts → returns account_id "RGAN3OJoQ5q4J9mXSxppbA" for LinkedIn
Step 2: mcp_unipile_unipile_create_linkedin_post(account_id="RGAN3OJoQ5q4J9mXSxppbA", text="Excited to share...")
```

### Reply to a Comment

**Tool:** `mcp_unipile_unipile_reply_to_comment`

```
Parameters:
  post_id: string (required) — LinkedIn post ID
  comment_id: string (required) — ID of the comment to reply to (omit for new top-level comment)
  text: string (required) — Reply text
```

**Usage pattern:**
1. Get the post ID from `mcp_unipile_unipile_list_my_posts` or `mcp_unipile_unipile_get_linkedin_post` (see **li-read**)
2. Get comment IDs from `mcp_unipile_unipile_list_post_comments` (see **li-read**)
3. Call `mcp_unipile_unipile_reply_to_comment` with the IDs and your reply text

**For a new top-level comment:** omit `comment_id` — the tool adds a fresh comment on the post.

## LinkedIn Post Formatting

- **Max length:** ~3,000 characters
- **Tone:** Professional but human, storytelling works well
- **Line breaks:** Short paragraphs (1-2 sentences), generous whitespace
- **Hook:** First 2 lines visible before "see more" fold (~210 chars) — must compel clicks
- **Hashtags:** 3-5 at the bottom of the post
- **CTA:** End with a direct question to drive comments

### Post Structure Template (Archit's preferred style)
```
[Bold claim or provocative statement — 1 line]

[Contrast or expansion — 1-2 lines]

[Data point or real-world signal — grounds it in current events]

[What is actually changing — short punchy paragraphs, no bullet points in body]

[Implication for the reader — make it personal]

[Direct question CTA]

#hashtag1 #hashtag2 #hashtag3 #hashtag4 #hashtag5
```

Style rules for Archit:
- No bullet points in the post body (they kill the scroll momentum)
- Short punchy paragraphs — 1-3 sentences max each
- Data-backed: pull real numbers from Twitter research to anchor claims
- Conversational, not corporate — write like texting not presenting
- Hook must be a bold declarative claim, not a question

## Common Patterns

### Simple text post
```
1. mcp_unipile_unipile_create_linkedin_post(account_id="RGAN3OJoQ5q4J9mXSxppbA", text="Your post content here")
```

### Post with generated image (preferred full workflow)
```
1. opencli twitter search "topic" --product live --exclude retweets --limit 15 -f json
   → scan for current angles, data points, hot takes to ground the post in real signal
2. image_generate(prompt="...", aspect_ratio="landscape") → returns local file path (e.g. /root/.hermes/cache/images/xxx.png)
3. vision_analyze(image_url=<path>) → confirm image looks right before posting
4. mcp_unipile_unipile_create_linkedin_post(account_id="RGAN3OJoQ5q4J9mXSxppbA", text="...", image_path=<local file path>)
```

NOTE: `image_path` takes a local absolute file path from image generation output.
The image generation is done separately via `image_generate` first, then the path is passed to the post tool.

### Reply to engagement on your post
```
1. mcp_unipile_unipile_list_my_posts → get post_id (see li-read)
2. mcp_unipile_unipile_list_post_comments(post_id) → get comment_id (see li-read)
3. mcp_unipile_unipile_reply_to_comment(post_id, comment_id, text="Thanks for the insight!")
```

## Important: Unipile, NOT OpenCLI

LinkedIn operations use **Unipile MCP tools**, not `opencli linkedin`. The `opencli linkedin` adapter exists but is NOT used for this account. Always use:
- `mcp_unipile_unipile_create_linkedin_post` (not `opencli linkedin post`)
- `mcp_unipile_unipile_reply_to_comment` (not any opencli command)

## Pitfalls

1. **Tool name prefix** — all Unipile tools must be called with the `mcp_unipile_` prefix. `unipile_create_linkedin_post` will NOT work — use `mcp_unipile_unipile_create_linkedin_post`.
2. **Archit's account_id is known** — `RGAN3OJoQ5q4J9mXSxppbA`. You can skip the `mcp_unipile_unipile_get_accounts` call when posting for Archit.
3. **NOT OpenCLI** — never use `opencli linkedin` for this account. All LinkedIn goes through Unipile MCP.
4. **Hook in first 210 chars** — LinkedIn shows ~210 chars before the "see more" fold. Front-load value.
5. **Hashtag placement** — put hashtags at the end of the post, not inline.
6. **image_path not image_generate_prompt** — generate the image separately with `image_generate` first, then pass the returned local file path as `image_path` to the post tool.
7. **Post formatting is plain text** — LinkedIn strips most markdown. Use line breaks and spacing, not bold/italic syntax.
