# Findings: blocking-async (event-loop blocking & concurrency defects on serving paths)

Investigator: read-only perf agent, 2026-07-02.
Repo: `/Users/saksham/Vscode/OpenComputerV2/OpenComputerV2-perf` @ `perf/backend-optimization-20260702` (oc-org/main f602ddb4b).
Method: AST scan for blocking calls inside `async def` across `gateway/`, `gateway/platforms/`, `plugins/platforms/`, `agent/`, `tools/`, `hermes_state.py`; manual trace of the per-message gateway path (`_handle_message` → `_handle_message_with_agent`) and the api_server chat path (`/v1/chat/completions`, `/v1/runs`); micro-benchmarks against a sandbox `HERMES_HOME` (never real user state).

---

## BA-1 (HIGH): Sync SessionDB / session-store I/O runs directly on the event loop in the per-message gateway hot path

**Files:**
- `gateway/run.py:10331` and `:10333` — `self.session_store.load_transcript(...)` (full history read)
- `gateway/run.py:10328` — `_persona_db.get_messages_as_conversation(...)` (specialized-agent chats: same, sync)
- `gateway/run.py:10063` — `self.session_store.get_or_create_session(source)` (does `_save()` → `json.dump` + **`os.fsync`**, `gateway/session.py:1016-1018`)
- `gateway/run.py:11254`, `:11312`, `:11338`, `:11344` — `self.session_store.append_to_transcript(...)` (sync `SessionDB.append_message`)
- `gateway/run.py:10572`, `:10984` — `self.session_store._save()` (fsync on loop)
- `gateway/run.py:11301` — `has_platform_message_id` (sync SELECT)
- Underlying blocker: `hermes_state.py:1057-1107` (`_execute_write`: `threading.Lock` + `BEGIN IMMEDIATE` + **`time.sleep(0.020-0.150)` × up to 15 retries**, sqlite `timeout=1.0` busy-handler per attempt → worst case ≈ 17s), `hermes_state.py:1088-1089` + `1127-1131` (`PRAGMA wal_checkpoint(TRUNCATE)` every 50 writes under the same lock).

**Evidence (all inside `async def _handle_message_with_agent`, run.py:10034-11547, executes on the loop):**
```python
# run.py:10331
history = self.session_store.load_transcript(session_entry.session_id)
# run.py:11254
self.session_store.append_to_transcript(
    session_entry.session_id, {...})
# gateway/session.py:1825-1835 — load_transcript goes straight to the SYNC handle:
return self._db.get_messages_as_conversation(session_id)
# hermes_state.py:1096-1100 — inside _execute_write:
jitter = random.uniform(self._WRITE_RETRY_MIN_S, self._WRITE_RETRY_MAX_S)
time.sleep(jitter)
```
Micro-benchmark (sandbox HERMES_HOME, this Mac — prod Hetzner VMs with ~1GB free RAM will be slower):
```
append_message avg: 1.15 ms  (500 × 2KB appends)
get_messages_as_conversation(500 msgs × 2KB): 4.84 ms/call
get_messages_as_conversation(200 msgs × 50KB): 21.5 ms/call
append_message under 600ms writer contention: blocked 613 ms   ← measured loop stall
```
**Why it costs:** `AsyncSessionDB` (hermes_state.py:5732, offloads via `asyncio.to_thread`) exists and is used for slash-command paths — but the *hot* per-message path uses the raw sync `SessionStore._db` handle. Every inbound message on every platform performs: 1 full-history SELECT+JSON-parse, several transactional writes, and (on new sessions / rebinding) a JSON dump with `fsync` — all on the event loop thread. Under any write contention on `state.db` (CLI process, web_server per-request `SessionDB()`, `AsyncSessionDB` to_thread writes sharing the same `threading.Lock`, the every-50-writes WAL TRUNCATE checkpoint) the loop stalls for hundreds of ms to seconds. While stalled, **every** platform poller, SSE stream, keepalive, and health check in the gateway freezes — this is the cross-user tail-latency mechanism on the multi-tenant VMs (one main gateway serves all profiles).

