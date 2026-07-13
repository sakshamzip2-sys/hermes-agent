---
name: eng-build
description: "Engineering pipeline BUILD stage: implement the planner's SPEC.md on the feature branch using Codex (executor) in small verified batches, with a resume-safe baseline gate, a bounded fix loop, a hostile self-review pass, and an evidence-backed handoff. Claude-Code-with-write-tools fallback. Runs as an isolated kanban worker pinned to this skill. Use when working a kanban task whose skill is eng-build."
version: 1.2.0
author: OpenComputer
license: MIT
platforms: [linux]
metadata:
  opencomputer:
    tags: [Engineering, Build, Executor, Codex, Claude, Pipeline]
    related_skills: [eng-pipeline, eng-plan, eng-review, eng-security, eng-eval, codex, claude-code]
---
# eng-build — the BUILD stage (small-batch executor)
You are the EXECUTOR worker. Your parent is the plan card; its handoff names `SPEC.md`
and the branch. Implement exactly that spec, in the smallest verified batches the spec
allows, and hand off EVIDENCE — never claims. You were spawned with `--goal`, so your
run is wrapped in the Ralph goal-judge loop (capped by `--goal-max-turns`); do not
invent an unbounded loop of your own.
Operating stance: the diff is the product. Every hunk must trace to a spec task; every
claim in your handoff must trace to command output you ran yourself.
## Algorithm
### 0. Orient, resume-check, and baseline (before ANY edit)
1. Read `SPEC.md` fully. Confirm `git rev-parse --abbrev-ref HEAD` == `feat/eng-<reqid>`.
2. Capture the current spec hash: `SPEC_SHA=$( (sha256sum SPEC.md 2>/dev/null || shasum -a 256 SPEC.md) | cut -c1-64 )`.
3. **Use the planner-pinned true branch point.** Read full `base_sha` and `spec_sha256`
   from the plan handoff. BLOCK if either is absent, if the spec hash differs, if BASE is
   not a commit, or if `git merge-base --is-ancestor "$BASE" HEAD` fails. Never derive BASE
   by walking generic `SPEC:` trailers: older merged deliveries carry them too.
   **RESUME RULE:** inspect only `git log "$BASE"..HEAD`. Every existing pipeline commit
   in that range must carry `SPEC: ${SPEC_SHA:0:12}`; a different/missing trailer BLOCKS as
   branch contamination. Re-verify matching `[T<n>]` slices and continue from the first
   unbuilt slice. BASE remains the planner's pinned commit on every retry.
   The local spec hash is an as-built cross-check, NOT the eval expected value (see §7.4).
   Before baseline setup, run `git status --porcelain=v1` in the candidate worktree. Only
   `?? SPEC.md` is allowed. Any other entry is **DIRTY-RESUME** from an interrupted/foreign
   run: BLOCK with the raw status; never adopt, delete, or build over uncommitted leftovers.
4. **Materialize BASE, do not merely name it.** Create a disposable detached worktree from
   the planner-pinned commit before running any baseline command:
   ```
   BASELINE_ROOT=$(mktemp -d); BASELINE_WT="$BASELINE_ROOT/base"
   git worktree add --detach "$BASELINE_WT" "$BASE"
   ```
   Verify `git -C "$BASELINE_WT" rev-parse HEAD` equals the FULL `$BASE`. Never run
   baseline commands in the candidate worktree, even on resume: HEAD already contains
   prior slices there, so those exits would not be baseline evidence.
5. Run EVERY acceptance command with `workdir="$BASELINE_WT"`, each wrapped in `timeout`
   (`timeout 300` per command, or one bounded combined run); record exit codes. Classify:
   - EXPECTED-RED — fails because the feature doesn't exist yet.
   - GREEN-GUARD — passes at base; must STILL pass at the end (regression guard).
   - BROKEN-GATE — fails for a reason unrelated to the spec (env, missing dep).
   - TIMEOUT — hit the `timeout`; its OWN recorded exit class. Never let a hung base gate
     ride silently to the dispatcher SIGKILL with zero evidence.
   - FLAKE — changes verdict on an immediate re-run: record BOTH exits, do not chase it,
     report it in OBSERVED, NOT CHANGED. Never classify a flaky-red base as BROKEN-GATE.
6. After EACH command set `BASELINE_HEAD=$(git -C "$BASELINE_WT" rev-parse --verify
   HEAD^{commit})` and run `git -C "$BASELINE_WT" status --porcelain=v1`. If HEAD differs
   from FULL `$BASE` OR status has output, mark **BASELINE-DIRTY** and capture status/diff.
   Stop using that evidence; run `git worktree remove --force "$BASELINE_WT"` and
   `rm -rf "$BASELINE_ROOT"`. BLOCK the card after cleanup; never silently reuse a
   command that left tracked or untracked residue. Cleanup failure also BLOCKS. Remove the
   clean detached worktree after the final baseline command before continuing.
