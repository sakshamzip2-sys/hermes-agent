---
name: li-read
description: Read LinkedIn data via Unipile MCP tools — posts, reactions, comments, people search, company search, job search.
tags: [linkedin, read, posts, comments, reactions, search, unipile, mcp]
version: 2.0.0
---

# LinkedIn — Read & Search

Fetch posts, reactions, comments, and search LinkedIn for people, companies, and jobs using **Unipile MCP tools**.

## When to Use This Skill

- Viewing your own LinkedIn posts and their performance
- Reading reactions and comments on posts
- Searching for people on LinkedIn
- Searching for companies
- Searching for job postings
- Getting search parameter IDs (locations, industries, etc.)

## Prerequisites

- Unipile MCP server running and connected
- LinkedIn account connected in Unipile

> **Tool naming:** All Unipile tools are prefixed `mcp_unipile_` by Hermes.
> Use the full name exactly as shown below. Do NOT use short forms — they will fail.

## Tools

### List Your Posts

**Tool:** `mcp_unipile_unipile_list_my_posts`

```
Parameters:
  account_id: string (required) — LinkedIn account ID (LMI's: uj_Eamc_STWRykk_L5jW4Q)
  limit: number (optional) — Number of posts to return
```

Returns: post IDs, text preview, engagement counts (likes, comments, shares), timestamps.

### Get a Specific Post

**Tool:** `mcp_unipile_unipile_get_linkedin_post`

```
Parameters:
  post_id: string (required) — LinkedIn post ID or URL
```

Returns: full post content, reaction count, comment count, share count.

### List Post Reactions

**Tool:** `mcp_unipile_unipile_list_post_reactions`

```
Parameters:
  post_id: string (required) — LinkedIn post ID
```

Returns: who reacted, reaction type (like, celebrate, support, love, insightful, funny).

### List Post Comments

**Tool:** `mcp_unipile_unipile_list_post_comments`

```
Parameters:
  post_id: string (required) — LinkedIn post ID
```

Returns: comment text, author, timestamp, comment ID (for replying via **li-post**).

### Search People

**Tool:** `mcp_unipile_unipile_search_linkedin_people`

```
Parameters:
  account_id: string (required) — LinkedIn account ID (Archit's: RGAN3OJoQ5q4J9mXSxppbA)
  keywords: string (required) — Search query
  location_id: string (optional) — Location filter (get IDs from mcp_unipile_unipile_get_search_param_ids)
  industry_id: string (optional) — Industry filter
  company_id: string (optional) — Company filter
  limit: number (optional) — Max results
```

Returns: profile details, headline, location, connection degree.

### Search Companies

**Tool:** `mcp_unipile_unipile_search_linkedin_companies`

```
Parameters:
  account_id: string (required) — LinkedIn account ID (Archit's: RGAN3OJoQ5q4J9mXSxppbA)
  keywords: string (required) — Search query
  limit: number (optional) — Max results
```

Returns: company info, size, industry, location.

### Search Jobs

**Tool:** `mcp_unipile_unipile_search_linkedin_jobs`

```
Parameters:
  account_id: string (required) — LinkedIn account ID (Archit's: RGAN3OJoQ5q4J9mXSxppbA)
  keywords: string (required) — Search query
  location_id: string (optional) — Location filter
  limit: number (optional) — Max results
```

Returns: job postings, company, location, date posted.

### Get Search Parameter IDs

**Tool:** `mcp_unipile_unipile_get_search_param_ids`

```
Parameters:
  account_id: string (required) — LinkedIn account ID (Archit's: RGAN3OJoQ5q4J9mXSxppbA)
  type: string (required) — Parameter type: "location", "industry", "company", etc.
  query: string (required) — Search query for the parameter
```

Returns: parameter IDs to use as filters in people/company/job searches.

## Common Patterns

### Check engagement on your latest post
```
1. mcp_unipile_unipile_list_my_posts(account_id="RGAN3OJoQ5q4J9mXSxppbA") → get latest post_id
2. mcp_unipile_unipile_list_post_reactions(post_id) → who reacted
3. mcp_unipile_unipile_list_post_comments(post_id) → what people said
```

### Find people in a specific industry and location
```
1. mcp_unipile_unipile_get_search_param_ids(account_id="RGAN3OJoQ5q4J9mXSxppbA", type="location", query="San Francisco") → location_id
2. mcp_unipile_unipile_get_search_param_ids(account_id="RGAN3OJoQ5q4J9mXSxppbA", type="industry", query="AI") → industry_id
3. mcp_unipile_unipile_search_linkedin_people(account_id="RGAN3OJoQ5q4J9mXSxppbA", keywords="founder", location_id, industry_id)
```

### Analyze post performance
```
1. mcp_unipile_unipile_list_my_posts(account_id="RGAN3OJoQ5q4J9mXSxppbA", limit=10) → get all recent posts
2. For each post: mcp_unipile_unipile_get_linkedin_post(post_id) → get reaction/comment counts
3. Compare engagement across posts
```

## Important: Unipile, NOT OpenCLI

LinkedIn operations use **Unipile MCP tools**, not `opencli linkedin`. Always use:
- `mcp_unipile_unipile_list_my_posts` (not `opencli linkedin posts`)
- `mcp_unipile_unipile_search_linkedin_people` (not `opencli linkedin people-search`)

## Pitfalls

1. **Tool name prefix** — all Unipile tools must be called with the `mcp_unipile_` prefix. The short form will NOT work.
2. **Archit's account_id is known** — `RGAN3OJoQ5q4J9mXSxppbA`. Skip the `mcp_unipile_unipile_get_accounts` call when you know the user is Archit.
3. **Search param IDs required for filters** — location, industry, company filters need numeric IDs from `mcp_unipile_unipile_get_search_param_ids`. Cannot use plain text.
4. **People search has rate limits** — LinkedIn's Commercial Use Limit applies. Don't spam searches.
5. **NOT OpenCLI** — all LinkedIn reads go through Unipile MCP, not `opencli linkedin`.
6. **Post IDs are opaque strings** — get them from `mcp_unipile_unipile_list_my_posts` or `mcp_unipile_unipile_get_linkedin_post`. Don't guess.
