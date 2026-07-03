# REVIEW_REPORT.md — independent adversarial review of "fabel-gap-checks"

**Reviewer:** a separate session ("fabel-review-check"), which did NOT do the audited work.
**Target:** branch `perf/backend-optimization-20260702` @ pre-review `7c1b90d50` (422-commit upstream
merge + 12 perf optimizations + gated items, deployed as v0.18.1 to the Maya VM).
**Method:** falsify every claim in `FABEL_GAP_CHECKS_WORKLOG.md` with real repros, close every confirmed
gap on the branch (one atomic commit each, tests never weakened), re-verify. Full ledger: `REVIEW_GAPS.md`.

> **Bottom line (the one question that matters):** Does the fabel-gap-checks body of work deliver
> "latest upstream + perf + gated, no behaviour regression, safely deployed"?
> **YES — but only after this review closed 11 real gaps, one of them a HIGH security regression that
> had shipped to the live customer VM.** The merge direction, perf survival, prompt-cache invariant, and
> deploy are sound; the failure mode was the *wholesale-restore* conflict-resolution tactic, which
> silently dropped genuine upstream bugfixes in two files. All 11 are now fixed and verified.

---

## 1. Verdict per dimension

| Dimension | Verdict | Evidence |
|-----------|---------|----------|
| **D1 merge-fidelity** | GAPS FOUND & CLOSED | 6 real upstream fixes dropped by "restore OC pre-merge X" (G1,G3,G5,G6,G7,G8). All re-applied. `M4` (the 5 hand-resolved perf-overlap files) verified CLEAN hunk-by-hunk. |
| **D2 perf-survival** | CLEAN (+2 test gaps closed) | `bench_ssl_context.py` asserts hold (load_verify_locations_calls=0, cert_sets_identical=True, 15/15 adversarial SSL checks); memoizers behave; G10/G11 added the missing real proofs. |
| **D3 invariant-integrity** | CLEAN | Prompt-cache marker placement byte-identical to upstream (LLM-2 only added a decision gate in `agent_runtime_helpers.py`); core tool schema did not grow (7 OC-extra tools all predate the merge). |
| **D4 suite-truth** | CLEAN (⊆ baseline) | Full suite via `scripts/run_tests.sh -j 6`. Failing-file set matches baseline **exactly** across all 3 buckets (18 failing-test + 1 passed-nonzero + 9 no-tests-ran). The one apparent extra — `test_ignore_user_config_flags.py` — was benchmark-env pollution (a stray untracked `cli-config.yaml` my own benchmark runs wrote to cwd); removed it → 11/11 pass. G3's fix confirmed: the "no tests ran" bucket is back to 9 (not 10). |
| **D5 config/dep** | CLEAN | `uv lock --check` OK; **no split pin** among 78 exact-pinned packages; aiohttp unified to 3.14.1 across core + every extra. |
| **D6 deploy-reality** | CLEAN | Maya (READ-ONLY): **0.18.1**, active, **NRestarts=0**, ~5h uptime, `/health` 200, central path no-auth `POST /api/sessions` → **401**. 0 tracebacks/crashes. |
| **/code-review (max)** | **PASS (SHIP ×3, 0 blocking)** | 3 fresh reviewers of this session's own 9 commits: security-correctness SHIP, test-integrity SHIP, upstream-faithfulness SHIP (all 6 hunks byte-faithful). Only 3 LOW notes (see §7). |

---

## 2. Confirmed gaps (all closed on the branch)

Each was independently reproduced with real command output before fixing, and each fix re-verified.