**Expected impact:** HIGH — gateway p99 message latency and cross-user head-of-line blocking; worst-case multi-second full-gateway freezes under DB contention.
**Risk:** Medium — persistence ordering assumptions (dedupe guard reads-after-write at 11301); moving to executor must preserve per-session ordering (e.g., serialize via the existing per-session claim).
**Effort:** Medium.
**Fix sketch:** In `_handle_message_with_agent`, replace direct `session_store.X(...)` calls with `await asyncio.to_thread(...)` (or route through `AsyncSessionDB`); simplest safe cut: wrap the pre-agent history load and the post-agent transcript-persist block each in a single `to_thread` call so ordering within a message is kept. Keep the sync calls that already run inside `run_sync` executor context (annotated, e.g. run.py:17755) as-is.
**Gated:** false.

---

## BA-2 (HIGH): api_server runs whole agent turns AND per-stream queue polling on the *default* executor — pool exhaustion wedges every `asyncio.to_thread` in the process

**Files:**
- `gateway/platforms/api_server.py:6304` — `/v1/chat/completions` agent turn: `await loop.run_in_executor(None, _ctx.run, _run)`
- `gateway/platforms/api_server.py:6601` — `/v1/runs` agent turn: `await asyncio.get_running_loop().run_in_executor(None, _run_sync)`
- `gateway/platforms/api_server.py:3705` (in `_write_sse_chat_completion`) and `:4247` (in `_write_sse_responses`) — per-stream polling:
```python
delta = await loop.run_in_executor(None, lambda: stream_q.get(timeout=0.5))
```
**Evidence:** All four sites pass `None` = the loop's **default** `ThreadPoolExecutor`, whose size is `min(32, os.cpu_count() + 4)` — on a 2-4 vCPU Hetzner VM that is **6-8 threads total**. One active web chat consumes 2 of them simultaneously: one thread blocked for the *entire multi-minute agent turn* (`_run` does the full sync conversation loop: LLM streaming + tool execution) and one thread near-permanently parked in `stream_q.get(timeout=0.5)` (it re-blocks immediately after each 0.5s timeout). The same default pool is what `asyncio.to_thread` uses process-wide — `AsyncSessionDB` (every gateway DB call), audio transcription (run.py:14337), telegram topic helpers (run.py:9062, 9529, 10051...), cron fire (api_server.py:5857).

**Why it costs:** 3-4 concurrent web-UI chats on a 2-vCPU VM exhaust the default executor. The 4th/5th user's request, *and every gateway DB offload from unrelated Telegram/Slack users*, queue behind multi-minute agent turns → the whole product appears hung while the loop itself is idle. This is a silent concurrency ceiling far below what the hardware supports, and it couples the web serving path to the messaging path through a shared 6-8 thread pool.

