# Startup / Boot findings — hermes-agent gateway

Area: **startup-boot**. Repo: `OpenComputerV2-perf` @ `perf/backend-optimization-20260702`.
All timings measured on this machine with `.venv/bin/python`, `HERMES_HOME` pointed at a
throwaway dir under the scratchpad (no real user state touched).

## Boot accounting (answering "what runs between process start and ready?")

- `import gateway.run` = **216ms** (importtime cumulative). It does **not** import
  `model_tools`/`run_agent` (grep: 0 hits) — confirmed the 540ms `run_agent` import is
  **lazy on the first user message**, not boot.
- Readiness (`/health` on `api_server`) is reached only after `start_gateway()` runs a long
  **serial** pre-`runner.start()` sequence. Measured critical-path steps (each includes its
  first-import cost, HERMES_HOME=empty scratch):
  - `sync_skills(quiet=True)` — **1260ms first boot / ~550-600ms warm** (see F2)
  - `discover_mcp_tools()` (no servers configured) — **292ms**, `await`ed before start (F4)
  - `hermes_cli.config.load_config` — **123ms**
  - `discover_plugins()` — **252ms first, 0ms cached** (idempotent; the double call
    from `model_tools` + `start()` is NOT a cost — verified)
  - `security_advisories.detect_compromised` — **48ms**
- The warm boot log's ~50 repeated `Primary provider auth failed … trying fallback`
  WARNINGs are **per warmup-request** (bench sends N `/health`+chat probes), **not boot**.
  `resolve_runtime_provider()` on an unconfigured home raises `AuthError` **instantly with
  no network call** (measured) — so the provider-auth probe is NOT a boot network wait when
  unconfigured. (When a provider *is* configured the resolver may touch the network, but
  that is the per-request hot path owned by the api-hotpath sibling.)

---

## F1 [HIGH] Tool discovery ast-double-parses 100 files to skip 61 — 531ms first-message latency

**Files:** `model_tools.py:188` (`discover_builtin_tools()` at module scope);
`tools/registry.py:42-74` (`_module_registers_tools` + `discover_builtin_tools`).

**Evidence (measured):**
```
import model_tools total: 530.9 ms        # == the 540ms run_agent baseline
ast-scan of 100 tool files (read+parse): 229.0 ms / 223.0 ms   # the filter alone
100 candidate files, 61 skipped by filter   # 61 helper modules parsed only to be discarded
```
`_module_registers_tools` (`tools/registry.py:48-54`) does
`source = module_path.read_text(...); tree = ast.parse(source, ...)` for **every** `.py`
in `tools/` (100 files, 3.4 MB total) on every process start — purely to decide whether to
`importlib.import_module()` it. The 39 that pass are then imported, which **re-parses/compiles
them again**. The ~225ms ast-scan IS the 293ms module self-time that dominates the
`run_agent` importtime log (`benchmarks/baseline/importtime_run_agent.log`:
`293448 | 488942 | model_tools`).

**Mechanism:** double-parse (ast.parse in filter, then compile on import) + parsing 61 files
that are never imported. No caching keyed on file mtime, so it repeats every boot / first
message and every fresh CLI invocation.

**Impact:** HIGH. ~531ms added to the **first user message** on the gateway (lazy import) and
to **every** `oc`/CLI cold start (which imports `model_tools` eagerly). Reducible by ~95ms
(substring prefilter) up to ~225ms (mtime-cached manifest).

**Fix sketch (behavior-preserving, not gated):**
- Cheap win: prefilter with a substring test before `ast.parse` — only parse files whose
  text contains `"registry.register("`. Measured: **130ms vs 225ms** (saves ~95ms), same
  result set (39 matched).
- Bigger win: cache the resolved module-name list in a manifest keyed by a cheap
  dir-signature (per-file `(name, st_mtime_ns, st_size)`); skip the whole ast-scan when the
  signature is unchanged. Saves ~200ms+. Invalidate on signature change so tool authors see
  no behavior difference.

**Risk:** low. **Effort:** low-med. **Gated:** no.

---

## F2 [HIGH] `sync_skills()` on the critical boot path re-hashes every skill byte, twice, every boot

**Files:** `gateway/run.py:19184-19189` (`sync_skills(quiet=True)` runs **before**
`runner.start()` at 19444, so it blocks readiness); `tools/skills_sync.py:539`
(`bundled_hash = _dir_hash(skill_src)` unconditional per skill), `:622`
(`user_hash = _dir_hash(dest)`); `tools/skills_sync.py:232-243` (`_dir_hash`).

**Evidence (measured, empty scratch home = only bundled skills):**
```
sync_skills 1st (provision): 1260.7 ms
sync_skills 2nd (warm/skip):  547.6 ms
sync_skills 3rd (warm/skip):  613.5 ms
```
`_dir_hash` (`skills_sync.py:236-240`):
```python
for fpath in sorted(directory.rglob("*")):
    if fpath.is_file():
        ...
        hasher.update(fpath.read_bytes())
```
Even when **nothing changed**, sync reads every byte of every file of every bundled skill
(source) plus every already-installed skill (dest) and md5s it — ~550ms warm here, and it
**scales with skill count/size**: prod Maya ships 117 skills (baseline `vm-observations.md`),
so this is plausibly 1-3s of pure boot latency there, on VMs with ~1GB free RAM and slower
disk.

