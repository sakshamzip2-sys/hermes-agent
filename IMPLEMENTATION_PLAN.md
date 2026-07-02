# IMPLEMENTATION_PLAN.md: verified optimization loop

Execution order = the ranked non-gated backlog in `findings/SUMMARY.md`. One task per iteration: implement the smallest correct change, verify (targeted tests via `scripts/run_tests.sh` + `ruff check` on touched files + a task-specific micro-benchmark before/after), commit with the measured delta, or revert. Gate `git reset --hard` on red. Gated items are NOT implemented; they carry to OPTIMIZATION_REPORT.md.

Behavior tolerance (frozen): no NEW test failures beyond the baseline 49 (`benchmarks/baseline/suite_failures_baseline.txt`); `ruff check` on touched files stays clean; `benchmarks/golden/toolsets_golden.json` byte-stable; touched files gain no new `ty` error attributable to the change.

## Iterations (each independently revertible)
- [x] **1. SSL-ctx** — shared SSL context across keepalive builders. Proof: `benchmarks/bench_ssl_context.py` (30→0 re-parses, cert set identical). Commit c569d0448.
- [ ] **2. MEM-F1** — stub `httpx._main` in hermes_bootstrap before httpx import. Proof: subprocess RSS + `rich`/`pygments` absent from `sys.modules` after `import gateway.run`. Rollback: revert bootstrap hunk.
- [ ] **3. BOOT-F1** — substring prefilter before `ast.parse` in `tools/registry.py` discovery. Proof: import-time of `model_tools` + assert identical resolved tool set vs baseline (`benchmarks/golden/toolsets_golden.json`).
- [ ] **4. META-probe** — skip local-server probe for non-loopback base_url + negative-cache in `agent/model_metadata.py`. Proof: micro-bench of `get_model_context_length` for a remote base_url (no socket) + targeted model_metadata tests. Also shrinks test wall-clock.
- [ ] **5. BOOT-F2** — `_dir_hash` mtime/size signature short-circuit in `tools/skills_sync.py`. Proof: `sync_skills` warm timing before/after + assert same copy decisions (no files changed → still a no-op).
- [ ] **6. API-F2** — move `_create_agent` into the executor in `/v1/runs`. Proof: code path assertion + api_server run tests.
- [ ] **7. API-F6** — cache `/v1/skills` scan keyed on dir mtimes + `to_thread`. Proof: repeated-call timing + skills endpoint tests.
- [ ] **8. MEM-F4** — pop `_queued_events` / `_pending_native_image_paths_by_session` / `_session_run_generation` in the session teardown path. Proof: teardown test asserts keys removed.
- [ ] **9. BA-5** — hold watcher task refs in a set with error-logging done-callbacks. Proof: gateway watcher tests.
- [ ] **10. BA-4** — `gh pr comment` subprocess → `asyncio.create_subprocess_exec`. Proof: webhook delivery tests.
- [ ] **11. BA-3** — config-driven gateway agent-executor `max_workers`. Proof: config test + default preserved.
- [ ] **12. SIO-F4** — `PRAGMA synchronous=NORMAL` on WAL state.db (flag durability trade in commit). Proof: pragma assertion + state tests.
- [ ] **13. SIO-F5** — kanban notifier stat-not-create + persistent conn + idle backoff. Proof: kanban watcher tests + assert no kanban.db created when absent.
- [ ] **14. LLM-5** — title-gen `max_tokens` 500→24. Proof: title tests.
- [ ] **15. TEST-F6** — heartbeat test sub-second interval. Proof: file runtime before/after.
- [ ] Further (API-F5, API-F7, BA-1, SIO-F3, SIO-F2, BOOT-F4, LLM-2, API-F8, TEST-F5, BA-7, BA-8, SIO-F6): attempt in rank order as budget allows; each verified the same way. Stop when the ranked non-gated list is exhausted or only gated items remain.

## Stop rule
Loop ends when the non-gated list is exhausted, only gated items remain, or the 40-iteration cap is hit. No new work invented to keep looping. Then: full suite re-run vs baseline, fresh-context reviewer + out-of-band gate, OPTIMIZATION_REPORT.md.
