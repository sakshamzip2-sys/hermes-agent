# findings/SUMMARY.md: consolidated backend-optimization investigation

Branch `perf/backend-optimization-20260702` @ oc-org/main f602ddb4b. 8 read-only agents, all evidence-backed with file:line. Full detail per area in the sibling `findings/<area>.md`.

## The one number that matters most
The api_server path (central frontend → VM :8642, every web chat turn) constructs a **full `AIAgent` per HTTP request** with no per-session cache, unlike the native messaging gateway which caches agents (`gateway/run.py:2726 _agent_cache`). Two independent agents measured this at **~235ms (empty home) / ~150ms warm** of pure pre-LLM CPU per turn, dominated by three reducible costs: SSL/CA-bundle rebuild, live provider HTTP probes, and config/skill re-parse. Prompt-cache stability is NOT broken by the rebuild (verified), so it is pure latency/RSS churn.

## Cross-area convergences (one fix, several payoffs)
1. **SSL context rebuilt 6-7x per agent construction** — api-hotpath F3, state-io F1. **FIXED, iteration 1** (0 re-parses, cert set byte-identical).
2. **`model_metadata` probes a remote base_url on the hot path AND in tests** — api-hotpath F4, state-io F1, tests-ci F1/F2/F3. One production fix (skip probe for non-loopback base_urls + negative-cache) removes per-request latency AND ~2-5 min of test wall-clock.
3. **`httpx` drags rich+pygments+click into the headless server** — memory-rss F1. Stub `httpx._main` before import: -6.8MB measured.

## Ranked non-gated backlog (impact / risk, highest first)
| # | id | area | what | impact | risk | effort |
|---|----|------|------|--------|------|--------|
| ✅1 | SSL-ctx | api-hotpath F3 / state-io F1 | shared SSL context across keepalive builders | HIGH (~110-300ms/turn) | low | low |
| 2 | MEM-F1 | memory-rss F1 | stub httpx._main (no rich/pygments in server) | HIGH (-7-16MB RSS) | low | low |
| 3 | BOOT-F1 | startup-boot F1 | tool-discovery substring prefilter before ast.parse | HIGH (~95-225ms first msg + CLI) | low | low |
| 4 | BOOT-F2 | startup-boot F2 | sync_skills _dir_hash mtime/size signature short-circuit | HIGH (~0.5s warm boot, more on prod) | low | med |
| 5 | META-probe | api-hotpath F4 / state-io F1 / tests-ci F1-3 | skip ollama/local probe for non-loopback base_url + negative-cache | HIGH (per-turn + tests) | low | low-med |
| 6 | API-F2 | api-hotpath F2 | move `_create_agent` off event loop in /v1/runs | HIGH (tail latency all reqs) | low | low |
| 7 | API-F6 | api-hotpath F6 | cache `/v1/skills` scan (mtime/TTL) + to_thread | HIGH (prod 200-430ms loop stall) | low | low |
| 8 | API-F5 | api-hotpath F5 | to_thread sync sqlite/dir-scan in chat handlers; lazy ResponseStore accessed_at | MED-HIGH | low | low-med |
| 9 | API-F7 | api-hotpath F7 | SSE queue via call_soon_threadsafe + asyncio.Queue | MED | low | low-med |
| 10 | BA-1 | blocking-async BA-1 | route hot-path SessionDB through to_thread/AsyncSessionDB | HIGH (cross-user HOL blocking) | med | med |
| 11 | BA-3 | blocking-async BA-3 | config-driven gateway agent-executor max_workers (was hard 10) | MED (concurrency ceiling) | low | low |
| 12 | BA-4 | blocking-async BA-4 | `gh pr comment` subprocess → async (30s loop stall) | MED | low | low |
| 13 | BA-5 | blocking-async BA-5 | hold fire-and-forget watcher task refs + error callbacks | MED (reliability) | low | low |
| 14 | BA-7 | blocking-async BA-7 | real ClientTimeout on weixin send session | LOW | low | low |
| 15 | SIO-F3 | state-io F3 | cache decoded conversation per (session, MAX(msg id)) | MED (per-msg on long sessions) | med | med |
| 16 | SIO-F4 | state-io F4 | PRAGMA synchronous=NORMAL on WAL state.db (durability trade, flag in PR) | MED (VM fsync/turn) | low-med | low |
| 17 | SIO-F5 | state-io F5 | kanban notifier: stat-not-create, persistent conn, idle backoff | LOW-MED (bg churn) | low | low |
| 18 | SIO-F2 | state-io F2 | raise skills-prompt LRU 8→64; external-dir snapshot; debounce record_offered | HIGH (new-chat on profiles) | low | low-med |
| 19 | MEM-F4 | memory-rss F4 | pop 3 per-session dicts in existing teardown path | LOW-MED (slow leak) | low | low |
| 20 | BOOT-F4 | startup-boot F4 | MCP discovery concurrent with runner.start + join guard | MED (~0.3s, up to 120s if MCP slow) | med | med |
| 21 | LLM-2 | llm-cost F2 | `model.prompt_caching: on/off/auto` escape hatch + WARN on claude→(False,False) | MED-HIGH (cache cliff) | low | med |
| 22 | LLM-5 | llm-cost F5 | title-gen max_tokens 500→~24 | LOW | low | low |
| 23 | API-F8 | api-hotpath F8 | model-availability probe cache per-model not per-set | LOW-MED (router $) | low | low |
| 24 | TEST-F5 | tests-ci F5 | git template-repo fixture (copytree not re-init) | LOW-MED (~10-25s) | low-med | low-med |
| 25 | TEST-F6 | tests-ci F6 | heartbeat test: sub-second interval, drop 1.2s real sleep | LOW (~1s) | low | low |
| 26 | BA-8 | blocking-async BA-8 | shared httpx/aiohttp client on base adapter for media send/cache | LOW | low | med |
| 27 | SIO-F6 | state-io F6 | hot-path read-only callers → load_config_readonly (no deepcopy) | LOW | low | med (audit) |

