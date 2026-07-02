# LLM-Cost Findings — token & dollar waste on the LLM path

Repo: OpenComputerV2-perf @ branch perf/backend-optimization-20260702 (oc-org/main f602ddb4b)
Area: llm-cost. Read-only investigation. Measurements taken with `.venv/bin/python`,
`HERMES_HOME` pointed at a scratch dir (no real user state touched).

Summary of what is GOOD (do not "fix"): prompt-caching layout is well-built —
`agent/prompt_caching.py` places 4 breakpoints (system + last 3 msgs), the system
prompt is cached on `agent._cached_system_prompt` and only rebuilt after compression
(`agent/system_prompt.py:509`), the "Conversation started" line is date-only for
byte-stability (`system_prompt.py:487-493`), and `tools/env_probe.py`
`get_environment_probe_line` is process-cached and emits NO clock/uptime, so it does
not bust the cache across turns. `get_tool_definitions` is memoized. The waste is
elsewhere: which MODEL side tasks run on, an allow-list that silently disables caching,
and raw tool-schema bytes.

---

## Finding 1 (HIGH) — Every auxiliary/side task runs on the expensive MAIN model by default

**Files:**
- `agent/auxiliary_client.py:3610-3676` (`_resolve_auto`, Step 1)
- `hermes_cli/config.py:1476-1513` (default `auxiliary.*` = provider `"auto"`, model `""`)
- `agent/title_generator.py:82-89` (title gen)
- `agent/conversation_compression.py:189-191` (compression)
- `gateway/agent_router.py:423-468` (profile routing classify)

**Evidence (`_resolve_auto` docstring, verbatim):**
```
Priority:
  1. User's main provider + main model, regardless of provider type.
     This means auxiliary tasks (compression, vision, web extraction,
     session search, etc.) use the same model the user configured for
     chat. ...  no surprise switches to a cheap fallback model for side tasks.
```
Default config confirms no override — `auxiliary.compression`, `.vision`,
`.web_extract`, `.skills_hub`, `.approval` all ship `provider: "auto", model: ""`
(config.py:1476-1513), and `"auto"` resolves to the main model in Step 1.

**Mechanism:** Title generation (a 3–7 word title, `title_generator.py:22-27`),
conversation summarization/compression, profile-routing classification, image-routing,
approval reasoning, and web-extract summarization all execute on whatever the user
picked for chat — e.g. Claude Opus 4.8 / Sonnet. These are trivial tasks a Haiku-class
model does equally well at a fraction of the price. Title gen additionally sets
`max_tokens=500` (`title_generator.py:86`) for a <10-word output. Compression is the
worst offender: it feeds the ENTIRE conversation transcript through the main model to
summarize it (see Finding 4).

**Impact:** HIGH. Metric: side-task tokens billed at main-model rates instead of
cheap-model rates. Every new conversation pays ≥1 main-model title call; every
compaction pays a main-model summary over the full context; profile routing pays a
main-model classify per new conversation. Moving these to a cheap default model
(e.g. Haiku) is a direct multi-× cost cut on all non-chat traffic with no UX change.

**Risk:** low-med — output quality of titles/classification is insensitive to model
tier; compression quality could shift slightly. **Effort:** low (change the default
`auxiliary.<task>.model` to a cheap slug, or make Step 1 pick a cheap sibling for
tagged "trivial" tasks). **Gated:** true (changes a user-visible config default /
model-selection behavior; needs human sign-off).

---

## Finding 2 (MEDIUM-HIGH) — Prompt caching is an allow-list; any Claude endpoint not on it silently gets 0% cache and full re-bill every turn

**File:** `agent/agent_runtime_helpers.py:1455-1510` (`anthropic_prompt_cache_policy`)

**Evidence:** the function enables caching only for hard-coded routes and otherwise
falls through to:
```
1510    return False, False
```
Enabled branches: native Anthropic (host `api.anthropic.com` or provider
`anthropic`), OpenRouter+claude, Nous-portal+claude, Nous-portal+qwen, anthropic-wire+
claude, MiniMax hosts, and alibaba-family+qwen. A Claude model served over the
OpenAI wire through any *other* base_url (a custom gateway, a proxy host not matching
these string checks) returns `(False, False)` → no `cache_control` markers are injected
(`conversation_loop.py:904`, gated on `agent._use_prompt_caching`).

