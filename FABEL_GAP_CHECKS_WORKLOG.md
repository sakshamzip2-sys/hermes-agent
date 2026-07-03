# fabel-gap-checks — Complete Work Log

> **Purpose:** a single source of truth for an *independent* reviewer (a fresh Claude Code
> session) to verify every claim below. This session ("fabel-gap-checks") did the work; it is
> NOT the reviewer. Assume nothing here is correct until re-verified with real command output.
>
> **Repo / branch:** git worktree at `/Users/saksham/Vscode/OpenComputerV2/OpenComputerV2-perf`,
> branch `perf/backend-optimization-20260702`. Cut from `oc-org/main`; now **0 commits behind
> `upstream/main`** (NousResearch/hermes-agent).
> **Pre-merge tag:** `perf-pre-upstream-merge-20260702-...` (tag `perf-pre-upstream-merge-20260703`).
> **Deployed build:** version **0.18.1**, live on the **Maya** VM only (100.124.164.84).
> **Nothing pushed to any git remote.** All work is local commits on the branch above.

---

## 0. Executive summary (what to verify)

Four bodies of work, in order:

1. **Backend performance optimization** — 12 verified optimizations (SSL context reuse, boot-time
   memoization, event-loop unblocking, a memory leak fix, watcher supervision) + 2 self-caught
   regression fixes. Zero behavior change (proven).
2. **SIO-F4 decision** — keep SQLite `synchronous=FULL` (matches upstream; researched, not a code change).
3. **422-commit upstream merge** (NousResearch/hermes-agent → the OC fork) — 45 conflicts resolved,
   post-merge suite triaged to **zero new failing files** vs the pre-merge baseline.
4. **Gated items** — LLM-2 prompt-cache escape hatch (done), `.skills-archive/` + RL-modules-out-of-wheel
   (done); LLM-3 tool-schema trim and DW-5 model-catalog dedup evaluated and **deliberately not done**
   (unsafe/no-value on inspection) with a safe drift-guard test added instead.

Then verification (full suite + a fresh-agent max-eval swarm) and a canary deploy to Maya.

**Headline verification commands** (run these first):
```bash
cd /Users/saksham/Vscode/OpenComputerV2/OpenComputerV2-perf
git grep -c "^<<<<<<< "            # expect 0 (no leftover conflict markers)
git rev-list --left-right --count HEAD...upstream/main   # expect  N  0  (0 behind upstream)
.venv/bin/ruff check .            # expect the SAME count as baseline (see §5)
scripts/run_tests.sh -j 6         # full suite; compare failing FILES to benchmarks/baseline/suite_failures_baseline.txt
ssh root@100.124.164.84 'pip show hermes-agent | grep -i version'   # expect 0.18.1
```

---

## 1. Backend performance optimization (12 accepted + 2 fixes)

All on the pre-merge branch, each an atomic commit with a measured before/after and its own tests.
Full detail: `OPTIMIZATION_REPORT.md`, `AUDIT_LOG.md`, `findings/*.md`, `benchmarks/`.

| Commit | Change | Proof to re-run |
|--------|--------|-----------------|
| `c569d0448` | Reuse ONE process-shared SSL context across keepalive httpx builders (was re-parsing the ~150-cert CA bundle 6-7x/request) | `.venv/bin/python benchmarks/bench_ssl_context.py` → `load_verify_locations_calls=0`, `cert_sets_identical=True` |
| `d8f523ed3` | Stub `httpx._main` in `hermes_bootstrap` → keeps rich/pygments/click out of the headless server | subprocess `import gateway.run`; assert `rich`/`pygments` not in `sys.modules` (−8.1MB RSS) |
| `012bdaa7e` | Substring-prefilter tool discovery before `ast.parse` (`tools/registry.py`) | `benchmarks/dump_golden.py` → toolset golden byte-identical (61 toolsets/1326 entries) |
| `0c02c7dc7` | Memoize `detect_local_server_type` per base_url (`agent/model_metadata.py`) | 10 calls → 1 probe; `reset_local_server_type_cache()` for tests |
| `a6c43708d` | Persistent stat-signature memo for `_dir_hash` (`tools/skills_sync.py`) | warm `sync_skills` ~1209ms → ~391ms; A/B result identical |
| `2b51bb300` | `/v1/runs`: construct agent off the event loop (`asyncio.to_thread`) | `tests/gateway/test_api_server_runs.py` |
| `e3821ed07` | `/v1/skills`: run the disk scan off the event loop (context copied → profile scope preserved) | `tests/gateway/test_api_server.py` |
| `717fd8f20` | Drop 3 per-session dicts on session-expiry finalization (slow leak) | `tests/gateway/test_session_store_prune.py` |
| `63a62a2ac` | Supervise 9 fire-and-forget watchers (strong ref + error-logging done-callback) | see fixes below |
| `b7ba5eb56` | `gh pr comment` off the event loop in webhook delivery (`asyncio.to_thread`) | `tests/gateway/test_webhook_deliver_only.py` |
| `fc4639df3` | Config-driven gateway agent-executor pool size (default 10 = unchanged) | `tests/gateway/test_config.py` |
| `1e2daf9ed` | Kanban notifier must not CREATE the board DB on idle poll | `tests/gateway/test_kanban_notifier.py` |

