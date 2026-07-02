# Findings: state-io (state, filesystem, DB efficiency on per-message / per-session paths)

Investigator: read-only perf agent, branch `perf/backend-optimization-20260702` @ f602ddb4b.
All measurements on this machine with sandbox `HERMES_HOME` (empty user state), venv python 3.13,
warm process unless stated. Bench scripts: scratchpad `bench_state_io.py`, `bench_agent_init.py`,
`bench_sp_profile.py`, `bench_agent_profile.py`, `bench_skill_parse.py`.

Summary of what was checked and found CLEAN (evidence at bottom): WAL is enabled with a careful
fallback; message history is append-only rows in sqlite (no whole-blob rewrite per message); the
optional JSON session snapshot writer is default-OFF; `config.yaml` / profile YAML / `.env` are all
mtime+size cached; `messages` has the right indexes; the system prompt is persisted per session and
reused **verbatim** on continuing turns (prompt-cache invariant intact); per-request `SessionDB()`
open on the local dashboard is only ~3.5ms.

---

## F1. api_server builds a fresh `AIAgent` per HTTP turn — ~144ms warm CPU, 110ms of it re-loading the SSL CA bundle 6 times

**Files:**
- `gateway/platforms/api_server.py:6234` (`_run_agent_impl._run` → `self._create_agent(...)` on every turn)
- `gateway/platforms/api_server.py:1443-1572` (`_create_agent` → `AIAgent(...)`)
- `run_agent.py:382` / `agent/agent_init.py:166` (init path)

**Evidence** (cProfile of a *warm* `AIAgent()` construction, `bench_agent_profile.py`):

```
58033 function calls in 0.144 seconds
  6  0.110  {method 'load_verify_locations' of '_ssl._SSLContext'}   <- 6 SSL contexts / CA loads
  5  0.093  httpx/_config.py:23(create_ssl_context)
  1  0.060  agent/context_compressor.py:883(__init__)
  1  0.059  agent/model_metadata.py:1762(get_model_context_length)
  2  0.040  agent/model_metadata.py:555(detect_local_server_type)    <- live HTTP probes of base_url
  5  0.021  hermes_cli/config.py:6268(load_config)                   <- deepcopy variant, 5x per init
```
Cold (first in process): 1171ms. Subsequent: 147-193ms per construction (`bench_agent_init.py`).

The native chat gateway caches agents per session (`gateway/run.py:2726 self._agent_cache`), but the
API server — the path the central frontend (beta.tryopencomputer.com → VM :8642) uses for every web
chat turn — constructs and discards a full `AIAgent` per request.

**Why it costs:** every web-UI turn pays ~150ms of pure CPU before the first token, dominated by
6 independent `ssl.create_default_context()` calls (httpx keepalive client, openai client, aux
clients) each re-reading and re-parsing the CA bundle. `get_model_context_length` additionally
issues up to 4 live HTTP GETs (2s timeout each) against `base_url` when the probe result is not
cacheable (probes that fail are not negative-cached, so they re-run per agent) —
`agent/model_metadata.py:555-614, 1436, 1234, 1339`.

**Expected impact:** HIGH — per-turn TTFT on the API/web path (−110ms guaranteed from SSL alone;
more when endpoint probes re-fire).
**Risk:** low (SSL-context share) to medium (agent cache).
**Effort:** low for the SSL context (module-level `ssl.SSLContext` passed as `verify=` to httpx and
`http_client=` to openai); medium for negative-caching the model-metadata probes; high for a
per-session agent cache in api_server (mirroring `gateway/run.py`).
**Fix sketch:**
1. Create one module-level `ssl.SSLContext` (guarded by `ssl_guard`) and pass it to every
   httpx/openai client built in `run_agent.py:3704/_build_keepalive_http_client`,
   `_create_openai_client`, and `agent/auxiliary_client.py`. This alone removes ~110ms/turn.
2. In `model_metadata`, cache probe *failures* per (base_url, model) with a TTL so a fresh agent
   doesn't re-probe a non-local endpoint every turn.
3. (Larger) per-session agent reuse in api_server keyed like `_locate_session`'s cache.
**Gated:** false (no API contract change; no deletion).

---

## F2. Skills-index rebuild: 8-entry LRU + full tree re-stat on snapshot *hit* + full YAML re-parse of external dirs + fsync'd `.usage.json` rewrite per miss