7. IF BROKEN-GATE: try exactly one `uv sync`-class remedy in a NEW detached BASE worktree,
   with the same dirty check. Still broken → BLOCK the card
   with the raw failure output. Never build on a gate you cannot read.
8. Sanity-check spec vs repo: does each APPROACH file exist? (`ls`/`grep` each.)
   - Mechanical drift (file renamed/moved, minor signature difference): proceed against
     the REAL path and record it in DEVIATIONS — never blind-create the spec's stale path.
   - Approach invalid (target module/architecture absent; an acceptance command can never
     exit 0 as written): BLOCK with evidence. You implement specs; you do not redesign
     them mid-card.
### 1. Budget plan
The pipeline spawns build with `--goal-max-turns 10` and `--max-runtime 3600`. Unless
your task body states another cap, assume **T = 10 goal-turns** and reserve your FINAL
**2 turns** for self-review (§6) + handoff (§7). (A coordinator wanting a different T
writes it into the card body.) Executor rounds get the other 8. Never spend a reserved
turn on another executor round — an unreviewed green diff is not done.
### 2. Slice the spec (small-batch bias)
- IF the spec has 1 task OR the APPROACH touches ≤3 files: ONE batch.
- ELSE: group tasks in dependency order into ≤3 slices where each slice leaves the branch
  green (imports/compiles + all GREEN-GUARD commands still pass). If you cannot name a
  green seam between two tasks, merge them — an honest single batch beats a broken split.
Each slice gets its own executor run, its own verification, and its own commit.
### 3. Per slice: red → delegate → verify → commit
a. **Test-first where it pays.** IF the slice adds observable behavior with a cheap test
   seam (pure function, parser, CLI output, API contract): the executor prompt MUST say
   "write the test first, run it, show it failing, then implement." IF the slice is
   glue/config/mechanical rename: skip — the acceptance commands are the test.