**Expected impact:** HIGH — concurrent-user capacity of the web/API path (`/v1/chat/completions` is the frontend's only path); cross-path starvation of all `to_thread` users.
**Risk:** Low — mechanical change, no behavior change.
**Effort:** Low-Medium.
**Fix sketch:** (1) Run agent turns on a dedicated, generously-sized executor (reuse/extend the gateway's `_get_executor()` pattern, run.py:14157). (2) Eliminate the polling thread entirely: have the producer (agent thread) push into an `asyncio.Queue` via `loop.call_soon_threadsafe(q.put_nowait, item)` instead of a `queue.Queue` that consumes an executor thread to await; or at minimum poll with a dedicated 1-thread-per-stream executor.
**Gated:** false.

---

## BA-3 (MEDIUM): Gateway agent executor hard-capped at 10 workers — global ceiling of 10 concurrent agent turns per VM

**File:** `gateway/run.py:14169-14172`
```python
executor = concurrent.futures.ThreadPoolExecutor(
    max_workers=10,
    thread_name_prefix="hermes-gateway",
)
```
**Evidence:** `_run_in_executor_with_context` (run.py:14146-14155) routes every messaging-platform agent turn (`run_sync`, run.py:12660 background tasks, run.py:18199 `_run_agent_inner`) through this single pool. Cron ticks share it too (see run.py:7753 comment). Prod topology (per workspace memory): ONE main gateway on :8642 serves ALL profiles (main + marketing + sales + finance + legal + security ...) on a VM.

**Why it costs:** The 11th concurrent turn — across all platforms, users, and profiles combined — silently queues until a worker frees (turns can run minutes). No log, no backpressure signal. Also interacts with BA-2: web chats *don't* use this pool, so the two paths have inconsistent, uncoordinated ceilings.

**Expected impact:** MEDIUM — concurrent-turn throughput ceiling / queueing latency under multi-user load; invisible today at low tenancy but a hard wall.
**Risk:** Low. **Effort:** Low.
**Fix sketch:** Make `max_workers` config-driven (`gateway.max_concurrent_turns`, default e.g. 32 — threads are cheap, work is I/O-bound), log a warning when all workers are busy and a turn queues, and give cron ticks a small separate pool so scheduled jobs can't starve interactive turns.
**Gated:** false.

---

## BA-4 (MEDIUM): `subprocess.run("gh pr comment", timeout=30)` blocks the event loop inside an async delivery handler

**File:** `gateway/platforms/webhook.py:963-977`, inside `async def _deliver_github_comment`.
```python
result = subprocess.run(
    ["gh", "pr", "comment", str(pr_int), "--repo", repo, "--body", content],
    capture_output=True, text=True, timeout=30,
)
```
**Why it costs:** `gh` does a network round-trip to GitHub; on a slow network or GitHub incident the *entire gateway loop* freezes up to 30s per delivery. This is a per-response delivery path for the webhook platform (every agent reply targeted at a PR).
**Expected impact:** MEDIUM (high when webhook/GitHub delivery is in use, zero otherwise) — full-gateway stall per delivery.
**Risk:** Low. **Effort:** Low.
**Fix sketch:** `proc = await asyncio.create_subprocess_exec("gh", ..., stdout=PIPE, stderr=PIPE)` + `await asyncio.wait_for(proc.communicate(), 30)`; or wrap the whole call in `asyncio.to_thread`.
**Gated:** false.

---

## BA-5 (MEDIUM, secondary flag per brief): 9 fire-and-forget background watcher tasks held only by weak references — can die silently

**Files:** `gateway/run.py:6800, 6808, 6813, 6819, 6828, 6834, 6840, 6854, 6869` (in `async def start`) and `:11126` (per-message, in `_handle_message_with_agent`).
```python
asyncio.create_task(self._session_expiry_watcher())
asyncio.create_task(self._kanban_notifier_watcher())
asyncio.create_task(self._kanban_dispatcher_watcher())
asyncio.create_task(self._platform_reconnect_watcher())
asyncio.create_task(self._handoff_watcher())
asyncio.create_task(self._async_delegation_watcher())
asyncio.create_task(self._scale_to_zero_watcher())
asyncio.create_task(self._drain_control_watcher())
```
**Why it costs:** The event loop keeps only *weak* references to tasks (documented CPython behavior); a task with no strong reference is eligible for GC mid-flight, and an exception escaping the coroutine is reported only as "Task exception was never retrieved" at GC time — no restart, no alert. These watchers are production-critical (handoff pickup, platform reconnection, drain control, session expiry). A dead `_platform_reconnect_watcher` means a flapped Telegram connection never comes back until restart.
**Expected impact:** MEDIUM — reliability (silent feature death), not latency.
**Risk:** Low. **Effort:** Low.
**Fix sketch:** `self._bg_tasks: set[asyncio.Task] = set()`; helper `_spawn(coro, name)` that adds to the set, and a `done_callback` that discards from the set, logs any exception at ERROR, and (for the watcher loops) restarts with backoff.
**Gated:** false.

---

## BA-6 (MEDIUM-LOW): LinkedIn Bolna webhook does sync sqlite connect + DDL + insert on the event loop per webhook

**File:** `plugins/platforms/linkedin/adapter.py:654` (inside `async def _handle_bolna_webhook`); also `:290, :370, :424, :525` inside `async def _startup_catchup` (startup-time, lower priority).
```python
db_path = "/root/.hermes/bolna_call_logs.db"
db = sqlite3.connect(db_path)
db.execute("""CREATE TABLE IF NOT EXISTS call_logs (...)""")
```
**Why it costs:** Per incoming call-completion webhook, the loop performs a fresh sqlite connect, `CREATE TABLE IF NOT EXISTS`, and an insert of transcript-sized payloads — synchronously. Default sqlite busy timeout (5s) applies on contention. Frequency is low (per completed voice call), but each occurrence stalls all platforms. Note also the hardcoded `/root/.hermes` path (breaks off-VM, ignores HERMES_HOME) — a correctness smell adjacent to this finding.
**Expected impact:** LOW-MED — loop stalls on the sales-agent VM (Maya) during call bursts.
**Risk:** Low. **Effort:** Low.
**Fix sketch:** Wrap handler body in `asyncio.to_thread`; keep one persistent connection with the schema created once; derive path from `get_hermes_home()`.
**Gated:** false.

---

## BA-7 (LOW-MED): WeChat (weixin) send session created with ALL timeouts disabled — a hung send blocks that conversation forever

**File:** `gateway/platforms/weixin.py:1292-1293` (inside `async def connect`):
```python
_no_aiohttp_timeout = aiohttp.ClientTimeout(total=None, connect=None, sock_connect=None, sock_read=None)
self._send_session = aiohttp.ClientSession(trust_env=True, connector=_make_ssl_connector(), timeout=_no_aiohttp_timeout)
```
**Why it costs:** All outbound message sends for the platform go through `_send_session`. With every timeout dimension disabled, a black-holed TCP connection (NAT drop, DPI reset-less filtering — a real concern for this platform) leaves the `await session.post(...)` pending indefinitely; the stream consumer awaiting `adapter.send(...)` (gateway/stream_consumer.py:833) then never finishes that reply, and the per-session claim can wedge the conversation until restart. Doesn't block the loop, but it is a missing-timeout defect on a per-message send path.
**Expected impact:** LOW-MED — stuck conversations/leaked tasks on weixin under bad networks.
**Risk:** Low (choose generous values, e.g. `connect=30, sock_read=300`, to not break long polls — note the poll session at :1287 intentionally has default timeout; only the send session is unbounded).
**Effort:** Low.
**Fix sketch:** Give `_send_session` a real `ClientTimeout` (e.g. `total=None, connect=30, sock_connect=30, sock_read=120`), or wrap sends in `asyncio.wait_for`.
**Gated:** false.

---

## BA-8 (LOW): Per-call HTTP client construction on media send/cache paths — connection-pool loss, one TLS handshake per media message

**Files (function → per-call client):**
- `plugins/platforms/discord/adapter.py:2401` (`send_multiple_images`), `:3462` (`send_image`), `:3541` (`send_animation`), `:5612` (`_cache_discord_document`) — fresh `aiohttp.ClientSession` per call
- `gateway/platforms/base.py:751` (`cache_image_from_url`), `:871` (`cache_audio_from_url`) — fresh `httpx.AsyncClient` per call (this is the shared inbound-attachment path for ALL platforms)
- `plugins/platforms/slack/adapter.py:810, 2111, 4007, 4063` — fresh sessions/clients on command-response and file paths
- `plugins/platforms/telegram/adapter.py:5689` — fresh `httpx.AsyncClient` (one-off path)

**Evidence:**
```python
# base.py:751 — runs for every inbound image on every platform
async with httpx.AsyncClient(
    timeout=timeout, follow_redirects=True, limits=platform_httpx_limits(),
) as client:
```
**Why it costs:** Each call pays TCP + TLS handshake (~100-300ms to Discord/Slack/CDN endpoints) and defeats keep-alive; on media-heavy channels this is per-message latency and CPU. Contrast: telegram's main path correctly reuses a 512-connection pool (`adapter.py:2590`), signal/bluebubbles keep `self.client` for life.
**Expected impact:** LOW (medium on media-heavy Discord/Slack channels) — per-media-message latency.
**Risk:** Low — must close shared clients on adapter disconnect. **Effort:** Low-Medium (several sites).
**Fix sketch:** Give `BasePlatformAdapter` a lazily-created shared `httpx.AsyncClient`/`aiohttp.ClientSession` (closed in `disconnect()`), use it in `cache_image_from_url`/`cache_audio_from_url` and the discord/slack media senders.
**Gated:** false.

---

## BA-9 (LOW, config-gated off by default): spend_tracker sync sqlite (5s busy timeout) on the event loop when `spend_limits.enabled`

**Files:** `gateway/run.py:9567-9572` (gate, in async `_handle_message_with_agent` pre-turn), `:11105-11113` (record, post-turn); `gateway/platforms/api_server.py:3506-3515`, `:3773` (SSE paths); underlying `gateway/spend_tracker.py:185`:
```python
conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=5.0)
```
**Why it costs:** When `spend_limits.enabled: true`, every message performs 1-2 sync sqlite transactions on the loop against `spend.db`; on lock contention SQLite's internal busy handler blocks the loop up to 5s. Default config is off, so today's VMs are unaffected — flagged because enabling the feature (a likely SaaS billing step) silently installs a loop-blocker on the hottest path.
**Expected impact:** LOW now / MED if enabled — full-gateway stalls up to 5s.
**Risk:** Low. **Effort:** Low.
**Fix sketch:** Wrap `check_limit`/`record` call sites in `asyncio.to_thread`; drop the connect timeout to ~1s with app-level retry (mirroring hermes_state).
**Gated:** false.

---

## Checked and found clean (no finding)

- **Telegram main send path:** PTB `HTTPXRequest` pool explicitly sized 512 with 8s pool timeout + explicit `httpx.Limits` (`plugins/platforms/telegram/adapter.py:2590-2616`) — well engineered, including pool-timeout drain recovery (`:1695`).
- **AsyncSessionDB design** (`hermes_state.py:5732-5746`): correct to_thread forwarder; the defect is call sites bypassing it (BA-1), not the wrapper.
- **Agent conversation loop `time.sleep` calls** (`agent/conversation_loop.py:1508, 2973, 3224, 3429, 3932`; `agent/tool_executor.py:1520`): all in *sync* code that runs inside executor threads (gateway `run_sync` / api_server `_run`) — they block a worker thread, not the loop. Correct as designed.
- **Model availability probe** (`api_server.py:7353`): session created without timeout but every request carries `aiohttp.ClientTimeout(total=20)` (`:7286`) and results are cached — acceptable.
- **`_load_gateway_config()` per message** (`run.py:2148`): mtime-keyed raw-yaml cache — a stat per call, fine.
- **Construction-time `maybe_auto_prune_and_vacuum`** (`run.py:2832`): sync on purpose, before the loop serves traffic, annotated.
- **whatsapp/photon `subprocess` in async `connect`** (`plugins/platforms/whatsapp/adapter.py:545,641`; `photon/adapter.py:858,879`): startup/connect-time only, bounded; not a serving-path issue.
- **`start_gateway` `time.sleep(0.5/0.25)`** (`run.py:19105,19129`): only on `--replace` takeover before serving begins; harmless.
- **asyncio locks across network awaits:** the few `async with ...lock` sites (slack socket reconnect `:545`, telegram forum `:6777`, discord voice `:2726`) guard genuinely-exclusive reconnect/join operations; no hot-path lock held across per-message network calls found.
- **stream_consumer 50ms poll** (`gateway/stream_consumer.py:764`): a design choice (20 wakeups/s per active streamed reply), not a blocker; negligible at current tenancy.
