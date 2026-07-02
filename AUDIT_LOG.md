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
- none yet.
