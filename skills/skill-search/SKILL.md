---
name: skill-search
description: Use when you need to find candidate skills in a LARGE catalog and listing them all would be wasteful — it runs an FTS5 bm25 keyword search over the lightweight skill index (name + description + category) and returns the top-K most relevant skills for a query, instead of carrying every description in context. Ideal for big scoped profiles (e.g. the security profile's ~870 cybersecurity skills). Use skill-router when you want to PICK and run a single best skill; use this when you want to RETRIEVE a shortlist to choose from. Never reads a skill body.
tags:
- retrieval
- skills
- search
- fts5
---

# Skill search (FTS5 top-K retrieval)

Retrieve the most relevant skills for a query from the LOCAL installed catalog,
cheaply, without loading every description into context. This is the L2 retrieval
layer: progressive disclosure (L1) keeps descriptions out of the body, scoping (L3)
limits the catalog to a profile, and this narrows a large scoped catalog to a
shortlist per task.

## When to use this vs the router

- `skill-search` — "give me the candidate skills for X" → a ranked shortlist you
  then read with `skill_view`. Best when the catalog is large (hundreds of skills).
- `skill-router` — "pick the one skill to run for X" → a single decision.

## How to run

    python {skill_dir}/search.py "<query>" [-k 8] [--category cybersecurity]

It prints JSON:

    {"query": "...", "backend": "fts5"|"like", "count": N,
     "results": [{"name", "description", "category", "score"}, ...]}

- `backend: fts5` is the bm25 ranking; `like` is the substring fallback used when
  FTS5 is unavailable or the query has no usable token. Either way every skill stays
  reachable via `skills_list` / `skill_view` — this only narrows what is surfaced.
- `--category` restricts the search space (e.g. `cybersecurity`,
  `reverse-engineering`) to cut false positives in a multi-domain catalog.

## Workflow

1. Run `search.py "<the user's task, verbatim>"` (add `--category` if the profile
   spans several domains).
2. Read the returned shortlist. If one clearly fits, load it with
   `skill_view(name)`; if several plausibly fit, read their descriptions and pick.
3. If `count` is 0, broaden the query (fewer/rarer terms) or drop `--category`, then
   fall back to `skills_list` for the full catalog.

## Verification

- A query like `"analyze a memory dump for credential theft"` returns
  memory-forensics / credential-dumping skills in the top results.
- The catalog is the SAME index the router reads — there is no second index to keep
  in sync, and no skill body is ever read.
