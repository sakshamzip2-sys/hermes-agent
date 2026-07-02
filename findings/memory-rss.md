# memory-rss — Resident memory of the gateway/agent server process

Area objective: explain the ~147.6 MB empty-home RSS and find reductions. Two prod VMs
have only ~1 GB free; every 10 MB matters.

## Method

All numbers are macOS `resource.getrusage(RUSAGE_SELF).ru_maxrss` (bytes), measured with
`.venv/bin/python`, `HERMES_HOME` pointed at a throwaway sandbox dir, each import in a
fresh subprocess. `ru_maxrss` is a high-water mark and undercounts shared pages, so the
per-module deltas are conservative lower bounds on real RSS. Import-time is a proxy;
these are direct RSS measurements.

### Isolated import RSS (fresh interpreter each row)

| import | RSS | delta over base |
|---|---|---|
| bare python (base) | 12.8 MB | — |
| `yaml` | 14.2 MB | +1.4 |
| `pydantic` | 18.3 MB | +5.5 |
| `pygments.lexers` | 18.7 MB | +5.9 |
| `rich.console` | 23.0 MB | +10.2 |
| `prompt_toolkit` | 33.3 MB | +20.5 (CLI only — NOT in server) |
| `aiohttp` | 44.4 MB | +31.6 |
| `httpx` | 50.0 MB | +37.2 |
| `openai` | 64.8 MB | +52.0 (lazy — see F3) |

### Cumulative realistic server chain (one interpreter)

```
base                       13.1 MB
+ import gateway.run       54.7 MB   (+41.6 — httpx→rich+pygments, yaml, account_usage)
+ gateway.platforms.api_server 68.3 MB (+13.6 — aiohttp)
+ agent.anthropic_adapter  68.3 MB
+ agent.conversation_loop  80.6 MB   (+12.3)
modules resident: rich=True pygments=True aiohttp=True openai=False numpy=False pandas=False
total sys.modules: 739
```

Import-only reaches ~80 MB; the remaining ~67 MB to the 147.6 MB empty-home figure is
runtime object instantiation at boot (agent build, config parse, session db, provider
client init) — consistent with the baseline note "imports cost only ~0.2s; most boot
time is runtime init".

Positive findings (already good, do NOT regress):
- All 23 messaging platform adapters load lazily. `gateway/platforms/__init__.py` uses
  PEP 562 `__getattr__`; `_create_adapter` in `gateway/run.py:8102+` imports each adapter
  module only inside its `if platform == Platform.X:` branch. Unconfigured platforms cost
  nothing. (An older eager import of qqbot/yuanbao was already removed — see the comment
  at `gateway/platforms/__init__.py:13`.)
- `openai` (52 MB) and `agent/model_metadata.py` disk cache are both lazy; neither is in
  the server import chain (`openai=False` above).
- `prompt_toolkit` (20 MB) is NOT pulled into the gateway server (`import gateway.run`
  → prompt_toolkit=False); it stays in the interactive CLI only.
- `agent/auxiliary_client.py:4890` `_client_cache` is bounded (`_CLIENT_CACHE_MAX_SIZE=64`,
  evict-oldest + close on replace). Not a leak.

---

## F1 — httpx eagerly imports its CLI `_main`, dragging rich+pygments+click into the headless server (~15–40 MB)

`httpx/__init__.py:15`
```python
try:
    from ._main import main
except ImportError:  # pragma: no cover
    def main() -> None: ...
```
`httpx._main` is the `httpx` shell command's implementation; it imports `rich` and
`pygments` (and `click`). Because `agent/account_usage.py` (imported at the top of
`gateway/run.py:55`) and the agent's HTTP layer both import `httpx`, **every** gateway
process pays for the httpx CLI even though a headless server never renders a rich console
or highlights source.

Evidence:
```
$ python -c "import httpx,sys; print('rich' in sys.modules, 'pygments' in sys.modules, 'httpx._main' in sys.modules, 'click' in sys.modules)"
True True True True
```
Nothing in our server-boot modules imports rich directly (`grep -l '^from rich' gateway/run.py
agent/conversation_loop.py agent/anthropic_adapter.py agent/account_usage.py` → no hits),
and `click` is imported nowhere in `agent/ gateway/ hermes_cli/`. So rich+pygments+click in
the server are 100% httpx-CLI dead weight.

**Verified fix** — inject a stub `httpx._main` into `sys.modules` before httpx is first
imported (in `hermes_bootstrap`, which `gateway/run.py:19` already loads first):
```python
import sys, types
_stub = types.ModuleType("httpx._main"); _stub.main = lambda *a, **k: None
sys.modules.setdefault("httpx._main", _stub)
```
Measured effect (`import gateway.run`):
```
without stub:  54.7 MB   rich=True  pygments=True
with stub:     47.9 MB   rich=False pygments=False   (-6.8 MB maxrss)
```
The 6.8 MB is the high-water-mark delta; isolated, rich.console+pygments.lexers are
+16 MB of unique allocation. Real steady-state RSS savings land between the two.