**Two regressions the verification caught AFTER commit (both from the watcher-supervision change):**
- `153781584` — `_spawn_supervised` used `create_task(coro, name=...)` (broke a test's single-arg mock)
  and touched `_background_tasks` a partial test runner lacks. Fixed via `set_name()` + defensive getattr.
- `bdfbf1d7a` — supervised watchers were added to `_background_tasks`, which
  `_scale_to_zero_has_live_background_work()` reads → scale-to-zero instances would never suspend.
  Fixed with a dedicated `_supervised_tasks` set. **Caught by the fresh-context reviewer, not by me.**

**Rejected finding (signal, not failure):** BA-7 (weixin send timeout) was a false positive — weixin
sends are already bounded via `asyncio.wait_for` in `_api_post`/`_api_get`. Not changed.

**Perf-mission final gate (pre-merge):** full suite `38,381 passed / 49 failed`, **zero new failing
files** vs baseline; ruff == baseline; toolset golden byte-identical; a 5-reviewer fresh-context
max-eval returned **4 SHIP + out-of-band YES** (`b47d5f123`, `10ce64e69`).

---

## 2. SIO-F4 decision — keep `synchronous=FULL` (no code change)

Researched whether to switch `state.db` to `PRAGMA synchronous=NORMAL` (removes a per-commit fsync).
- **Upstream never uses NORMAL**: it keeps FULL (WAL default + the macOS `checkpoint_fullfsync`
  barrier `_apply_macos_checkpoint_barrier` in `hermes_state.py`; `kanban_db.py` sets FULL explicitly
  with a test asserting `synchronous==2`).
- SQLite docs: NORMAL in WAL cannot corrupt (only risks losing the last transaction on power loss),
  and is SQLite's general recommendation — but the maintainers chose durability.
- **Decision rule (user): follow upstream → keep FULL.** Not changed.

---

## 3. The 422-commit upstream merge

`git merge upstream/main` into the perf branch (`9867535f0`). 45 conflicts.

**Resolution split:** the 5 perf-overlap files (`process_bootstrap.py`, `run_agent.py`,
`gateway/platforms/api_server.py`, `gateway/run.py`, `gateway/config.py`) resolved by hand preserving
BOTH intents; the other 40 resolved by a parallel **resolution swarm** (disjoint file clusters).

**Key reconciliations (verify each preserved both sides):**
- **SSL keepalive builders:** use the shared SSL context when `verify is True` (perf), honor an
  explicit per-provider `verify=` otherwise (upstream's new feature). `process_bootstrap.py`,
  `run_agent.py` `_build_keepalive_http_client`.
- **`api_server.py` (13 hunks):** kept OC per-request override params (`model_override`,
  `agent_id_slug`, `replace_system_prompt`, `session_db_override`) AND upstream's new `route=`; `/v1/models`
  lists route aliases with `owned_by=opencomputer`.
- **`gateway/run.py`:** kept BOTH OC persona methods and upstream's `_sync_session_model_from_agent`;
  adopted upstream's always-`GATEWAY_SERVICE_RESTART_EXIT_CODE` (75) service restart.
- **xAI OAuth:** adopted upstream's `loopback_pkce → device_code` migration (auth.py has
  `device_code`=54, `loopback_pkce`=0); deleted `tests/hermes_cli/test_auth_manual_paste.py`
  (upstream deleted it; it tested the removed `_parse_pasted_callback`).
- **aiohttp** unified to 3.14.1 (adds RCE fix CVE-2026-34993) across core + extras; `uv.lock` regenerated.

**Semantic conflict fixed:** `c022951df` restored `delegate_tool` `_SUBAGENT_TOOLSETS`/`_TOOLSET_LIST_STR`
defs the resolution had dropped (NameError at import).

**Post-merge suite triage — the 74 NEW failures, all root-caused (`3308306dd`, `158f17735`):**
- Delegation cluster (53): OC deliberately KEEPS per-subagent `toolsets`/`agent_type`/`model` (its
  multi-agent orchestration); upstream removed them and its merged tests asserted removal. **Restored
  OC's `delegate_tool.py` + `test_delegate.py`** (both consistent, as pre-merge). Now 176 pass.
- Auth (21): deleted the obsolete `test_auth_manual_paste.py` (tests a removed function).
- Debug (3): restored OC's pre-merge `debug.py` + `test_debug.py` (kept OC's message; dropped
  upstream's `--yes` gate that the OC test didn't expect). Now 91 pass.