**Files:**
- `agent/prompt_builder.py:1311` — `_SKILLS_PROMPT_CACHE_MAX = 8`
- `agent/prompt_builder.py:1358` — `if snapshot.get("manifest") != _build_skills_manifest(skills_dir)` (snapshot **hit** still walks + stats every SKILL.md/DESCRIPTION.md)
- `agent/prompt_builder.py:1645-1698` — external dirs: "no snapshot caching — they're read-only and typically small" → full read + YAML frontmatter parse per file per LRU miss
- `agent/prompt_builder.py:1786-1793` + `tools/skill_usage.py:639,536` — `record_offered` = full `.usage.json` read-modify-rewrite + `os.fsync` per miss

**Evidence** (measured, `bench_skill_parse.py` / `bench_sp_profile.py`):

```
_parse_skill_file x540 (repo skills/):   707ms (1.31ms/file)     <- cold local scan
_build_skills_manifest (557 entries):    137ms                    <- paid on EVERY snapshot validation
external-dir scale: _parse_skill_file x871 (vendor cyber pack size): 1449ms
cProfile of one cache-miss build: build_skills_system_prompt 350ms total,
  _load_skills_snapshot 246ms (1620 posix.scandir), record_offered/save_usage 93ms (json.dump+fsync)
```

Prod context: Maya runs 117 top-level skills / 130MB skills tree and 6+ profiles; the `security`
profile binds 817 external cyber skills via `external_dirs` (memory:
project_security_cybersecurity_profile). Cache keys include skills_dir, external dirs, toolsets,
platform, disabled set, and profile scope (`prompt_builder.py:1546-1555`) — with 6 profiles × N
platforms the key space exceeds 8, so the LRU cycles ("suspected" for exact prod miss rate; the
key-space arithmetic is from code).

**Mitigating fact (verified):** continuing sessions reuse the *stored* system prompt from
`sessions.system_prompt` and never call `build_skills_system_prompt`
(`agent/conversation_loop.py:284-336`). So this cost lands on **every new session/chat creation**
(and post-compression rebuilds), not every turn. Prompt-cache invariant is respected.

**Why it costs:** first turn of each new chat on an LRU-evicted profile pays: full-tree stat walk
(137-246ms) + full external-dir YAML parse (~1.45s for the security profile) + a full fsync'd
rewrite of `.usage.json` (grows with skill count; 93ms at ~560 records). On a 1GB-RAM VM this also
churns page cache.

**Expected impact:** HIGH on new-chat latency for profile-bound agents (security ≈ +1.5-2s);
MEDIUM elsewhere.
**Risk:** low. **Effort:** low-medium.
**Fix sketch:**
1. Raise `_SKILLS_PROMPT_CACHE_MAX` to 64 (entries are strings, ~10-50KB each — trivial RSS).
2. Extend the disk snapshot to cover external dirs (same manifest scheme, keyed per dir).
3. Skip manifest re-validation within a short TTL (e.g. 5s) or validate against the top-level dir
   mtimes only, keeping the full walk for the TTL-expired path.
4. Make `record_offered` async/debounced (e.g. once per N minutes per key) — it is telemetry.
**Gated:** false.

---

## F3. Full transcript reloaded from sqlite and re-shaped on EVERY incoming message — even when a cached agent already holds it in memory

**Files:**
- `gateway/run.py:10326-10333` — per-message: `history = self.session_store.load_transcript(...)` / `_persona_db.get_messages_as_conversation(...)`
- `gateway/session.py:1825-1838` — `load_transcript` → `get_messages_as_conversation`
- `hermes_state.py:3645-3712` — full-table read, JSON decode per row, `sanitize_context()` regex over every user/assistant message (`agent/memory_manager.py:163-168` — 3 regex passes)
- `gateway/run.py:10346-10350` — hygiene estimator: "Rough char-based estimate (str(msg)//4)" → `str()` of every message, every turn
- `gateway/run.py:881-900` — the cached agent's live `_session_messages` is used only as a *fallback* (longer-wins), the DB reload always happens first
- `gateway/platforms/api_server.py:2820, 2940` — same full reload per web turn (`_conversation_history_for_session`)

**Evidence** (measured, `bench_state_io.py`, 400 messages × 2KB):

```
get_messages_as_conversation (400 msgs, ~2KB each): p50 4.83ms min 3.39ms
estimate_messages_tokens_rough (400 msgs): p50 2.975ms
```

Both are O(total transcript bytes) *per incoming message*. Long-lived gateway sessions are capped
at 5000 messages (`_hyg_hard_msg_limit`, run.py:10367); a multi-MB transcript puts this at tens of
ms of decode + regex + str() per message, plus the allocation/GC churn of rebuilding the whole
list-of-dicts each turn — on VMs with ~1GB free RAM.

**Why it costs:** per-message latency and GC pressure grow linearly with session length; the work
is redundant whenever the cached agent (native gateway) already holds the identical live list.

