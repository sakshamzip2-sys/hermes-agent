# AUDIT_LOG.md: Backend Optimization Run 2026-07-02

## Inventory (Phase 0)
- Target: hermes-agent fork (OpenComputer v2), branch perf/backend-optimization-20260702 cut from oc-org/main @ f602ddb4b, version 0.17.1.
- Language: Python 3.11-3.13 (prod VMs on 3.12.3). Package managers: uv (uv.lock, exact pins). Node present for web/ but out of scope (backend mission).
- Entry points: hermes_cli/main.py (CLI), gateway/run.py (gateway core, 19.6k lines), gateway/platforms/api_server.py (HTTP API :8642), run_agent.py + agent/ (agent core), providers/ (LLM providers), tools/ (model tools), hermes_state.py (state).
- Tests: tests/ with 1982 test files; canonical runner scripts/run_tests.sh (per-file subprocess isolation, hermetic env, TZ=UTC PYTHONHASHSEED=0). Serial duration approx 337 min (test_durations.json, 1667 timed entries).
- Lint gate (blocking in CI): ruff check . with select=PLW1514 (preview). Advisory: full ruff + ty check as diff vs base branch.
- Typecheck: ty (Astral), advisory diff-parity only.
- Excluded from analysis: build/lib (stale build artifact copy of the tree), vendor/, node_modules, web/, website/.
- Production topology: 3 Hetzner VMs (Maya flagship). systemd unit hermes-gateway.service runs python3 -m hermes_cli.main gateway run --replace; ingress via cloudflared tunnel; state under /root/.hermes. Honcho memory service co-located on Maya (fastapi + deriver, biggest RSS consumers).

## Verification gates for this run
- Tests: scripts/run_tests.sh <paths> (targeted per iteration), full suite at baseline + final.
- Lint: uv run ruff check . (blocking rule set) must stay green.
- Types: ty check diagnostics count must not exceed baseline.
- Behavior: golden captures under benchmarks/golden/ must stay byte-identical (normalized), no NEW test failures vs baseline.
- Perf: per-change micro-benchmark with before/after numbers recorded in the commit message.

## Findings ledger
(id | severity | area | status | commit | note)
- SSL-ctx | HIGH | api-hotpath F3 / state-io F1 | FIXED | c569d0448 | shared SSL context; 30->0 CA re-parses, cert set byte-identical
- MEM-F1 | HIGH | memory-rss F1 | FIXED | d8f523ed3 | stub httpx._main; -8.1MB RSS, httpx intact
- BOOT-F1 | HIGH | startup-boot F1 | FIXED | 012bdaa7e | tool-discovery substring prefilter; ~90ms, golden identical
- META-probe | HIGH | api-hotpath F4 / state-io F1 / tests-ci F1-3 | FIXED | 0c02c7dc7 | memoize detect_local_server_type; 10 calls -> 1 probe
- BOOT-F2 | HIGH | startup-boot F2 | FIXED | a6c43708d | sync_skills dir-hash signature memo; warm boot 1209->391ms, A/B identical
- API-F2 | HIGH | api-hotpath F2 | FIXED | 2b51bb300 | /v1/runs _create_agent off event loop; 225 tests
- API-F6 | HIGH | api-hotpath F6 | FIXED | e3821ed07 | /v1/skills scan off event loop; profile scope preserved
- MEM-F4 | MED | memory-rss F4 | FIXED | 717fd8f20 | drop 3 per-session dicts on expiry finalization
- BA-5 | MED | blocking-async BA-5 | FIXED | 63a62a2ac | supervise 9 watcher tasks (strong ref + error log)
- BA-4 | MED | blocking-async BA-4 | FIXED | b7ba5eb56 | gh pr comment off event loop (to_thread)
- BA-3 | MED | blocking-async BA-3 | FIXED | fc4639df3 | configurable agent-executor pool (default 10, no behavior change)
- SIO-F5 | LOW-MED | state-io F5 | FIXED | 1e2daf9ed | kanban notifier stat-not-create (no empty kanban.db)
- BA-7 | LOW | blocking-async BA-7 | FALSE-POSITIVE | - | weixin sends ARE bounded via asyncio.wait_for in _api_post/_api_get/_send_file/fetch; total=None ClientTimeout is deliberate (avoids "Timeout context manager should be used inside a task" for cron sends via run_coroutine_threadsafe). Adding a ClientTimeout back would REGRESS. Not fixed. Verified by tracing _send_message -> _api_post (weixin.py:465->390) and the only raw _send_session.get (2075) wrapped in wait_for (2078).
- SIO-F4 | MED | state-io F4 | DEFERRED (gated) | - | state.db synchronous=NORMAL — durability trade, see NEEDS HUMAN DECISION

## NEEDS HUMAN DECISION
- **SIO-F4 (state.db `PRAGMA synchronous=NORMAL`)** — DEFERRED from the loop as a durability Gate. Setting synchronous=NORMAL on the WAL state.db removes a per-commit fsync (real VM latency + disk-wear win) and is SQLite's recommended production setting, but it trades commit-level durability: a power loss / launchd system shutdown may roll back the last commits since the previous checkpoint (up to `_CHECKPOINT_EVERY_N_WRITES`=50 writes). It is NOT corruption (the macOS `_apply_macos_checkpoint_barrier` `checkpoint_fullfsync=1` still barriers the checkpoint image). state.db durability has been deliberately hardened (issues #30636, #45966, #50502) around synchronous=FULL, so flipping it is a production-affecting judgment for a human. RECOMMENDATION: adopt WAL+NORMAL for state.db message appends (keep FULL on the DELETE fallback path and for kanban.db, which is intentionally FULL), OR expose it as a config knob defaulting to FULL. Evidence: state-io finding F4.
