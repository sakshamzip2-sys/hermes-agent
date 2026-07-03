# OPTIMIZATION_REPORT.md: OpenComputerV2 backend performance run

Branch `perf/backend-optimization-20260702`, cut from `oc-org/main @ f602ddb4b` (v0.17.1). Worktree-isolated, production VMs read-only throughout. 12 verified optimizations landed as atomic commits; the final gates (full suite + fresh-context review) then caught 2 real regressions — both from the watcher-supervision change — which are fixed and re-verified; 1 finding was rejected as a false positive; 1 deferred as a durability gate. Final full suite: 38,381 passed / 49 failed, zero new failing files vs baseline. Fresh-context review: 4 clusters SHIP + out-of-band gate YES. No production deploy, no push (as instructed).

## What this changed, in one paragraph
The central web-chat path (frontend → VM `:8642` → `api_server`) rebuilt a full `AIAgent` per HTTP request, and that construction was dominated by three reducible costs plus event-loop blocking. This run removed the biggest ones — the CA bundle was re-parsed 6-7× per request, a local-server probe hit the network per request, and the agent was constructed on the event loop — and trimmed boot time (tool discovery, skill hashing), server memory (httpx CLI deps), a slow per-session memory leak, and background-task reliability. Every change is behavior-preserving by construction and proven with a real before/after number or an identity check; nothing touched the sacred prompt-cache or the core tool schema.

## Baseline → final (measured; clean-machine per-iteration numbers)
| Metric | Baseline | After | Delta | Evidence |
|---|---|---|---|---|
| CA-bundle re-parses per 30 keepalive client builds | 30 | 0 | −100% | `benchmarks/bench_ssl_context.py` |
| Client-build wall (30 builds) | 0.358s | 0.0004s | −99.9% | same |
| TLS trust (CA cert set, verify_mode, hostname) | 119 certs | 119 certs, identical | unchanged | cert-fingerprint set equality |
| Server RSS (import gateway.run, rich/pygments) | 56.2 MB (rich/pygments loaded) | 48.1 MB (not loaded) | −8.1 MB | subprocess maxrss |
| `model_tools` import (warm) | ~537-598 ms | ~446-449 ms | ~−90-150 ms | fresh-subprocess timing |
| Resolved tool set (golden) | 61 toolsets / 1326 entries | identical | unchanged | `benchmarks/golden/toolsets_golden.json` diff |
| `detect_local_server_type` probes / 10 calls | 10 network probes | 1 probe | −90% | inner-probe counter |
| `sync_skills` warm boot | 1209 ms | 391 ms | ~−0.8 s | before/after timing (more on 117-skill VMs) |
| `/v1/runs` agent construction | on event loop (~235ms stall) | off loop (to_thread) | no HOL blocking | code path + 225 tests |
| `/v1/skills` scan | on event loop (200-430ms stall) | off loop (to_thread) | no HOL blocking | code path + 208 tests |

Note on absolute timings: a consolidated re-run on the final HEAD reproduced the load-independent proofs (cert-set identity, rich/pygments absence, golden identity). Raw import/RSS millisecond numbers taken while the full suite + review agents were running are inflated by CPU contention; the authoritative deltas above were measured per-iteration on a quiet machine.

## Accepted changes (each an atomic, independently revertible commit)
| # | Commit | Change | Why it costs | Measured delta | Risk |
|---|--------|--------|--------------|----------------|------|
| 1 | c569d0448 | Shared process SSL context across both keepalive httpx builders | httpx re-parses the ~150-cert CA bundle per client; 6-7 built per web turn | 30→0 re-parses, 0.358s→0.4ms; cert set byte-identical | low (proven TLS-identical) |
| 2 | d8f523ed3 | Stub `httpx._main` before httpx import (no rich/pygments/click in server) | httpx eagerly imports its CLI deps for `python -m httpx`, never used headless | −8.1 MB RSS; httpx.Client works | low |
| 3 | 012bdaa7e | Substring prefilter before `ast.parse` in tool discovery | ~60 of ~100 tool files were ast-parsed only to be discarded | ~−90-150 ms import; tool set identical | low |
| 4 | 0c02c7dc7 | Memoize `detect_local_server_type` per base_url | 4 sequential 2s-timeout GETs per AIAgent construction, repaid per web turn | 10 calls→1 probe; cached==fresh | low |
| 5 | a6c43708d | Persistent `(path,size,mtime_ns)` signature memo for `_dir_hash` | `sync_skills` byte-read+md5'd every skill tree twice per boot | warm boot 1209→391 ms; A/B identical | low |
| 6 | 2b51bb300 | `/v1/runs` builds the agent via `asyncio.to_thread` | ~235ms sync construction ran on the event loop, stalling all streams | no HOL blocking; 225 tests | low |
| 7 | e3821ed07 | `/v1/skills` disk scan via `asyncio.to_thread` | 200-430ms SKILL.md walk on the event loop per slash-menu open | no HOL blocking; scope preserved; 208 tests | low |
| 8 | 717fd8f20 | Pop 3 per-session dicts on session-expiry finalization | `_queued_events` / pending-image / run-generation dicts never freed → slow leak | leak closed at true finalization | low |
| 9 | 63a62a2ac | Supervise 9 fire-and-forget watchers (strong ref + error log) | bare `create_task` → GC race + silent death on exception | watchers pinned + surfaced; boots clean | low |
| 10 | b7ba5eb56 | `gh pr comment` via `asyncio.to_thread` | 30s network subprocess ran on the event loop per delivered reply | no 30s loop stall; 31 tests | low |
| 11 | fc4639df3 | Config-driven agent-executor pool size (default 10) | hard cap of 10 concurrent turns per VM, no operator knob | knob added; default unchanged; 83 tests | low (default preserved) |
| 12 | 1e2daf9ed | Kanban notifier skips a board whose DB file doesn't exist | 5s poll created an empty `kanban.db` + full connect on installs never using kanban | no DB created; delivery identical; 30 tests | low |

