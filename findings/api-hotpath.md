# api-hotpath — per-request waste on the api_server serving path

Investigator: read-only perf agent, 2026-07-02.
Repo: `/Users/saksham/Vscode/OpenComputerV2/OpenComputerV2-perf` @ `perf/backend-optimization-20260702` (oc-org/main f602ddb4b).
Method: code read of `gateway/platforms/api_server.py` + `gateway/run.py` message path, plus live measurements in a sandbox `HERMES_HOME`
(`.../scratchpad/inv-home`, fake provider `base_url: http://127.0.0.1:9/v1`, gateway booted on `:18642` with `API_SERVER_KEY=bench-key`).

## AUTH (answer to the bench 401 question)

**Exact scheme: `Authorization: Bearer <API_SERVER_KEY>` — and nothing else.**

- `gateway/platforms/api_server.py:1090-1114` (`_check_auth`): only `Authorization: Bearer ` prefix is parsed, compared with
  `hmac.compare_digest(token, self._api_key)`. `X-API-Key` is **not** supported.
- Key resolution: `api_server.py:894` — `self._api_key: str = extra.get("key", os.getenv("API_SERVER_KEY", ""))`; `extra["key"]` is set from
  `API_SERVER_KEY` env at gateway-config build (`gateway/config.py:1599`).
- **Live verification** (sandbox gateway on :18642, `API_SERVER_KEY=bench-key`):
  ```
  health:200 models_bearer:200 models_xapikey:401 models_wrongkey:401
  ```
- **Why the bench got 401 even with Bearer:** two footguns, both verified in-tree:
  1. `hermes_cli/env_loader.py:237-238`: `load_hermes_dotenv` loads `$HERMES_HOME/.env` (default `~/.hermes/.env`) with **`override=True`** —
     a `.env` `API_SERVER_KEY` silently clobbers the shell-exported `API_SERVER_KEY=bench-key` inside the gateway process. This machine's real
     `~/.hermes/.env` DOES define `API_SERVER_KEY` (verified: `grep -c "^API_SERVER_KEY=" ~/.hermes/.env` → 1). Any bench run whose gateway did
     not have `HERMES_HOME` pointed at an env-free sandbox authenticated against the *`.env` key*, not the exported one.
  2. This machine runs an always-on gateway daemon on `:8642` (launchd); a bench gateway that fails to bind leaves requests hitting the
     production daemon with a different key.
  There is also a machine-global managed scope (`/etc/hermes` or `$HERMES_MANAGED_DIR`, `hermes_cli/managed_scope.py:52-71`,
  applied last with override — `env_loader.py:251-280`), which can pin `API_SERVER_KEY` independent of `HERMES_HOME`; not present on this
  machine but the same class of override.

Auth-path cost itself is negligible (constant-time compare; baseline measured 401 rejection at ~5ms end-to-end).

---

## F1 — A full `AIAgent` is constructed from scratch for every request (no per-session agent cache)

- **File:** `gateway/platforms/api_server.py:1443` (`_create_agent`), called per request at `:6234` (`_run_agent_impl._run`, chat/responses/
  session-chat) and `:6518` (`/v1/runs`).
- **Evidence (measured, empty sandbox home — i.e. LOWER bound; prod Maya has 117 skills + profiles):**
  ```
  run 1: total=253.4ms runtime_kwargs=12.5ms ... AIAgent_ctor=235.3ms
  run 2: total=236.9ms runtime_kwargs=9.1ms  ... AIAgent_ctor=225.0ms
  ```
  cProfile of 3 constructions (0.959s total):
  ```
  21   0.776  {method 'load_verify_locations' of '_ssl._SSLContext'}   # 7 SSL ctx builds/agent, ~37ms each
  15   httpx Client __init__                                            # 5 httpx clients/agent
   3   0.344  context_compressor.__init__ → get_model_context_length    # live HTTP probes, see F4
   3   0.262  ssl_guard.verify_ca_bundle                                 # ~87ms/agent CA-bundle validation
  18   _load_config_impl (6 full load_config pipelines/agent)
  198  _secure_dir (66 chmod/stat per agent via ensure_hermes_home)
  ```
- **Why it costs:** every conversation-stable thing — provider client (TLS/keep-alive pool), SSL contexts, tool schemas, toolset resolution,
  config pipeline, context compressor, memory manager — is rebuilt per HTTP request. The native gateway already solved this: it keeps a
  per-session-key LRU **`self._agent_cache`** (`gateway/run.py:2726`) and evicts on reset/expiry; api_server has no equivalent. A fresh
  provider client per request also means **no connection reuse to the LLM provider between turns** (new TCP+TLS handshake per request →
  added time-to-first-token). Note the prompt-cache invariant is NOT broken by the rebuild — `agent/conversation_loop.py:257`
  (`_restore_or_build_system_prompt`) restores the stored per-session system prompt verbatim from state.db, and the timestamp is date-only
  (`agent/system_prompt.py:486-493`) — the cost is pure CPU/latency/RAM churn, and it silently depends on that DB roundtrip staying healthy.