**Mechanism:** no mtime/size short-circuit — change detection is content-hash only, so the
"skips unchanged" fast path still fully reads+hashes the entire skill tree twice per boot.
Runs synchronously on the boot critical path before any platform binds.

**Impact:** HIGH (largest single reducible warm-boot cost; grows with installed skills).
Metric: boot-to-ready reduced by ~0.5s (this machine) to multiple seconds on skill-heavy VMs.

**Fix sketch (behavior-preserving, not gated):** short-circuit `_dir_hash` per directory with
a cached `(max st_mtime_ns, file_count, total_size)` signature stored alongside the manifest;
only fall through to the full byte-hash when the signature differs. Bundled skills change only
on `oc update`, so the cache hits on virtually every boot. Same copy/update decisions, no
user-visible log change. (Alternative, **gated**: skip `sync_skills` on gateway boot entirely
and rely on `oc update`/CLI to seed — changes when seeding happens.)

**Risk:** low. **Effort:** med. **Gated:** no (cache); the "skip on boot" variant is gated.

---

## F3 [MED] httpx + OpenAI-SDK chain eager-imported at gateway boot for a `/usage`-only feature

**File:** `gateway/run.py:49-55` — `from agent.account_usage import fetch_account_usage, …`
at module top; `agent/account_usage.py:9` `import httpx` (used only inside `httpx.Client(...)`
request functions at lines 451/505/564).

**Evidence:** `benchmarks/baseline/importtime_gateway_run.log`:
```
1697 | 74963 | agent.account_usage      # 75ms cumulative
 441 | 68089 |   httpx                   # httpx alone = 68ms
```
The code comment at `gateway/run.py:49-54` itself admits: *"account_usage imports the OpenAI
SDK chain (~230 ms). Only needed by /usage … we still import it at module top … to preserve
the established test-patch surface."*

**Mechanism:** an import needed only when a user runs the `/usage` command is paid eagerly on
every boot, pulling httpx + the OpenAI SDK into the import graph.

**Impact:** MED. ~68-75ms off boot-to-ready (and off every CLI start that imports gateway.run).
Also trims RSS on the RAM-tight prod VMs.

**Fix sketch:** move the import into the `/usage` handler; keep a module-level
`fetch_account_usage = None` (or a `__getattr__` lazy attribute on the module) so the existing
`tests/gateway/test_usage_command.py` patch target still resolves. **Gated** because it touches
a surface an existing test patches — verify the patch still binds.

**Risk:** low-med (test-patch surface). **Effort:** low. **Gated:** yes.

---

## F4 [MED] MCP discovery is `await`ed *before* `runner.start()` — serializes boot instead of overlapping

**File:** `gateway/run.py:19436-19444` — `await _loop.run_in_executor(None, discover_mcp_tools)`
immediately followed by `success = await runner.start()`.

**Evidence (measured, no MCP servers configured):**
```
discover_mcp_tools (empty home): 292.8 ms
```
Running it in an executor keeps the loop responsive, but the code `await`s it to completion
**before** starting `runner.start()`, so the 292ms (empty home; up to the internal
`future.result(timeout=120)` cap when a configured MCP server is slow/unreachable — see the
comment at `model_tools.py:190-201`) lands entirely on the boot-to-ready critical path.

**Mechanism:** needless serialization. `discover_mcp_tools` populates the MCP tool registry,
which is only consumed once an agent turn is built (first message) — not required for platform
adapters / `api_server` to bind and answer `/health`.

**Impact:** MED (empty home ~0.3s; on a host with a slow MCP server, boot-to-ready is hostage
to that server up to 120s).

**Fix sketch:** launch discovery as a background task
(`asyncio.create_task` / `run_in_executor` without awaiting) and let `runner.start()` proceed
concurrently; or move it to run *after* adapters bind. Guard first-message agent-build to
`await` the discovery task if it hasn't finished, so no tool is missed. Preserves readiness
semantics and the existing log line.

**Risk:** med (ordering: a first message arriving before discovery completes must still see MCP
tools — needs the join guard). **Effort:** med. **Gated:** no.

---

## Notes / non-findings (to avoid re-investigation)

- `discover_plugins()` is idempotent (0ms on 2nd call) — the two call sites
  (`model_tools.py:206`, `gateway/run.py:6378`) are **not** a double-cost.
- `hermes_cli.config.load_config` (~123ms) and any repeated config parsing is owned by the
  **state-io** sibling (config re-parse) — not re-reported here.
- The `Primary provider auth failed … trying fallback` log storm is per warmup-request, owned
  by **api-hotpath** — not a boot cost.