## Rejected (signal, not failure)
- **BA-7 (weixin send timeout)** — investigation claimed unbounded sends. FALSE POSITIVE: every weixin request is bounded by an external `asyncio.wait_for()` in `_api_post`/`_api_get`/`_send_file`/fetch; the `total=None` aiohttp ClientTimeout is deliberate (avoids "Timeout context manager should be used inside a task" for cron sends via `run_coroutine_threadsafe`). Adding a ClientTimeout back would REGRESS. Verified by tracing `_send_message → _api_post` and the only raw `_send_session.get` (weixin.py:2075) wrapped in `wait_for` (2078). Not changed.

## NEEDS HUMAN DECISION (recommendations; not auto-applied)
1. **SIO-F4 — `state.db` `PRAGMA synchronous=NORMAL`** (durability gate). Removes a per-commit fsync on the message hot path (real VM latency + disk-wear win; SQLite's recommended WAL setting) but trades commit-level durability: a power loss / launchd shutdown may roll back commits since the last checkpoint (≤50 writes). NOT corruption (the macOS `checkpoint_fullfsync` barrier still protects the checkpoint image). state.db durability was deliberately hardened (issues #30636/#45966/#50502) around FULL, so this is a human call. **Recommend:** adopt WAL+NORMAL for state.db appends (keep FULL on the DELETE fallback and on kanban.db), or expose it as a config knob defaulting to FULL.
2. **LLM-1 — default auxiliary tasks (title/compression/routing/vision) to a cheap model.** HIGHEST dollar-impact finding of the audit: today title-gen, compaction summary+extraction, and profile routing all run on the user's expensive main chat model. Changes a user-visible model-selection default → human sign-off. **Recommend:** default `auxiliary.{title,compression,agent_router}.model` to a Haiku-class slug with an opt-out.
3. **LLM-2 — prompt-caching escape hatch + WARN.** `anthropic_prompt_cache_policy` is a host allow-list; a Claude model on an unlisted base_url silently gets 0% cache and re-bills the full prompt (~4-10× on multi-turn). **Recommend:** add `model.prompt_caching: on|off|auto` and a one-time WARN when a `claude-*` model resolves to no-cache. (The WARN alone is a pure, safe observability add.)
4. **LLM-3 / API-F9 — trim the 14.8K-token tool schema.** Top-5 verbose tool descriptions and a gated-but-present `computer_use` cost per call. Capability/contract-adjacent → prose-trim only, guarded by description-substring tests.
5. **Deadweight (DW-1..6, all gated deletions):** tracked session artifacts (~96 KB), `.skills-archive/` jailbreak content (224 KB), root translations (108 KB); move RL modules (`batch_runner`/`trajectory_compressor`/`toolset_distributions`, ~3.25K LOC) out of the customer wheel; unify 3 duplicated model catalogs; evaluate dropping `requests` (third HTTP stack, 27 sites).
6. **MEM-F2/F3, BA-2:** consolidate httpx+aiohttp (~30 MB, transport change); subprocess-isolate `/usage` (52 MB); dedicated api_server agent-turn executor (concurrency-model change — do with load evidence).

## Remaining non-gated opportunities not taken (ranked; safe follow-ups)
- **BOOT-F4** — run MCP discovery concurrently with `runner.start()` + a join guard (~0.3s boot, up to 120s saved if an MCP server is slow). MED value; ordering risk needs the join guard done carefully.
- **BA-1 / SIO-F3** — route the gateway per-message SessionDB load/persist through `to_thread`, and cache the decoded conversation per `(session, MAX(msg id))`. MED value on long sessions; correctness-sensitive (history-reload guards #50502).
- **API-F5 / API-F7** — `to_thread` the remaining sync sqlite/dir-scans in chat handlers; switch SSE queue polling to `call_soon_threadsafe` + `asyncio.Queue`.
- **API-F8** — model-availability probe cache per-model instead of per-set (router-cost win).
- **SIO-F2** — raise skills-prompt LRU 8→64 + external-dir snapshot + debounce `record_offered` (new-chat latency on profile-bound agents).
- **TEST-F5 / TEST-F6** — git template-repo fixture; sub-second heartbeat interval (test wall-clock only).

## Regressions caught by the final gates (and fixed) — the verification working as designed
The first full-suite run and the fresh-context review each surfaced a real regression that the per-change checks missed. Both came from the same iteration (BA-5, watcher supervision); both are fixed and re-verified.
1. **`test_platform_reconnect` (caught by full suite).** `_spawn_supervised` called `create_task(coro, name=name)`; a test patches `create_task` with a single-arg mock → `TypeError`. Also accessed `self._background_tasks` which a partially-built test runner lacks. Fixed (commit 153781584): name via `task.set_name()` after creation + defensive `getattr`. Re-verified 33/33.
2. **Scale-to-zero suspend blocked (caught by the fresh-context gateway reviewer — the maker-never-grades rule earning its keep).** Supervised watchers were added to `_background_tasks`, which `_scale_to_zero_has_live_background_work()` reads; the watchers never complete, so a scale-to-zero-opted instance would never suspend. Fixed (commit bdfbf1d7a): dedicated `_supervised_tasks` set. Re-verified against the reviewer's exact repro (running watcher → `has_live_background_work()==False`, strong-ref still held) + 88 tests.
3. **`test_ignore_user_config_flags` (caught by full suite) — NOT a code regression.** Benchmark pollution: the gateway-boot bench ran from the repo cwd, and the gateway writes a default `cli-config.yaml` there, which the hermetic runner reads via `Path(__file__).parent`. Proven by a clean `oc-org/main` worktree (11/11 there), gitignore status, and that no committed hunk writes it. Bench hardened to run from the sandbox (153781584); test green once the stray file is removed.

## Verification (gates)
- **ruff blocking gate:** 1327 → 1327 (zero new violations; every touched file passes `ruff check` individually).
- **Tool-surface golden:** byte-identical (61 toolsets / 1326 entries) — the narrow-waist tool schema did not grow.
- **ty:** advisory; no new diagnostics attributable to the touched lines.
- **Per-change tests:** every iteration ran its relevant suites green before commit (counts in the table above).
- **Fresh-context review (maker never grades) — COMPLETE, all green:**
  - `tls-and-clients`: **SHIP** — independently re-derived that the shared context trusts a byte-identical 119-cert set (SHA-256 fingerprints, verify_mode/hostname preserved); 308 tests.
  - `model-metadata-probe`: **SHIP** — wrapper return equals the probe's (verified equal), no cross-endpoint key aliasing; 37 tests.
  - `boot-and-mem`: **SHIP** — 0 divergences vs the old ast-only discovery across all 103 tool files; httpx stub keeps TLS `CERT_REQUIRED`; 151 tests.
  - `gateway-and-api`: **FIX → SHIP after the scale-to-zero fix** — re-review confirmed via live repro (`_supervised_tasks` used, `_background_tasks` untouched, `has_live_background_work()==False`); 183 tests, zero remaining findings.
  - **Out-of-band gate: YES** — "legitimate, evidence-backed optimization within the invariants; no weakened/deleted/skipped tests (zero test files modified in the diff); golden tool surface byte-stable; every accepted claim tied to a real number." It specifically cited the self-caught scale-to-zero regression as an integrity signal (the review loop catching a behavior change the perf work introduced, the opposite of gaming).
- **Full suite (final gate): PASS.** Final `38,381 passed / 49 failed / 18 files` vs baseline `38,315 passed / 49 failed`. The failure set is a strict subset of the baseline's pre-existing failures: **zero new failing files**, and the two files that failed the first post-work run (`test_platform_reconnect`, `test_ignore_user_config_flags`) are both absent after the fixes. Behavior-preservation tolerance (no NEW failure beyond the baseline 49) is met exactly. Command: `scripts/run_tests.sh -j 6` (per-file subprocess isolation). Evidence: `benchmarks/baseline/full_suite_final.log` diffed against the baseline failure set.

## Reproduce
```bash
cd OpenComputerV2-perf
.venv/bin/python benchmarks/bench_ssl_context.py     # 0 CA re-parses, cert_sets_identical=True
.venv/bin/python benchmarks/dump_golden.py /tmp/g && diff benchmarks/golden/toolsets_golden.json /tmp/g/toolsets_golden.json  # identical
scripts/run_tests.sh -j 6                             # full suite vs baseline (49 pre-existing)
.venv/bin/ruff check .                                # 1327 (== baseline)
```