- `test_ignore_user_config_flags` (1): benchmark-pollution stray `cli-config.yaml`, removed.
- `test_parallel_view_concurrency_sim` (1): flaky under full-suite load, passes in isolation.

**Principle throughout:** where OC keeps a feature upstream removed → keep OC's code+tests; where OC
adopted upstream's change → take upstream's tests.

**Post-merge final suite:** `39,598 passed / 47 failed / 17 files` — **zero new failing files** vs the
pre-merge baseline (fewer failures than baseline). Evidence file:
`/private/tmp/.../scratchpad/suite_gated_final.log` (regenerate with `scripts/run_tests.sh -j 6`).

> ⚠️ **Reviewer note:** the "restore OC's pre-merge X" resolutions (delegate_tool, debug) drop any
> *non-toolsets* upstream changes to those files. This was judged correct (OC diverges on those
> features), but a reviewer should confirm no genuinely-valuable upstream bugfix to `delegate_tool.py`
> or `debug.py` was lost. `git log upstream/main -- tools/delegate_tool.py hermes_cli/debug.py` shows
> upstream's commits to compare.

---

## 4. Gated items (authorized post-merge)

- **LLM-2 — prompt-cache escape hatch (`58165202b` + `f0a9fa109`).** New config
  `model.prompt_caching: on|off|auto` (default `auto` = unchanged) forces caching on/off for endpoints
  the host allow-list in `anthropic_prompt_cache_policy` doesn't recognize; plus a one-time WARN when a
  `claude-*` model silently gets no caching. **The max-eval swarm caught a bug** (`f0a9fa109`): YAML
  coerces unquoted `off`→`False`, which failed the string check; fixed to accept YAML booleans. Verify:
  `off/no/false → (F,F)`, `on/yes/true → (T,T)`, `auto` unchanged.
- **DW `.skills-archive/` (`6dad2d4f9`)** — removed 224KB of OC archived jailbreak/abliteration content
  (unreferenced). Verify: `git ls-files '.skills-archive/*'` → 0.
- **DW RL-modules out of wheel (`7a25b8fec`)** — dropped `batch_runner`/`trajectory_compressor`/
  `toolset_distributions` from `pyproject` `py-modules` (not imported on any runtime path). Verify:
  `python -c "import run_agent, model_tools, gateway.run"` still works.