**Expected impact:** MEDIUM — per-message latency on long sessions (10-50ms+), allocation churn.
**Risk:** medium (history correctness is subtle — the reload exists to defend against FTS write
corruption #50502 and cross-process writes).
**Effort:** medium.
**Fix sketch:** cache the decoded conversation per session keyed on `(session_id, MAX(messages.id))`
— one cheap `SELECT MAX(id)` decides reload vs reuse; or invert the current fallback so a cached
agent whose flush counter matches the DB row count skips the reload. Keep the corruption guard by
falling back to full reload on any counter mismatch. Move the hygiene token estimate onto
`session_entry.last_prompt_tokens` (already preferred; only compute the rough estimate when absent,
and cache it per (session, msg count)).
**Gated:** false.

---

## F4. Every persisted message is its own fsync'd transaction; `update_token_counts` is TWO transactions per LLM call; `synchronous` left at FULL

**Files:**
- `hermes_state.py:3051-3157` — `append_message` → one `_execute_write` (BEGIN IMMEDIATE + COMMIT) per message
- `agent/tool_executor.py:74-88, 307, 832, 877, 1481, 1512` + `agent/conversation_loop.py:4433` — incremental flush per tool call/result (correct for crash-safety, so commit count ≈ message count per turn)
- `hermes_state.py:2121` — `update_token_counts` first calls `self._insert_session_row(...)` (its own `_execute_write` txn) then the UPDATE in a second `_execute_write` (`hermes_state.py:2183-2185`) → 2 write transactions per LLM call
- `hermes_state.py:865-866` — connection setup applies WAL + `foreign_keys` but never sets `PRAGMA synchronous`

**Evidence** (measured):

```
synchronous pragma: 2 (0=OFF 1=NORMAL 2=FULL 3=EXTRA)   <- SQLite default FULL confirmed
journal_mode: wal
append_message x200 (2KB each): per-msg 2.174ms   (macOS SSD; fsync is cheap here)
```

On the Hetzner VMs (ext4, real barriers) each COMMIT at `synchronous=FULL` is an fsync of the WAL —
typically 1-5ms+ under load. A tool-heavy turn (30 tool calls → ~60 messages) plus per-call
`update_token_counts` (×2 txns) can issue >100 fsyncs per turn, serialized under `self._lock`,
contending with every other profile/process sharing the disk.

**Why it costs:** commit-rate × fsync latency on the per-message hot path; also amplifies WAL lock
contention that the jitter-retry machinery exists to mitigate.

**Expected impact:** MEDIUM on VM per-turn latency and disk wear; LOW on macOS dev.
**Risk:** low-medium — `WAL + synchronous=NORMAL` is documented corruption-safe (consistency
preserved; a power loss may lose the last commits). The codebase already deliberately hardens
kanban to FULL (`kanban_db.py:1760-1762`) — that reasoning is about multi-process dispatch bus;
state.db message appends are a different durability trade.
**Effort:** low.
**Fix sketch:** set `PRAGMA synchronous=NORMAL` on the state.db connection when journal mode is WAL
(keep FULL on the DELETE fallback path); fold `_insert_session_row` (INSERT OR IGNORE) into the same
transaction as the token UPDATE inside one `_do`; optionally add `append_messages(batch)` used by
`_flush_messages_to_session_db` when >1 new message is pending (final flush, concurrent tools).
**Gated:** false (recommend flagging the durability trade in the PR description).

---

## F5. Kanban notifier polls every 5s forever — new sqlite connection per board per tick, and creates `kanban.db` even for installs that never use kanban

**Files:**
- `gateway/kanban_watchers.py:113` — `_kanban_notifier_watcher(self, interval: float = 5.0)`; enabled by default (`kanban_cfg.get("dispatch_in_gateway", True)`, line 151)
- `gateway/kanban_watchers.py:211-233` — every tick: `_kb.list_boards(...)` (fs scan) then `conn = _kb.connect(board=slug)` per board
- `hermes_cli/kanban_db.py:1720-1736` — even the post-init fast path opens a **fresh** sqlite connection + WAL probe + 5 PRAGMAs per call
- `hermes_cli/kanban_db.py:1704-1708` — `connect()` does `path.parent.mkdir` and `sqlite3.connect` (creates the DB file); `list_boards` (line 743-758) always includes the default board, so the first tick materialises `~/.hermes/kanban.db` on every install
- `gateway/kanban_watchers.py:643, 719` — dispatcher watcher adds a 60s tick with per-board connect + `.dispatch.lock` flock churn

**Evidence:** code above; the connect-per-tick is even acknowledged in-line ("`connect()` runs the
schema + idempotent migration on first open per process", line 235-246) — the migration is cached
but the connection, WAL pragma probe, `PRAGMA synchronous/…` × 5, `path.resolve()`, and
`list_notify_subs` SELECT are not.

**Why it costs:** ~17k sqlite opens/day/board of pure background churn on 1GB-RAM prod VMs
(Maya/LMI/Sameeksha), competing for the same disks the per-message fsyncs (F4) use, for a feature
that is idle on these deployments. The 5s tick also holds `asyncio.to_thread` workers.

**Expected impact:** LOW-MEDIUM (background CPU/IO, RSS churn on constrained VMs; no user-facing latency).
**Risk:** low. **Effort:** low.
**Fix sketch:** short-circuit the tick before any connect when (a) no adapter is connected (already
done), or (b) the board DB file does not exist (`stat`, don't create), or (c) a cached "0
subscriptions" flag from the previous tick is set and the DB mtime is unchanged. Keep one persistent
read connection per board in the watcher instead of connect/close per tick. Back off to 30-60s when
idle N consecutive ticks.
**Gated:** false.

---

## F6. `load_config()` (deepcopy variant) still used on per-turn paths — 5 calls per agent construction

**Files:**
- `hermes_cli/config.py:6268-6305` — `load_config()` deepcopies on every cache hit (~265µs/call per its own docstring, half of it deepcopy); `load_config_readonly()` exists for read-only callers
- Warm `AIAgent()` profile shows `5 × load_config` = 21ms per construction (includes ensure_hermes_home fs checks); ~50 `load_config()` call sites in `run_agent.py` + `agent/*` and 18 in `gateway/*`

**Evidence:** cProfile row from F1:
`5  0.021  hermes_cli/config.py:6268(load_config)` per agent init; docstring at
`config.py:6295-6299` documents the ~135µs deepcopy overhead and names the agent loop calling
"~20-50x per conversation".

**Why it costs:** repeated deepcopy of the whole config dict (larger on prod configs with many
profiles/providers) on paths that only read; GC pressure.

**Expected impact:** LOW (ms-scale per turn). **Risk:** low but requires auditing each call site
for mutation (a mutating caller switched to readonly corrupts the shared cache — the docstring's
own warning). **Effort:** medium (audit ~68 call sites).
**Fix sketch:** sweep hot-path read-only callers (agent init, gateway per-message config reads) to
`load_config_readonly()`; optionally return a `MappingProxyType`-wrapped structure in a new helper
to make misuse loud.
**Gated:** false.

---

## Checked and clean (no finding)

| Question | Answer | Evidence |
|---|---|---|
| History rewritten as whole blob per message? | **No** — append-only rows via `append_message`; `replace_messages` only on /retry//compress | `hermes_state.py:3051, 3240`; `run_agent.py:1674` |
| Per-session JSON file rewritten per message? | **Default off** (`sessions.write_json_snapshots`, default False) | `run_agent.py:2406-2421` |
| WAL enabled? busy_timeout? | WAL with NFS-safe fallback; state.db uses 1s timeout + app-level jitter retry (15×, 20-150ms); kanban sets explicit `busy_timeout` PRAGMA | `hermes_state.py:281-331, 804-817, 1057-1107`; `kanban_db.py:1315-1327` |
| Missing indexes on hot queries? | No — `idx_messages_session(session_id,timestamp)`, partial `idx_messages_session_active`, `idx_sessions_*`, unique title index all present | `hermes_state.py:719-736, 1272` |
| Connection-per-op churn on state.db? | No — one persistent connection per `SessionDB`; gateway/api_server cache one `SessionDB` per profile slug | `hermes_state.py:852`; `api_server.py:1185-1197, 1222-1241`; `gateway/run.py:2802-2817` |
| config.yaml / profile YAML / .env re-parsed per request? | No — all mtime+size keyed caches | `config.py:229-233, 6238-6264, 6448-6525, 6748-6816`; `agent/skill_utils.py:528-560, 611-646` |
| System prompt rebuilt mid-conversation (invariant 1)? | No — stored `sessions.system_prompt` reused verbatim on continuing turns; date line is day-precision | `agent/conversation_loop.py:284-336`; `agent/system_prompt.py:485-493` |
| Local dashboard per-request `SessionDB()` | Only ~3.5ms/open incl. schema reconcile — acceptable | measured (`bench` above); `hermes_cli/web_server.py:2195` |
| `_locate_session` profile-db scan per request | Positive results cached; scan only on unknown ids | `api_server.py:1372-1406` |
| `get_environment_probe_line` 731ms of subprocesses in prompt build | Module-cached per process — first-conversation-only cost | cProfile (`bench_sp_profile.py`); warm rebuild 20.7ms |