| ID | Sev | What the audited session dropped/missed | Fix commit |
|----|-----|------------------------------------------|-----------|
| **G1** | HIGH (security) | Upstream `54f32af4a` **debug-share consent gate** — the debug.py restore reverted it, so `oc debug share` uploaded PII-bearing logs to a PUBLIC paste service with no confirmation, even non-interactively. **This shipped to Maya as 0.18.1.** | `feffc4dcb` |
| **G2** | MED | Half-revert left a dead `--yes` flag whose `--help` promised a confirmation that no longer existed. | `feffc4dcb` (subsumed by G1) |
| **G3** | HIGH | Upstream deleted `test_xai_oauth_pkce_token_exchange.py` in the same commit as `test_auth_manual_paste.py`; only one was removed. The survivor errored at collection = a NEW failing file, falsifying "zero new failing files" (it hid in the un-enumerated "no tests ran" bucket). | `0e7edb4d8` |
| **G5** | HIGH | Upstream `8f2131190`: a `"(empty)"`-sentinel child was reported `status=completed`; bedrock/native-SDK delegation misrouted to `custom`/chat_completions (empty responses). | `d9d690251` |
| **G6** | HIGH | Upstream `6e369a376`: HEAD adopted the config migration that removes `max_async_children`, but the restored delegate still read only that key → background delegation cap silently fell to 3 even at `max_concurrent_children=15`. | `857d21285` |
| **G7** | MED | Upstream `5a6720b88`: `delegation.reasoning_effort: false` was coerced to `""` and ignored → children inherited the parent's thinking instead of disabling it (a token burner). | `66b925d68` |
| **G8** | MED | Upstream `3f2a56d1a`: delegate reverted to the stdlib non-daemon `ThreadPoolExecutor` at both the child-timeout wrapper and batch fan-out → a wedged child could block interpreter exit for 5+ min. | `3a777fa3d` |
| **G4** | LOW | Doc rot: comments referencing the removed `--manual-paste` / `manual:xai_pkce` flow. | `8da48ecd0` |
| **G10** | LOW | Perf commit `d8f523ed3` (httpx._main stub) shipped with no test, falsifying "each commit with its own tests". Behavior real; now guarded. | `2d41a9dcb` |
| **G11** | MED | The cited proof for the tool-discovery prefilter (`012bdaa7e`, "golden byte-identical") was **vacuous** — `dump_golden.py` runs the same prefilter, so it could not detect a bad prefilter. Added a real prefilter/full-parse equivalence test. | `78e4faaa4` |

**Common root cause (D1):** the "where OC keeps a feature upstream removed → keep OC's code+tests"
principle was sound, but applied as a *wholesale file restore* it also dropped upstream changes that were
orthogonal bugfixes (or, for G1, an upstream-*added* safety feature). Restoring `delegate_tool.py` and
`debug.py` wholesale reverted 5 real upstream fixes between them. The suites stayed green only because the
upstream regression tests were dropped alongside the fixes.

---

## 3. Open / gated (NEEDS HUMAN DECISION)