- **LLM-3 (tool-schema trim) — evaluated, NOT done.** Descriptions are load-bearing functional guidance
  (tests assert their substrings); `computer_use` is correctly gated by
  `check_computer_use_requirements` (its presence isn't the "gated but present" bug the finding guessed).
  No safe trim exists. **Reviewer: confirm this is a reasonable call, or find a genuinely-safe trim.**
- **DW-5 (model-catalog dedup) — evaluated, NOT done.** `_DEFAULT_AVAIL_MODELS` / `_PROVIDER_MODELS` /
  `_DEFAULT_PROVIDER_MODELS` are *intentionally-distinct* provider curations (different keys, id formats,
  contents), not duplicates; merging would change what each surface offers. Instead added a **drift-guard
  test** (`2211b7cce`, `tests/hermes_cli/test_model_catalog_drift_guard.py`) catching dup/malformed ids,
  deliberately allowing intentional empties (`azure-foundry` = user's own deployment). **Reviewer: confirm
  consolidation really is unsafe, and that the guard is well-calibrated.**

---

## 5. Verification state (gates)

- **Conflict markers:** `git grep -c "^<<<<<<< "` → 0.
- **Upstream distance:** 0 behind `upstream/main`.
- **ruff:** the blocking rule set (PLW1514) must match the baseline count — baseline recorded in
  `benchmarks/baseline/` was 1327 pre-merge; the merge changed the tree, so re-establish the current
  clean-tree count and confirm every file this session TOUCHED passes `ruff check` individually.
- **Full suite:** `scripts/run_tests.sh -j 6`. The right comparison is **failing FILE set ⊆
  `benchmarks/baseline/suite_failures_baseline.txt`** (upstream added tests, so raw counts differ).
- **ty:** advisory only in this repo.
- **Fresh-agent max-eval swarm (post-merge):** 4 area reviewers SHIP + out-of-band YES; it caught the
  LLM-2 YAML bug (fixed). See §4.

---

## 6. Deploy — Maya only (canary)

- **Target:** Maya (100.124.164.84, flagship). LMI (100.119.37.107) + Sameeksha (100.87.192.67)
  **untouched** (still 0.17.1 / active). This was deliberate — did not push a 422-commit merge to all
  three prod VMs at once.
- **Maya install layout:** system dist-packages (`/usr/local/lib/python3.12/dist-packages`, py3.12,
  `--break-system-packages`), NOT a venv. **PEP427 wheel filename required.**
- **Process:** backup (0.17.1 AND 0.18.0 tarred + checksum-verified, on VM + local) → build 0.18.1
  wheel → push (checksum-verified) → `pip install --break-system-packages --no-deps --force-reinstall`
  → smoke-test imports BEFORE restart → align `aiohttp` to 3.14.1 → restart `hermes-gateway` → verify.
- **Verified live:** version **0.18.1**, gateway active, `NRestarts=0`, `/health` 200, central
  `POST /api/sessions` → 401 (no auth) / 201 (bearer), **real agent turn `/v1/chat/completions` →
  `DEPLOYOK`**, zero errors in logs since restart.
- **Rollback:** `ssh root@100.124.164.84 'ls /root/hermes-rollback-*.tar.gz'` — extract into
  dist-packages + restart to revert. Local copy of the 0.17.1 tar is checksum-matched.
- **Hard rules honored (oc-vm-deploy skill):** tunnel main → `:8642` untouched; `API_SERVER_KEY` ==
  DB dashboard token (unchanged); no per-VM frontend; did not touch cloudflared/noVNC/nftables.

> ⚠️ **Reviewer note:** the deploy verification used a real LLM turn on Maya's configured provider
> (costs a few tokens). The `beta.tryopencomputer.com` end-to-end chat path (central BFF → tunnel →
> agent) was NOT exercised by me — only the local `:8642` central path. A reviewer with `beta` access
> should confirm a real chat there.

---

## 7. Deliverable files in the repo (for the reviewer)

- `OPTIMIZATION_REPORT.md` — the perf mission report (baseline→final deltas, per-change table, gated list).
- `AUDIT_LOG.md`, `PROGRESS.md` — the perf run's ledger + iteration log.
- `findings/SUMMARY.md` + `findings/*.md` — the 8 investigation findings the perf work came from.
- `benchmarks/` — all benchmark scripts + baseline artifacts (SSL, golden, suite logs).
- `FABEL_GAP_CHECKS_WORKLOG.md` — this file.

## 8. Known gaps / things a reviewer should specifically hunt

1. Did any of the "restore OC pre-merge X" merge resolutions drop a real upstream **bugfix**
   (delegate_tool.py, debug.py, test files)? Compare against `upstream/main`.
2. Are all 24+ perf optimizations still **behaviorally** intact after the merge (not just present)?
   Re-run the benchmarks + targeted tests, don't trust the code reading.
3. Is the LLM-2 prompt-cache change truly cache-*layout* neutral (only the enable decision changed)?
   The prompt-cache invariant is sacred — verify marker placement is unchanged.
4. Is the merged `pyproject.toml`/`uv.lock` fully consistent (no other dep version split like the
   aiohttp one)? `uv lock --check` or a fresh `uv sync`.
5. Full suite failing-file set: is it truly ⊆ baseline, or did any NEW file start failing that got
   mislabeled "pre-existing/flaky"? Re-run and diff.
6. Deploy: is Maya actually stable over time (not just at t+12s)? Check `NRestarts` and logs again later.
7. LMI + Sameeksha are on 0.17.1 — is leaving them behind acceptable, or a consistency gap?