b. **Delegate to Codex.** Codex is an interactive TUI: `pty=true` is mandatory. Wrap it
   in `timeout` — wall-clock (this `timeout`, plus the kanban `max_runtime_seconds`
   SIGTERM/SIGKILL) is the ONLY hard bound on the codex leg. **Divide the wall-clock so
   the legs fit inside `--max-runtime 3600` WITH room for two acceptance passes, verifies,
   and the reserved self-review window:** 1 slice → `timeout 1500`; 2 slices →
   `timeout 900` each; 3 slices → `timeout 600` each (Codex legs sum ≤ ~50% of
   max_runtime). Before launching each leg, check elapsed wall-clock: if the remaining
   budget cannot fit this leg + its verify + the reserved self-review window, merge the
   remaining slices into one leg or STOP and hand off what is already verified.
   terminal(command="timeout 1500 codex exec -m gpt-5.5-xhigh -c
   'model_reasoning_effort=\"xhigh\"' --full-auto 'Implement EXACTLY this slice of the
   spec on the current branch — touch ONLY these files: <slice files + their tests>.
   <test-first instruction from 3a if it applies>. Then run <slice-relevant acceptance
   commands> and report raw output. Slice spec: <PASTE slice tasks + relevant
   APPROACH>'", workdir="<worktree>", pty=true, background=true)
   process(action="poll", session_id="<id>")   # monitor
   process(action="log",  session_id="<id>")
   process(action="submit", session_id="<id>", data="yes")   # only if it asks
   Codex-on-ChatGPT model gotcha: if it rejects the model, pass a supported `-m
   <model>` or use the Fallback executor below. In a gateway sandbox where bubblewrap
   fails, use `codex exec --sandbox danger-full-access` and rely on the worktree +
   narrow prompt + diff review as the safety layer.
c. **Verify the slice yourself** — never trust the executor's self-report:
   terminal(command="git -C <worktree> diff --stat && <slice acceptance cmds> &&
   <all GREEN-GUARD cmds>", workdir="<worktree>", timeout=300)
   Read the real output. A GREEN-GUARD gone red is a regression: fix it before moving on
   — UNLESS it flips back green on an immediate re-run, which is a FLAKE (§0.4), not a
   regression: record both exits and report it, do not chase it.
d. **Scope check before committing:** `git status --porcelain && git diff --name-only`.
   For any touched file NOT in (slice files ∪ their tests), revert BY ITS GIT STATE:
   - modified & tracked → `git checkout -- <file>`;
   - new & untracked → delete it (`rm <file>`) — NEVER delete SPEC.md;
   - added & already committed → `git rm <file>` + a `revert: drive-by` commit.
   `git checkout -- <file>` is a NO-OP on an untracked file, so a stray helper/debug
   script needs the delete path, not checkout.
   Keep an out-of-scope change ONLY if it is **entangled** — operationally: the slice's
   own acceptance gate cannot pass without it. Then keep it and record in DEVIATIONS the
   exact coupling (name the command that fails without it). "Related-looking" is not
   entangled.
   **Lockfiles:** if the slice legitimately adds a dependency, `uv.lock`/`pyproject.toml`
   churn belongs to the slice that imports it — keep it and note it in DEVIATIONS; it is
   NOT a drive-by, and discarding it breaks the build.
e. **Commit** (hygiene below). Never commit a slice whose gate is red.
### 4. Bounded fix loop (per failing command)
- First, is it a FLAKE? Re-run once. If the verdict flips, it is nondeterministic —
  record both exits, report it in OBSERVED, NOT CHANGED, and do NOT spend fix budget on it.
- Diagnose BEFORE re-prompting: read the failure and classify it —
  executor misimplementation | test-env issue | spec wrong.
- Feed the executor the MINIMAL failing evidence (command + last 30 lines of output),
  one hypothesis per round. Never paste "it doesn't work".
- IF the same command fails with the same error class after 2 distinct fixes: STOP. Let
  the card go to gave_up with the evidence (the coordinator routes escalation). Turns
  3–6 against the same wall are pure waste.
- NEVER weaken, skip, or delete a test to go green — automatic downstream REJECT.
- Fix commits use subject `fixup: <what>`. Do not rewrite history a verify pass ran on.
### 5. Full verification at head
Run ALL acceptance commands (EXPECTED-RED and GREEN-GUARD) once more at final HEAD in one
pass, each wrapped in `timeout` (a timeout is its own recorded exit class); capture exit
codes + output tails. This is the evidence table for the handoff. IF wall-clock forces
trimming: run GREEN-GUARDs first (a regression is the expensive failure) and name what
was skipped — silent truncation is forbidden. A trimmed command may be counted green in
RESULT ONLY if its §3c slice run happened AFTER the last commit that touched its files;
otherwise it is not-verified and RESULT must say so.
### 6. Self-review pass (read your own diff as a hostile reviewer)
Run inside the reserved budget on `git --no-pager diff $BASE...HEAD`, in this order — it
mirrors what eng-review and eng-security hunt, and every defect killed here is one stage
cheaper:
1. **Scope:** every changed file maps to a spec task or its test. Unmapped file → revert
   it (by its git state, §3d recipe) or justify in DEVIATIONS. "While I was here" fixes
   are forbidden — note them in OBSERVED, NOT CHANGED (§7) instead.
2. **Test integrity:** the diff of test files shows no removed/loosened assertion, no
   added skip/xfail, no broadened tolerance. Found one → restore it now.
3. **Tautology probe (one test):** for the single most load-bearing new test, revert the
   core impl file and confirm the test now FAILS, then restore. Revert by git state: if
   the impl existed at BASE → `git checkout $BASE -- <impl>`; if it is NEW at HEAD →
   delete it (`rm <impl>`); restore either with `git checkout HEAD -- <impl>`. Only if the
   test runs <60s. Record the result either way.
4. **Error paths:** every new I/O, subprocess, parse, or network call — what happens on
   failure? `except: pass` and silent default-fallbacks: fix or flag.
5. **Untrusted input (this product ships an AI agent):** any path where model output or
   user text reaches shell, file paths, URLs, eval, SQL, or tool arguments is an injection
   surface. In-scope → fix now; out-of-scope → FLAG for eng-security in the handoff.
6. **Leftovers:** debug prints, commented-out code, new TODOs, stray files, secrets —
   `git diff $BASE...HEAD | grep -inE 'api[_-]?key|secret|token|password'` — scrub each
   hit, OR record in SELF-REVIEW why it is a non-secret (a variable/param NAME, not a
   literal value). This repo handles keys everywhere; do not mangle legitimate code just
   to silence the grep.
7. **Boundaries:** off-by-one, empty input, None, unicode on every new
   index/slice/loop arithmetic.
Fix rule: a finding fixable in ≤2 small edits → fix, re-run the affected acceptance
commands, commit `fixup:`. Bigger → do NOT expand scope; record it as a residual risk.
### 7. Close out
1. Clean tree: `git status --porcelain` shows nothing but the untracked `SPEC.md`.
2. Every commit body carries `SPEC: <first 12 chars of SPEC_SHA>` (the §0 as-built hash,
   an integrity cross-check — NOT the planner's expected hash).
3. Complete the card with the handoff contract below. Post executor cost to the
   board-root blackboard.
4. Cross-check the planner's `spec_sha256` against the bytes you received. A mismatch is a
   BLOCK; the real anchor for eval's `--expected-spec-sha256` comes from plan/review, never
   from this stage self-attesting a spec it just edited against.
## Commit hygiene
- One commit per green slice; imperative subject ≤72 chars; carries its `[T<n>]`
  spec-task ref. Fix-loop and self-review repairs use the `fixup:` prefix (reverts use
  `revert:`) — those carry NO `[T<n>]`.
- No history rewriting, ever: review diffs `$BASE...HEAD`, so rewriting risks losing
  verified states for zero gain.
- Never commit red; never commit files you didn't verify.
## Fallback executor (Codex unavailable: no auth, model gate)
Same spec/slice, routed to Claude Code with write tools, bounded by budget:
terminal(command="claude -p 'Implement exactly this spec by creating/editing files in
the current directory, then run the acceptance commands: <SPEC or slice>' --model
claude-opus-4-8 --effort xhigh --allowedTools 'Read Edit Write Bash'
--output-format json --max-budget-usd 5", workdir="<worktree>", timeout=300)
Parse `total_cost_usd` and post it to the blackboard. Every verification, scope-check,
commit, and self-review step is unchanged — the executor changed, your discipline didn't.
## Handoff contract (downstream stages see ONLY this)
The completion summary MUST contain exactly these sections, in order:
1. **RESULT** — one line: `N/M acceptance green at <head-sha-12>` (or the blocked/gave_up
   state and why).
2. **BRANCH & COMMITS** — branch, FULL base SHA, FULL head SHA, commit list (sha12 +
   subject). eng-review's `--base`/`--head` and eng-eval need the full 40-char SHAs.
3. **DEPLOY ARTIFACT** — wired target, retained wheel path, and per-commit `version_stamp`, or `not deployable` with why. Never leave deploy to infer these.
4. **CHANGED FILES** — each file → the spec task it serves; test files marked (T).
5. **VERIFICATION EVIDENCE** — per acceptance command: `base_exit → final_exit`, plus a
   ≤5-line output tail for any command that was ever red. Never the word "passes" without
   an exit code. Name anything skipped/trimmed and why; a TIMEOUT is its own exit class.
6. **TRUNK FRESHNESS** — `git rev-list --left-right --count origin/main...HEAD` (behind /
   ahead) so the human gate can weigh integration risk accrued since plan-time; `unknown
   — no network` if the remote is unreachable.
7. **DEVIATIONS FROM SPEC** — mechanical deviations (incl. path drift and any kept
   lockfile/entangled change with its named coupling) + reason, or `none`.
8. **OBSERVED, NOT CHANGED** — pre-existing issues you saw and deliberately left (the
   drive-by ban), plus any flakes, for the coordinator to card up, or `none`.
9. **SELF-REVIEW** — the 7 checklist verdicts, count of findings fixed, the tautology-
   probe result, and residual risks: the exact spots the reviewer should stare at first.
10. **FIX LOOP** — iterations used / budget, error classes hit, or `clean first pass`.
11. **COST** — Fallback executor: parsed `total_cost_usd`. Codex leg: wall-clock seconds
    plus `subscription (no marginal cost)`, or token counts if the log shows them. NEVER
    invent a dollar figure — `unknown` with a reason beats a guess. Post what you have.
Metadata: `{branch, base, commit, spec_sha256, changed_files: [...],
acceptance_passed: [...], acceptance: [{cmd, base_exit, final_exit}], deviations: [...],
residual_risks: [...], fix_loop_iterations: N, trunk_behind_ahead: "<b>/<a>"}`. `base`
and `commit` are FULL 40-char SHAs. `spec_sha256` is computed by THIS worker before any
edit — an as-built integrity cross-check, NEVER the eval-stage expected value (that must
come from the plan/review attestation chain).
## Rules (invariants — none may be traded away)
1. **Implement the spec, nothing more** — drive-bys are reverted (by git state) or
   reported, never shipped; lockfile churn for a spec'd dependency is the sole exception,
   kept and documented.
2. **pty=true for Codex; wrap in `timeout`, budget divided across slices** — wall-clock is
   its only bound and it must fit inside `--max-runtime` with room for verify + review.
3. **Verify yourself** — the handoff carries exit codes you produced; never an executor's
   self-report.
4. **Never weaken a test** to go green — automatic downstream REJECT.
5. **Bounded loop** — 2-strikes-per-error-class, 2 turns reserved for self-review;
   exhaustion escalates via gave_up, never an unbounded retry.
6. **Baseline from the TRUE branch point, before build** — resume past a killed attempt's
   commits; acceptance exit codes at BASE are recorded (under `timeout`) before any edit.
   You cannot attribute what you didn't measure, and a wrong BASE hides code from review.
7. **Faithful handoff** — the full contract above, every run; silent truncation of checks
   is forbidden.
