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
- none yet; populated by Phase B investigation.

## NEEDS HUMAN DECISION
- **SIO-F4 (state.db `PRAGMA synchronous=NORMAL`)** — DEFERRED from the loop as a durability Gate. Setting synchronous=NORMAL on the WAL state.db removes a per-commit fsync (real VM latency + disk-wear win) and is SQLite's recommended production setting, but it trades commit-level durability: a power loss / launchd system shutdown may roll back the last commits since the previous checkpoint (up to `_CHECKPOINT_EVERY_N_WRITES`=50 writes). It is NOT corruption (the macOS `_apply_macos_checkpoint_barrier` `checkpoint_fullfsync=1` still barriers the checkpoint image). state.db durability has been deliberately hardened (issues #30636, #45966, #50502) around synchronous=FULL, so flipping it is a production-affecting judgment for a human. RECOMMENDATION: adopt WAL+NORMAL for state.db message appends (keep FULL on the DELETE fallback path and for kanban.db, which is intentionally FULL), OR expose it as a config knob defaulting to FULL. Evidence: state-io finding F4.