- **Impact:** HIGH — ≥235ms per chat request server-side overhead (before any model work) + RAM/GC churn on VMs with ~1GB free.
- **Metric:** per-request latency (pre-LLM); RSS churn; provider TTFT.
- **Risk:** MEDIUM (agent reuse must respect per-profile home overrides, model_override per turn, and eviction — mirror `_agent_cache`
  semantics from run.py, or start with the cheaper sub-fixes F3/F4). **Effort:** MEDIUM-HIGH for the cache; the sub-fixes below are LOW.
- **Fix sketch:** per-(session_id, agent_slug, model) agent cache in APIServerAdapter mirroring `GatewayRunner._agent_cache` + its cap/idle
  sweeps; or minimally hoist the reusable singletons (F3, F4, shared provider httpx client keyed by (base_url, api_key)).
- **Gated:** no.

## F2 — `/v1/runs` constructs the agent ON the event loop (blocks the whole gateway)

- **File:** `gateway/platforms/api_server.py:6518`.
- **Evidence:**
  ```python
  async def _run_and_close():
      try:
          self._set_run_status(run_id, "running")
          agent = self._create_agent(          # <-- sync, ~235ms+ (F1), inside an asyncio task
              ...
          )
  ...
  task = asyncio.create_task(_run_and_close())   # :6688
  ```
  Only `_run_sync` (run_conversation) is sent to the executor (`:6601`). The chat-completions path does this correctly — `_create_agent`
  happens inside `_run()` in the executor (`:6234-6250`, dispatched at `:6304`).
- **Why it costs:** F1's entire construction cost — including SSL context builds and live provider HTTP probes with 2s timeouts (F4, worst
  case several seconds) — runs on the event loop, stalling every concurrent SSE stream, health check, and handler.
- **Impact:** HIGH (tail latency for ALL concurrent requests). **Risk:** LOW. **Effort:** LOW — move `_create_agent` into `_run_sync`.
- **Gated:** no.

## F3 — 7 SSL contexts + CA-bundle validation + 5 httpx clients per agent construction

- **File:** `run_agent.py:3704` (`_build_keepalive_http_client`), `agent/agent_runtime_helpers.py:1514` (`create_openai_client`),
  `agent/ssl_guard.py:61-87` (`verify_ca_bundle`), plus auxiliary/probe clients in `agent/model_metadata.py:555` (`httpx.Client` per probe).
- **Evidence:** cProfile above — `21 × load_verify_locations = 0.776s` over 3 constructions (~260ms/agent just parsing the CA bundle 7 times),
  `verify_ca_bundle` another ~87ms/agent re-reading/validating the same bundle.
- **Why it costs:** `ssl.create_default_context().load_verify_locations()` parses the full CA bundle (~150 certs) each call; the bundle is
  process-stable. This is the single largest measured slice of F1 and also fires on the native gateway's agent-cache misses.
- **Impact:** HIGH on per-request latency wherever agents are constructed (~300ms/agent recoverable). **Risk:** LOW (SSLContext is
  documented shareable across connections; httpx accepts `verify=<SSLContext>`). **Effort:** LOW.
- **Fix sketch:** module-level `functools.lru_cache` SSL context keyed on (ca_path, mtime); pass it to every httpx/OpenAI client; cache
  `verify_ca_bundle` result on (path, mtime, size).
- **Gated:** no.

## F4 — Live HTTP probes to the provider inside agent construction (context-length discovery)

- **Files:** `agent/context_compressor.py:883` → `agent/model_metadata.py:1762` (`get_model_context_length`) →
  `model_metadata.py:555-614` (`detect_local_server_type`: up to 4 sequential GETs, `timeout=2.0` each) and `:1436`/`:1234`
  (`_query_local_context_length` / `query_ollama_num_ctx`).
- **Evidence:** cProfile — `get_model_context_length` 344ms cumulative over 3 constructions, firing `detect_local_server_type` **every**
  construction (negative results are not memoized in-process for the custom-endpoint path; only positively discovered values reach the
  persistent cache). In the sandbox each ctor issued real GETs to the configured base_url.
- **Why it costs:** a per-request synchronous network probe to the provider on the serving path (and inside the event loop on `/v1/runs`,
  F2). Worst case (unresponsive host) = 4 × 2s. On prod with the OC-router as base_url this is dead per-request weight whenever cache
  misses; marked **suspected** for the exact prod hit-rate (persistent cache may absorb it after first discovery), **confirmed** in sandbox.