- **G9 (LOW, pre-existing — NOT a fabel-gap-checks regression):** `hermes_cli/auth.py`
  `resolve_gemini_oauth_runtime_credentials` raises `NameError` (`DEFAULT_GEMINI_CLOUDCODE_BASE_URL`
  undefined). It exists identically at the pre-merge tag and `oc-org/main`, has **zero callers**, and
  predates this merge — so it falsifies no worklog claim. **Investigated deeper (honest update):** upstream
  commit `7130d6086` *removed the whole google-gemini-cli OAuth provider* (#50492), and the constant went
  with it. But OC still ships a live `agent/gemini_cloudcode_adapter.py` plus sibling functions
  (`get_gemini_oauth_auth_status`, `login_gemini_oauth`), so google-gemini-cli is a **partially-present OC
  divergence**, not cleanly abandoned. That makes G9 a genuine **product-intent decision**, not a blind
  delete-or-define: removing the function may orphan an intended feature; defining the constant guesses a
  URL only you know. **This is the one item I am NOT closing by guessing** — it needs your call: (a) OC is
  keeping google-gemini-cli → define `DEFAULT_GEMINI_CLOUDCODE_BASE_URL` (I can wire it once you give the
  Cloud Code Assist base URL), or (b) OC is dropping it → remove the whole dead gemini-cli-oauth cluster to
  match upstream. Either is a ~15-min change once you decide.

---

## 4. False positives refuted (signal that the review was adversarial, not credulous)

- **P1 SSL** proposed nothing — the shared-context optimization survives the merge and behaves (verify=True
  → shared context by identity; verify=False → CERT_NONE; custom CA/SSLContext honored). CLEAN.
- **M4** (the 5 hand-resolved perf-overlap files) — every hunk accounted for; all divergence is
  OC-intentional (per-request overrides + upstream's `route=`, personas + `_sync_session_model_from_agent`,
  shared SSL when verify is True). No upstream logic missing. CLEAN.
- The prefilter optimization (G11) is itself **correct** — the gap was the missing proof, not a bug.
- **P5 event-loop / leak / watcher-supervision cluster** (the finder that died on the session limit,
  re-run directly here): 370/370 targeted tests pass; both self-caught-regression fixes are intact —
  `_supervised_tasks` is a set separate from `_background_tasks` (so scale-to-zero still suspends), and
  the `asyncio.to_thread` offloads survive in `api_server.py`. CLEAN.

---

## 7. Self-review of this review's own fixes (the /code-review max gate)

Three independent fresh-context reviewers audited this session's 9 commits and all returned **SHIP**
with **zero CRITICAL/HIGH findings**. They independently re-confirmed the consent gate blocks both upload
paths, the delegate caps/routing/reasoning fixes behave, every re-applied hunk is byte-faithful to its
upstream commit, and the new regression tests are non-vacuous (proven to fail under simulated pre-fix
logic). Three LOW notes, none blocking, none requiring a change:

- **Unused `ThreadPoolExecutor` import in `delegate_tool.py`** after the G8 daemon swap. **Kept
  deliberately:** `upstream/main` keeps this exact import unused too (verified), so removing it would be a
  gratuitous divergence from upstream — the opposite of this mission's goal. HEAD now matches upstream
  byte-for-byte here.
- **A few companion consent/async tests are non-discriminating** (pass with or without the fix). These are
  upstream's own ported happy-path tests; the *discriminating* tests (`test_aborts_on_user_decline`,
  `test_non_interactive_requires_yes`, the stale-key and follows-mcc async tests, the empty-sentinel /
  bedrock / reasoning tests) do fail under pre-fix logic and are present. Coverage is genuine.
- **G8 daemon swap has no dedicated daemon-ness unit test** — the mechanism is covered by the existing
  `tests/tools/test_daemon_pool.py`; I proved `.daemon=True` inline. A coverage note, not a defect.

## 5. Reproduce this whole verification

```bash
cd /Users/saksham/Vscode/OpenComputerV2/OpenComputerV2-perf
git grep -c "^<<<<<<< "                                  # 0 conflict markers
git rev-list --left-right --count HEAD...upstream/main   # N 0 (0 behind upstream)
uv lock --check                                          # dep lock consistent
.venv/bin/pytest tests/hermes_cli/test_debug.py tests/tools/test_delegate.py \
  tests/tools/test_registry.py tests/test_hermes_bootstrap.py -q   # all gap regressions
scripts/run_tests.sh -j 6                                # full suite; failing-file set ⊆ baseline
ssh root@100.124.164.84 'python3 -c "import importlib.metadata as m; print(m.version(\"hermes-agent\"))"'  # 0.18.1
```

---

## 6. The 2–3 spot-checks that settle the YES/NO

1. **`oc debug share` now refuses to upload without consent** (was the live security regression):
   non-interactive → `SystemExit(1)`, 0 uploads; interactive "n" → aborts, 0 uploads. `feffc4dcb`, 98 tests.
2. **Delegation caps + routing behave**: `max_concurrent_children=15` is honored for background work;
   bedrock routes through the runtime resolver; `reasoning_effort:false` disables child thinking. `857d21285`/`d9d690251`/`66b925d68`.
3. **Maya is genuinely stable**, not just at t+12s: 0.18.1, 0 restarts, ~5h uptime, no crashes. `D6`.