**Mechanism:** With caching disabled the full system prompt + ~14.8K tokens of tool
schema + entire history are re-billed at full input price on EVERY turn instead of at
0.1× cache-read price. The in-code comments themselves flag this cliff ("serving 0%
cache hits and re-billing the full prompt on every turn", lines 1469-1470). The risk is
that the enablement is by opaque host/string match, so a config change (new relay host,
custom provider) silently drops a paying user off caching with no error.

**Impact:** MEDIUM-HIGH (config-dependent). Metric: cached-token %; a mis-detected
Claude route pays ~4–10× input cost on multi-turn chats. For the routes on the list it
is fine; the exposure is the silent-default-off behavior for anything new.

**Risk:** low. **Effort:** med (add a config escape hatch
`model.prompt_caching: on|off|auto` so operators can force-enable for a known-good
Anthropic-compatible endpoint instead of relying on host string matching; add a
one-time WARN when a `claude-*` model resolves to `(False,False)`). **Gated:** false
(additive config + a log line; no contract change). *Suspected* magnitude depends on
how often prod points Claude at a non-allow-listed host — verify against the live
`providers.anthropic` base_url.

---

## Finding 3 (MEDIUM) — ~14.8K tokens of tool schema ship on every API call (29 tools); several are oversized and one is gated-but-present

**File:** `toolsets.py:31-84` (`_HERMES_CORE_TOOLS`), resolved via
`model_tools.get_tool_definitions(['hermes-cli'], [], quiet_mode=True)`

**Evidence (measured, this repo, scratch HERMES_HOME):**
```
num_tools 29
total_schema_chars 59179 approx_tokens 14794
  8634 delegate_task
  5925 session_search
  5681 terminal
  5183 computer_use
  4228 skill_manage
  2836 memory
  2585 patch
  2423 execute_code
  2235 clarify
  2088 http_request
  ...
```
`delegate_task` alone is ~2,150 tokens; `session_search` ~1,480; `terminal` ~1,420;
`computer_use` ~1,300 and appeared in the default CLI set even though it is documented
as gated on the `cua-driver` install (`toolsets.py:83`).

**Mechanism:** Product invariant #2 — every core tool's schema is per-call cost. On the
first turn of every conversation (cache write, billed at 1.25×) and on every turn for
any non-cached route (Finding 2), all ~14.8K schema tokens are paid. The four largest
descriptions carry long prose ("TWO MODES...", config-value interpolation like
`max_concurrent_children`, `max_spawn_depth`) that could be trimmed or moved behind a
`skill_view`-style on-demand detail fetch.

**Impact:** MEDIUM. Metric: input tokens/call. Trimming the top-5 descriptions ~30%
and dropping truly-inapplicable gated tools (computer_use when no cua-driver) saves
~2–4K tokens on the cache-write turn of every conversation and on every uncached turn.

**Risk:** med — description text influences model tool-use accuracy; over-trimming can
degrade behavior. **Effort:** med. **Gated:** true for any tool *removal*; false for
prose tightening of existing descriptions (but verify tests that assert description
substrings, e.g. `tests/**` referencing tool text).

---

## Finding 4 (MEDIUM) — Each compaction makes TWO main-model passes over the full context (summary + memory extraction)

**File:** `agent/conversation_compression.py:189-191` (summary call) and `:655-661`
(`agent.commit_memory_session(messages)` — memory extraction)

**Evidence:**
```
189    client, aux_model = get_text_auxiliary_client(
190        "compression",
191        main_runtime=agent._current_main_runtime(),
...
657    # Trigger memory extraction on the current session before the
658    # transcript is rewritten ...
661    agent.commit_memory_session(messages)
```
Both `get_text_auxiliary_client("compression", ...)` and the memory-extraction path
default to the main model (Finding 1). After the summary, the code invalidates and
rebuilds the system prompt (`:651-653`), which correctly resets the prompt cache — but
that means the post-compaction turn also pays a fresh cache-write over system + 14.8K
tool tokens.

**Mechanism:** A single compaction event therefore costs: (a) a main-model summary over
the whole soon-to-be-dropped transcript, (b) a main-model memory-extraction pass over
the same messages, and (c) a cache-write on the next turn. (a)+(b) are the same large
input processed twice by an expensive model.

**Impact:** MEDIUM. Metric: main-model input tokens per compaction. Fixing Finding 1
(cheap model for compression + extraction) removes most of it; additionally the summary
and extraction could share one pass/prompt rather than two independent LLM calls over
identical input.

**Risk:** med (extraction and summary have different objectives; merging needs care).
**Effort:** med. **Gated:** false (internal; but if merged into one call, verify
memory-extraction tests still pass).

---

## Finding 5 (LOW) — Title generation fires unconditionally on the first 1–2 exchanges with a 500-token ceiling on a <10-word output

**File:** `agent/title_generator.py:51-98` and `:158-196` (`maybe_auto_title`)

**Evidence:** `generate_title(... max_tokens=500 ...)` (`:86`) for a prompt that asks for
"a short, descriptive title (3-7 words)" (`:22-27`); `maybe_auto_title` starts a
background thread on every first/second exchange (`:181-196`).

**Mechanism:** Runs on the main model (Finding 1). The generous `max_tokens=500` does
not directly bill unused tokens, but a misbehaving model could emit up to 500 tokens;
more importantly this is one guaranteed extra main-model call per new conversation whose
input (system prompt + 2×500-char snippets) is billed at main-model rates.

**Impact:** LOW (bounded to 1 call/new-conversation; input only). Metric: extra
main-model calls/day ≈ new-conversations/day.

**Risk:** low. **Effort:** low (cap `max_tokens` to ~24; route to cheap model via
Finding 1). **Gated:** false.

---

### Cross-cutting note (not a separate finding)
The stream-disconnect retry (`agent/chat_completion_helpers.py:2509-2559`) only
re-sends when a tool call was in-flight AND the error is transient AND attempts remain —
it is appropriately conservative and not a retry-storm source. On retry the full request
is re-sent (re-billed input), but prompt caching absorbs most of that where enabled
(Finding 2). No change recommended.