- **Impact:** MEDIUM-HIGH. **Risk:** LOW. **Effort:** LOW.
- **Fix sketch:** process-level TTL cache in `get_model_context_length` keyed `(model, base_url)` that also caches misses/None; skip
  `detect_local_server_type` entirely for non-RFC1918/loopback base_urls.
- **Gated:** no.

## F5 — Sync SQLite + directory scans on the event loop in every chat handler

- **Files/lines (all execute on the loop, no `to_thread`):**
  - `api_server.py:3155` / `:6160→:1434` — `_locate_session` (`:1354-1409`): on any session id not yet persisted (i.e. **every new
    conversation's first turn**) it iterates ALL `agent-profiles/*/` dirs, opens each profile SQLite db and runs `get_session()` against
    each, then the shared db. **Only positive results are cached** (`:1370` docstring: "Positive results are cached") — misses re-scan
    every time.
  - `api_server.py:3166` — `history = db.get_messages_as_conversation(session_id)`: full conversation history (rows + JSON decode + base64
    image payloads) read synchronously on the loop per continued-session request.
  - `api_server.py:2089` — `list_sessions_rich` (recursive-CTE query over the whole sessions table, `hermes_state.py:2657`) on the loop per
    Recents poll.
  - `api_server.py:4563`/`:6431` — `ResponseStore.get()` (`:445-469`) performs `UPDATE ... accessed_at` + `COMMIT` (a WAL write + fsync)
    **on every read**, on the loop. `:3997`/`:4751` — `ResponseStore.put()` `json.dumps` of the FULL conversation history per turn (O(n²)
    serialization over a conversation's life) + INSERT + COUNT + COMMIT, on the loop.
- **Evidence of loop sensitivity (live):** `/health` idle = 3.7ms; during one blocking handler (`/v1/skills`, F6) = **126ms**.
- **Impact:** MEDIUM-HIGH under concurrency (every stall multiplies across all in-flight SSE streams). **Risk:** LOW. **Effort:** LOW-MEDIUM.
- **Fix sketch:** wrap `_locate_session` + history loads + `list_sessions_rich` + ResponseStore ops in `asyncio.to_thread`; add a short-TTL
  negative cache to `_locate_session`; make ResponseStore's LRU `accessed_at` update lazy (in-memory, flushed periodically) so reads stop
  writing.
- **Gated:** no.

## F6 — `/v1/skills` re-walks and re-parses every SKILL.md per request, on the event loop

- **File:** `api_server.py:1888` (`_handle_skills` → `_sort_skills(_find_all_skills(...))`), `tools/skills_tool.py:639` (`_find_all_skills`
  — no cache: rescans `SKILLS_DIR` + all `external_dirs`, reads + frontmatter-parses every SKILL.md).
- **Evidence (measured, 120 synthetic skills + repo-bundled external dirs = 658 skills — same order as prod Maya):**
  ```
  run0: 658 skills in 429.2ms   run1: 259.3ms   run2: 201.9ms
  live: GET /v1/skills = 339ms cold / 194ms warm; /health during it: 126.6ms vs 3.7ms idle
  ```
- **Why it costs:** the web UI slash-menu calls this endpoint; each call blocks the loop 200-430ms (more with the 817-skill security pack in
  scope). The slash-command scanner (`agent/skill_commands.py:418` `get_skill_commands`) already demonstrates the cached pattern.
- **Impact:** HIGH on prod VMs. **Risk:** LOW (staleness bounded by mtime/TTL; `/reload-skills` already exists as explicit invalidation).
  **Effort:** LOW.
- **Fix sketch:** cache `_find_all_skills` result keyed on (dirs tuple, profile scope, max dir mtime) with short TTL; run the scan in
  `asyncio.to_thread`.
- **Gated:** no.

## F7 — One executor dispatch per SSE queue item (chat + responses streaming)

- **File:** `api_server.py:3705` and `:4247`:
  ```python
  delta = await loop.run_in_executor(None, lambda: stream_q.get(timeout=0.5))
  ```
- **Why it costs:** every streamed delta (or 0.5s poll tick) costs a threadpool round-trip, and each active SSE stream pins a default-executor
  worker up to 0.5s at a time. The default executor is **shared with the agent runs themselves** (`:6304`) — max_workers = min(32, cpu+4);
  a burst of concurrent streams + runs can exhaust it, and then queue polling and agent execution starve each other.
- **Evidence:** `/v1/runs` already uses the cheap pattern — `loop.call_soon_threadsafe(q.put_nowait, ...)` into an `asyncio.Queue`
  (`:6498`, consumed at `:2999` with `asyncio.wait_for`). The chat/responses paths use a `queue.Queue` + executor poll instead.
- **Impact:** MEDIUM (per-token overhead + threadpool starvation under load). **Risk:** LOW. **Effort:** LOW-MEDIUM (switch `_on_delta`
  callbacks to `call_soon_threadsafe` + asyncio.Queue; drop the poll loop).
- **Gated:** no.

## F8 — Model-availability probe: up to 16 real completions per 600s window, per distinct model set

- **File:** `api_server.py:7233-7366`. `_probe_model_availability` cache key is `frozenset(models)` (`:7317`), TTL 600s (`:7252`); each miss
  fires one **real** `POST /chat/completions` per model (`max_tokens` up to 64000 requested; generation is tiny but each is a billable
  router call), concurrently.
- **Why it costs:** money/quota rather than latency; distinct client model lists (subsets) each maintain their own probe set, so two UIs
  asking for different lists double the probes. Baseline measured p50 65ms on this endpoint (cache-hit path is fast; misses fan out).
- **Impact:** LOW-MEDIUM (cost, not latency). **Risk:** LOW. **Effort:** LOW.
- **Fix sketch:** cache per-model (not per-set) with a single merged in-flight probe; serve unions from per-model entries.
- **Gated:** no.

## F9 — Core tool-schema payload: ~62KB / 29 tools on every LLM call (invariant #2 quantified)

- **Evidence (measured on the api_server toolset):** `enabled_toolsets = ['browser','code_execution','computer_use','cronjob','delegation',
  'file','http_request','image_gen','lsp','memory','session_search','skills','team','todo','vision','web']` → **29 tools, 61,823 bytes of
  JSON schema** sent with every provider call (`gateway/platforms/api_server.py:1500` via `hermes_cli/tools_config._get_platform_tools`).
- **Why it costs:** invariant #2 — every core tool ships on every API call; 62KB ≈ 15k prompt tokens of schema per call (cache-read priced
  after turn 1, but full price on every conversation start and every cache bust).
- **Impact:** MEDIUM (per-conversation token cost). **Risk:** HIGH if done carelessly — **removing/trimming toolsets or schema fields
  changes agent capability and could break prompt-cache stability if toolsets were swapped mid-conversation (invariant #1). Any change must
  be set-at-spawn only** (the `_apply_agent_def` pattern at `:1535` already respects this).
- **Effort:** MEDIUM. **Fix sketch:** audit schema descriptions for the fattest tools; consider platform-toolset curation in config only.
- **Gated:** YES (capability/contract change).

## Secondary observations (flagged, not fixed)

- `api_server.py:3031` — `except (json.JSONDecodeError, Exception)`: fully swallowing body-parse errors (the tuple's second element makes
  the first redundant).
- `api_server.py:1296-1341` (`_seed_agent_profile_skill_config`) and `:1382-1409` (`_locate_session`) swallow all exceptions at debug level;
  a corrupt profile db degrades silently into the shared-db path.
- `agent/model_metadata.py:571` — provider probes have per-call 2.0s timeouts but up to 4 sequential probes; no overall deadline on the
  construction path.
- `benchmarks/baseline/gateway_boot.log` shows `Primary provider auth failed ... trying fallback` repeated ~28×, suggesting the boot path
  re-resolves a failing provider in a loop (boot area, not re-investigated here).
- `env_loader.py:238` `override=True` on `$HERMES_HOME/.env` (see AUTH) is also a perf-bench footgun: sandboxed benchmarks MUST set
  `HERMES_HOME` on the **gateway process**, not just the client.

## Checked and found clean

- Config reads on the hot path are mtime+size cached (`hermes_cli/config.py:6230` `read_raw_config`, `_RAW_CONFIG_CACHE`) — each call still
  pays a deepcopy, but the sandbox measured `_load_gateway_config` at <0.1ms.
- Native gateway (`gateway/run.py`) message path reuses agents via `_agent_cache` (`run.py:2726`) and offloads blocking work with
  `asyncio.to_thread` (e.g. `:10052`, `:10067`) — the api_server path is the outlier.
- Prompt-cache stability is actively protected: date-only timestamp in the system prompt (`agent/system_prompt.py:487-493`), stored-prompt
  restore for continued sessions (`agent/conversation_loop.py:257`), toolset overrides applied set-at-spawn only (`api_server.py:1531-1537`).
- WebUI slash-command expansion uses the cached scanner (`agent/skill_commands.py:418`), only fires on `/`-prefixed messages.
- `messages` table has a proper `(session_id, timestamp)` index (`hermes_state.py:723`).
- Auth check is constant-time and cheap.
