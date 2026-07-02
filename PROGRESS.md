# PROGRESS.md: Backend Optimization Run 2026-07-02

## Verbatim anchor (frozen, never edit)
User mission: "You are a senior performance engineer optimizing a large backend AI-agent codebase (a private fork of an existing agent framework). Your job is to make it faster, cheaper, and leaner, without changing observable behavior or output quality. You work autonomously but under hard safety rails, and you prove every claim with numbers, not vibes." Goal directive: "do not stop untill you have done everything and you have absolutly nothing pending left do this now".
Skills invoked by user: superpowers:using-superpowers, max-eval, godmode, max-effort. Ultracode on for this turn.

## Frozen goal
Make the OpenComputerV2 backend (hermes-agent fork) measurably faster, cheaper, and leaner with zero observable behavior change, via small verified commits on an isolated branch, with production VMs treated as strictly read-only.

### Success criteria and proofs
1. Quality harness exists and passes at baseline. Proof: benchmarks/baseline/* artifacts plus recorded full-suite result.
2. Each accepted change is one atomic commit with a measured neutral-or-better delta on its target metric and no regression elsewhere. Proof: commit messages with numbers plus runs/<iter>/ evidence files.
3. Zero behavior change. Proof: golden outputs byte-identical after approved normalization; full suite has no NEW failures vs baseline; ruff blocking gate green; ty diagnostics not worse than baseline.
4. Deliverables complete: findings/SUMMARY.md, IMPLEMENTATION_PLAN.md, AUDIT_LOG.md, OPTIMIZATION_REPORT.md, NEEDS HUMAN DECISION list. Proof: files exist with real content.
5. A fresh-context reviewer (not the maker) issues SHIP on the final diff vs oc-org/main, and answers yes to the out-of-band question "does this solve the user's stated problem". Proof: verdict quoted in OPTIMIZATION_REPORT.md.

### Constraints
- Production VMs (Maya 100.124.164.84, LMI 100.119.37.107, Sameeksha 100.87.192.67): SSH strictly read-only. No edits, restarts, installs, deploys, writes, no reading secret files.
- All edits happen only in worktree OpenComputerV2-perf, branch perf/backend-optimization-20260702. The main checkout (dirty, on a stale feature branch) is never touched.
- No push to any remote during this run. No deletion of code or dependencies, no infra/auth/API-contract changes: those become NEEDS HUMAN DECISION items with recommendation, diff, benefit, risk.
- One change per iteration; revert on red; never weaken, skip, or delete a test to make it pass.
- Sacred product invariants (AGENTS.md): never break per-conversation prompt-cache stability; never grow the core tool schema.

### Budget guard
Hard cap 40 loop iterations (master prompt). Stop early when plan is empty or only gated items remain. Stall rule: 2 iterations without verified improvement routes to test-and-debug methodology, then escalates. Investigation fan-out: max 8 read-only agents, depth 1 (subagents never spawn subagents).

## Kernel (immutable)
1. Anchor: measure against the verbatim mission above, never a drifted restatement.
2. The maker never grades: final certification runs in a separate fresh-context agent.
3. Evidence, not assertion: every claim carries a real command and its real output.
4. Stop for the irreversible and when stuck; everything logged and reversible.

## Loop design (authored for this run)
Phase A: inventory + baseline (inline; importtime, CLI cold start, gateway boot-to-ready, endpoint latency, golden captures, full suite in background).
Phase B: parallel read-only investigation (Workflow, 8 areas, each writes findings/<area>.md, returns structured summary).
Phase C: consolidate into findings/SUMMARY.md + IMPLEMENTATION_PLAN.md ranked by impact divided by risk.
Phase D: serial optimization loop, one task per iteration: implement minimal change, verify (targeted tests via scripts/run_tests.sh + ruff + micro-benchmark before/after), commit with measured delta or revert.
Phase E: final gates: full suite, ruff, ty diff-parity, golden diff, fresh-context reviewer + out-of-band gate (2 rounds max).
Phase F: OPTIMIZATION_REPORT.md and final user report.
Riskiest unknown attacked first: whether the full suite passes clean locally on oc-org/main (it is the exit gate; if not clean, Finding #1 and tolerance becomes "no NEW failures vs baseline").

## Decisions
- D1: Worktree cut from oc-org/main @ f602ddb4b, not local HEAD eb709f1ad. Local branch is stale (1 ahead / 18 behind main); production deploys track oc-org/main. Master prompt said current HEAD; the intent (optimize what production runs) wins. Logged as deviation.
- D2: VM evidence collected once, read-only, into benchmarks/baseline/vm-observations.md. Only the orchestrator touches SSH; investigation agents receive the notes file.
- D3: Per-iteration gate = targeted test files via scripts/run_tests.sh + ruff check + relevant micro-benchmark. Full suite only at baseline and final gate (337 min serial; run with -j parallelism in background).
- D4: Investigation agents run at effort=high (breadth scanning); final verification inherits session effort. All agents stay on the session model per standing rule (never opus).

- D5: Benchmark discipline. First boot of a fresh HERMES_HOME provisions default skill packs (writes 100+ files) and is NOT the prod-restart metric; warm boot is. Bench sandboxes moved outside the repo after the first run polluted the worktree (fixed, artifacts purged). Machine-load contention: full suite at -j6 inflates absolute timings (empty-home boot 4.42s quiet vs first-boot 23.2s / warm 8.4s under load); every accepted perf delta must be measured before/after under matched conditions, boot metrics re-baselined on a quiet machine before judging any boot-affecting change.
- D6: Gates recorded. ruff baseline on clean tree (see iteration log; diff-parity gate). ty baseline 13513 diagnostics with a partial fatal (advisory; gate = no new diagnostics in touched files). Auth for api_server: Authorization Bearer works against a warm home; 401 on empty first boot (mechanism to be explained by api-hotpath agent).

## Iteration log (iter | task | result | evidence)
- 0 | Setup: skills loaded (godmode, max-eval, max-effort), worktree created from oc-org/main f602ddb4b, Maya observed read-only | OK | benchmarks/baseline/vm-observations.md
- 0.1 | Baseline captured: imports (cli 76ms, gateway.run 145ms, run_agent 540ms), CLI help 175ms median, gateway empty-home 4.42s/147.6MB quiet; first-boot 23.2s/217MB and warm-boot 8.4s/247MB under -j6 load; /health p50 0.79ms quiet; model_availability p50 65ms warm-under-load | OK | benchmarks/baseline/*.json
- 0.2 | Baseline contamination found and fixed: bench sandbox provisioned skills INTO repo; scripts repointed to tempdir, artifacts purged, ruff re-baselined | OK | benchmarks/bench_*.py
- 0.3 | Full suite baseline launched in background (-j6, scripts/run_tests.sh); ty baseline done (13513) | RUNNING | scratchpad/full_suite_baseline.log
- 0.4 | Investigation fan-out launched: 8 read-only agents via Workflow wf_163c6869-589 | RUNNING | findings/*.md when done