## GATED — NEEDS HUMAN DECISION (recommendation carried into OPTIMIZATION_REPORT.md)
- **LLM-1** (llm-cost F1): default auxiliary tasks (title/compression/routing/vision) to a cheap model. HIGHEST dollar impact of the whole audit, but changes a user-visible model-selection default. Recommend: default `auxiliary.{title,compression,agent_router}.model` to a Haiku-class slug with a config opt-out.
- **LLM-3 / API-F9** (llm-cost F3, api-hotpath F9): ~14.8K tokens of tool schema on every call; trim top-5 verbose descriptions and drop gated-but-present `computer_use` when no cua-driver. Capability/contract change. Recommend prose-tightening only, guarded by description-substring tests.
- **BOOT-F3** (startup-boot F3): lazy-import `account_usage` (OpenAI SDK chain, ~68-75ms boot + 52MB-on-trigger). Ungated mechanically but touches a test-patch surface; do with `test_usage_command` as the gate.
- **DW-1..DW-6** (deadweight, all gated): remove tracked session artifacts (96KB), `.skills-archive/` (224KB jailbreak content), root translations (108KB); move RL modules (`batch_runner`/`trajectory_compressor`/`toolset_distributions`, 3.25K LOC) out of the customer wheel; consolidate 3 duplicated model catalogs; consider dropping `requests` (third HTTP stack, 27 sites). All deletion/packaging/contract → human call.
- **MEM-F2/F3**: consolidate httpx+aiohttp (~30MB, transport change); subprocess-isolate `/usage` (52MB, execution-model change).
- **BA-2** (blocking-async): dedicated executor for api_server agent turns (HIGH value, but a concurrency-model change on the correctness-sensitive serving path — do carefully with load evidence).

## Verified clean (do not touch)
Prompt-cache layout (4 breakpoints, date-only timestamp, cached system prompt, env-probe emits no clock); all 23 platform adapters lazy; openai/prompt_toolkit not in server chain; state.db WAL + indexes + one persistent connection per profile; config/YAML/.env mtime-cached; aux client cache bounded; stream-disconnect retry conservative.
