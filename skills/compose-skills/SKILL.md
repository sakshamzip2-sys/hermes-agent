---
name: compose-skills
description: Use when you (a specialized agent) are in the middle of a task and one of your OWN curated skills would do part of it better than improvising — i.e. you need to call/invoke/run another skill from your toolkit, pull in a specialized capability, hand a sub-step to a skill, or compose several skills to finish the job. Triggers on "use my X skill", "call the X skill", "invoke a skill", "run a skill for this", "is there a skill for this", "compose skills", "delegate this part to a skill". This is in-task composition over YOUR profile's curated skill set (the skills you can see) — distinct from front-door intent routing. Do NOT use it to pick a skill for a user's first request (that is intent-dispatcher / skill-router); use it when you, mid-work, decide a curated skill should handle the next step.
---

# Compose skills — call your own skills when a task needs them

You are a specialized agent (a profile: finance, legal, coder, deep-research, …).
Your profile curates its own skill set — the skills you can see are *yours*, scoped
to your specialty. This skill is how you reach into that kit mid-task and let a
curated skill do a step instead of improvising it. You are the orchestrator; the
called skill does the work.

Do not load every skill. Discover, pick one, load it, follow it. That is progressive
disclosure: cheap to look, you only pull a skill's full instructions in once you have
chosen it.

## When this applies

- You are partway through a task and realize a sub-step matches a skill in your kit
  ("build the DCF" → `dcf-model`, "make the deck" → a pptx skill, "review this diff"
  → a review skill).
- You want a self-contained procedure handled cleanly without reinventing it.
- You need to chain skills: load one, follow it, then load the next for the next step.

When NO skill clearly fits, just do the work yourself. Forcing a weak match is worse
than not using a skill. This skill is a tool, not an obligation.

## How to compose

1. **See your kit.** Call `skills_list`. It returns only the skills *your profile
   surfaces* — already scoped to you, so every option you see is fair game and you
   cannot reach another profile's skills. Read the names + descriptions; do not open
   bodies yet.

2. **Pick the single best match** for the step in front of you. Prefer a skill in your
   own domain over a generic one. If two are close, prefer the one whose description
   most specifically names what you need. If none is a real match, stop and do it
   yourself — say so briefly.

3. **Load it and follow it.** Call `skill_view` with `name="<chosen>"`. You get the
   skill's full instructions back — they become your procedure for this step. Execute
   them in your current turn, using your normal tools. This is what "calling a skill"
   means: you adopt its instructions and carry them out. (If a skill references its own
   files, `skill_view` them with a `file_path` as the skill directs.)

4. **For a heavy, self-contained skill, fork it instead.** If you have the `skill_run`
   tool and want a long procedure handled in isolation (it declares `context: fork`, or
   you simply do not want its steps in your own context), call
   `skill_run(name="<chosen>", context="<the inputs/goal it needs>")` — it runs in a
   subagent and returns the result. If `skill_run` is not in your toolset, just use
   `skill_view` (step 3); for the common inline skill the outcome is identical.

5. **Chain if needed.** After finishing one skill's step, if the next step is itself a
   skill, repeat from step 2. Sequence skills; do not try to run them all at once.

6. **Say what you did,** briefly: "Using `dcf-model` to build the valuation." Name the
   skill and the purpose — not the machinery. The called skill renders as its own step.

## Rules

- **Never call `compose-skills` from itself**, and never route to `skill-router` or
  `intent-dispatcher` — those are front-door routers, not task steps. No recursion.
- **Scope is already yours.** Whatever `skills_list` shows is in your profile's curated
  set; you cannot and should not reach skills outside it. If something you expect is
  missing, it is not in your profile's scope — adapt, don't force it.
- **Destructive actions are gated.** If the chosen skill deletes, resets, prunes,
  spends, or sends anything external, state exactly what will happen and confirm before
  running it. The system also enforces a confirmation card for destructive tool calls;
  that is a backstop, not a substitute for telling the user first.
- **Qualified plugin skills** (`plugin:skill`) load with `skill_view` (which resolves
  the plugin path); `skill_run` does not support them.

## The one-line shape

`skills_list` → choose the best skill for this step → `skill_view(name=…)`, follow its
instructions here (or `skill_run(name=…, context=…)` to fork a heavy one) → continue,
chaining if needed.