- Expected impact: **high** (single largest avoidable import-resident cost in the server;
  ~7–16 MB, and it's on every process). Metric: server RSS, `-6.8 MB` measured (maxrss).
- Risk: low. Nobody uses `python -m httpx` / `httpx.main` in this repo. `setdefault` keeps
  it override-safe.
- Effort: low (~4 lines in hermes_bootstrap).
- Gated: **no** (our code only, no dependency removal, no API contract change).

## F2 — Two full async HTTP client stacks resident simultaneously: httpx (~37 MB) + aiohttp (~32 MB)

The agent's model/provider layer uses `httpx`; `gateway/platforms/api_server.py` and other
platform adapters use `aiohttp`. Both are imported at gateway boot (combined-chain test
above shows `aiohttp=True` and `httpx=True`). That is ~69 MB of RSS for two overlapping
HTTP client implementations in one process.

Evidence (isolated): `import httpx` → 50.0 MB (+37.2); `import aiohttp` → 44.4 MB (+31.6).
Both present in `import gateway.platforms.api_server` chain (68.3 MB, aiohttp=True).

- Expected impact: **medium–high** (~30 MB if either stack is eliminated). Metric: server RSS.
- Risk: high — touches the request hot path and every adapter's transport.
- Effort: high (port api_server + adapters to httpx, or the agent to aiohttp).
- Gated: **yes** (behavior/transport change across public-facing adapters).

## F3 — openai SDK is a +52 MB cliff that becomes permanent on first `/usage` or openai-family call

`openai` is 64.8 MB imported (+52 MB over base). It is correctly lazy today (not in the
server import chain), but the first `/usage` command (`agent/account_usage.py` imports the
OpenAI SDK inside its functions) or first use of any openai-family provider imports it into
the long-lived gateway and it never unloads. On a 1 GB-free VM, one `/usage` invocation
permanently raises the floor by ~52 MB.

Evidence: `from agent import account_usage` → 49.0 MB with `openai=False` (confirms lazy);
isolated `import openai` → 64.8 MB (+52.0).

- Expected impact: **medium** (52 MB, but only after a trigger). Metric: post-`/usage` RSS.
- Risk: medium. Keep it lazy (do not regress). Optional hardening: run `/usage` account
  fetch in a short-lived subprocess so the 52 MB does not stick to the gateway.
- Effort: low to keep lazy; medium to subprocess-isolate.
- Gated: **yes** if the /usage execution model changes (behavioral).

## F4 — Per-session GatewayRunner dicts with no teardown eviction (suspected unbounded growth)

`gateway/run.py:2676–2734` declares many per-session dicts keyed by session id. Several are
popped on session teardown (`_running_agents_ts` 15092, `_busy_ack_ts` 15094,
`_pending_messages` 15223, `_session_model_overrides` 7176/9689/10132/11217,
`_session_reasoning_overrides` 4559). But these have **no** matching `pop`/`del`
(grep for eviction returned nothing):
- `_queued_events` (`gateway/run.py:2696`)
- `_pending_native_image_paths_by_session` (`gateway/run.py:2697`)
- `_session_run_generation` (`gateway/run.py:2699`) — monotonic counter, one int per session

On a multi-tenant VM serving many chat ids over days/weeks, these accumulate one entry per
distinct session id for the life of the process. Per-entry cost is small (a list/int), so
this is a slow leak, not a boot cost — but it is unbounded. `_queued_events` can also pin
buffered `MessageEvent`s (with media paths) if a session is abandoned mid-queue.
(Suspected: I did not trace every write path; confirm each dict is written per-session and
never bulk-cleared on idle.)

- Expected impact: **low–medium** (grows with unique-session count; matters on long-lived VMs).
- Risk: low.
- Effort: low (pop these three in the same teardown path that already pops the siblings).
- Gated: **no**.

## F5 — pydantic model classes (~6 MB) and yaml resident at boot — minor, noted for completeness

`import pydantic` → 18.3 MB (+5.5); `import yaml` → 14.2 MB (+1.4). Both are genuinely
needed (schema validation, config parsing) and small relative to F1/F2. No action beyond
awareness; listed so the RSS ledger sums.

---

## RSS ledger (empty-home, approximate)

| bucket | ~MB | avoidable in server? |
|---|---|---|
| python interpreter base | 13 | no |
| httpx transport | 37 | no (needed) |
| httpx CLI: rich+pygments+click (F1) | 7–16 | **yes** |
| aiohttp transport (F2) | 32 | only via consolidation (gated) |
| pydantic + yaml + stdlib | ~8 | no |
| agent modules (conversation_loop etc.) | ~12 | no |
| runtime init objects (agent build, config, session db, provider clients) | ~67 | partial (out of this area's import scope) |
| **total** | **~147** | |

Top actionable: **F1** (do now, verified, ungated), then investigate the ~67 MB runtime-init
bucket (agent construction) and **F2/F3** (gated).
