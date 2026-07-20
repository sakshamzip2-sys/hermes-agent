# ADR 0001 — Engineering Agent: Board-of-Record, Two Membranes

**Status:** Accepted · **Date:** 2026-07-05 · **Deciders:** Phase-1 synthesis (3 champions + adversarial red-team, converged and independently receipt-verified) · **Installed reality:** hermes-agent fork 0.18.7 @ d58c5b38e

> Load-bearing receipts re-verified against the live tree before acceptance: dispatcher spawn query requires an assignee (`kanban_db.py:7090`) and parks unassigned ready cards in `skipped_unassigned` (`:5703`); `complete_task` accepts ready-without-claim (`:3984-3999`); permission precedence is deny > allow > plan-mode > ask at the central pre-tool-call gate (`hermes_cli/config.py:2484-2501`); the dispatcher injects a per-assignee `HERMES_HOME` on spawn (`kanban_db.py:7690-7700`); all `oc kanban create` flags used by the v1 graph writer exist (`--parent/--workspace/--branch/--skill/--max-runtime/--max-retries/--goal/--goal-max-turns`, `hermes_cli/kanban.py:305-365`).

## Context

The build brief (`eng-swarm-run/BRIEF.md` §4) specifies a multi-agent software pipeline under a new `engineering` profile: Hermes coordinates; Claude Code plans/reviews/grades; Codex builds; a human gates production deploy; a monitor closes the incident loop. Phase 0 (`docs/capabilities-report.md`) audited the installed 0.18.7 tree and found the brief's assumed substrate partly fictional: **nested sub-profiles do not exist** (profiles are strictly flat, `hermes_cli/profiles.py:37,1831`), the **Hermes Action Bridge has zero footprint** anywhere in the workspace, `/handoff` moves a session between platforms rather than between agents, and there is no single "Outcomes/grader" feature — the independent verifier is a composition of the goal judge (separate aux-model context, `hermes_cli/goals.py:887`) and the deterministic `plugins/oc_orchestrator/verify.py` doctrine. Per brief §8, **the installed version wins**, so all three Phase-1 champions were re-seated on what actually ships: the kanban board (dispatcher-in-gateway, per-task worker spawn with a full per-profile env membrane, `hermes_cli/kanban_db.py:7674-7776`), the profile-template membrane system, the terminal/process CLI-spawn pair, and the proven `profile_templates/coding/` PLAN→EXECUTE→VERIFY router.

Three champions were debated: **A** (Board-of-Record — one membrane, per-request kanban board, dispatcher-spawned stage workers), **B** (Foreman — one profile, one coordinator session driving seven stage skills), **C** (Sibling Guild — five role profiles over the kanban bus). A red-team then attacked all three with code-verified receipts. Its findings were decisive: A's gate claim was overstated (one shell command from any worker could complete the approval card — `complete_task` accepts ready-without-claim, `kanban_db.py:3984-3999`, and the ownership guard covers only the tool path, `tools/kanban_tools.py:135-165`); C's born-blocked gate **cannot be built** (no creation path yields status=blocked; `block_task` only transitions running/ready→blocked, `kanban_db.py:4547-4556`) and would silently auto-deploy; B's single-session spine loses the deploy handoff after human unblock ('unblocked' is intentionally silent, `gateway/kanban_watchers.py:416-423,508`) and its coordinator holds the very unblock tool that opens its own gate (`kanban_tools.py:82-93,144-157`). This ADR records the converged merge: **A's skeleton + C's credential membrane (at two profiles, not five) + B's permissions second lock**, plus six mandatory hardening patches.

## Decision

One work request = one SQLite kanban board `eng-<reqid>` carrying an 8-card parent-linked stage graph: **plan → build → review → security → eval → deploy-approval (UNASSIGNED) → deploy-execute → monitor**. The gateway dispatcher (`kanban.dispatch_in_gateway`, default true, `hermes_cli/config.py:2653`) promotes each card when its parents are done (`recompute_ready`, `kanban_db.py:3287`) and spawns a **fresh isolated worker process** per stage — `oc -p <assignee> chat -q "work kanban task <id>"` with the assignee profile's HERMES_HOME, `HERMES_KANBAN_TASK`, board/DB env pinning, worktree `TERMINAL_CWD`, and goal-mode caps injected (`kanban_db.py:7674-7776`). Two membranes own the cards: `engineering` (coordinator + plan/build/review/security/eval) and `engineering-ops` (deploy-execute + monitor — the **only** home whose `.env` holds prod credentials). The stage graph is written by the coordinator's `eng-pipeline` skill as `oc kanban create --parent` chains (all flags verified, `hermes_cli/kanban.py:305-365`) — **zero new core code in v1**.

### Role map

| Role | Card / membrane | Mechanism | Caps | Receipts |
|---|---|---|---|---|
| Coordinator | (no card) `engineering` | Creates the board graph via `eng-pipeline` skill; receives wake events; routes escalations; never codes | spend_limits.{session:10,daily:50}_max_usd; `kanban.auto_decompose:false`; dispatch `--max 3 --failure-limit 2` | kanban.py:643-645; kanban_watchers.py:508; cli-config.yaml.example:1076-1084 |
| Planner | `plan` card, `engineering`, `--skill eng-plan` | Fresh worker spawns read-only `claude -p --allowedTools 'Read Glob Grep' --output-format json --max-budget-usd 2 --no-session-persistence`; writes SPEC.md (tasks + acceptance commands + approach) into the worktree; NOT `--permission-mode plan` (report §2.8) | max_runtime 1200s; budget $2; terminal 180s; retries 2 | coding/skills/swe-delegation/SKILL.md:64; phase0-workers Q3 |
| Executor | `build` card, `engineering`, `--skill eng-build --goal --goal-max-turns 10 --branch feat/<id>` | `timeout 1500 codex exec --full-auto` (pty+background, `process` poll/kill); Claude-write-tools fallback (`--max-budget-usd 5`); goal-judge wrap via HERMES_KANBAN_GOAL_MODE | goal_max_turns 10; max_runtime 3600s SIGTERM→SIGKILL (kanban_db.py:6091); `timeout` wrapper (codex has NO native caps); retries 2 → gave_up (kanban_db.py:3263) | kanban_db.py:7742-7745; codex/SKILL.md:143 (pty mandatory) |
| Reviewer | `review` card, `engineering`, `--skill eng-review` | Fresh worker launches the candidate-bound dynamic review workflow described by ADR 0003; independent file reviewers, adversarial verifiers, and a held-out synthesizer produce an attested receipt; fail ⇒ kanban_block + wake | max_runtime 900s; workflow budget $8; retries 2 | ADR 0003 dynamic review subgraph; `scripts/eng_review_workflow.py` |
| Security | `security` card, parent=review, `--skill eng-security` | Same candidate-bound workflow with the security lens and independent adversarial verification; receipt is required by evaluation and release | max_runtime 900s; workflow budget $10; retries 2 | ADR 0003 dynamic review subgraph; `scripts/eng_review_workflow.py` |
| Evaluator | `eval` card, parent=security, `--skill eng-eval --goal --goal-max-turns 6`, **different model pin** | Re-runs the deterministic gate ITSELF: `scripts/eng_verify.sh` (hash-freeze, tests-unchanged diff, planner's acceptance commands, `scripts/run_tests.sh <changed> -q && uv run ruff check <changed paths>` — proven <1s); fills criteria matrix from SPEC.md; graded by separate aux-model goal judge | goal_max_turns 6; max_runtime 1200s; regen cycles ≤2 (deterministic board count via `oc kanban list --json`) | oc_orchestrator/verify.py:3,16; goals.py:887,195; phase0-testing.md:72-84 |
| Deploy | `deploy-approval` (NO assignee) + `deploy-execute` (`engineering-ops`, `--skill eng-deploy`) | See Human gate below; execute runs ONE allowlisted deploy script | max_runtime 900s; retries 1 (no auto-retry) | kanban_db.py:5703,7090-7094,3984-3999 |
| Monitor | `monitor` card, `engineering-ops`, `--skill eng-monitor` | Bounded soak: `/health` + `/health/detailed` (api_server.py:7392-7393) + process-registry watch_patterns w/ circuit breaker (process_registry.py:228); failure ⇒ kanban_create incident chain; conditional cron re-arm (only when deployed_sha newer than last soak) | soak = max_runtime 1800s; incident cap 2/component/24h on board-root blackboard | monitor_manager.py:1; kanban_swarm.py:222-266; cron/jobs.py:620 |

### Loop families (all bounds engine-side; named escalation targets)

1. **Executor fix loop** (codex implement→test→fix): goal_max_turns=10 (DB column → env, `kanban_db.py:7742-7745`) · max_runtime_seconds=3600 with SIGTERM→SIGKILL (`enforce_max_runtime`, :6091) · per-invocation `timeout 1500` (the ONLY codex bound is wall-clock — report §2.6) · terminal caps auto-derived from max_runtime · `--max-retries 2` → **gave_up** auto-block (:3263) · spend_limits backstop. **Escalation:** gave_up/timed_out/crashed/blocked are `_WAKE_KINDS` (`kanban_watchers.py:508`) delivered to the operator's subscribed channel; target = coordinator, then human operator.
2. **Eval-fail loop** (eval red → build-fix chain appended): hard max **2 regenerations**, counted deterministically by the eng-eval skill querying the board (`oc kanban list --json` cards-per-root), never an LLM memory counter; backstops: `--failure-limit 2` per task, `dispatch --max 3` per tick, daily_max_usd halts the profile. **Escalation:** cycle 3 ⇒ one re-plan card (planner re-entry); re-plan fails ⇒ UNASSIGNED escalation card (structurally unspawnable) + notifier wake; target = planner, then human.
3. **Incident loop** (monitor → fix chain → fresh gates → redeploy): every incident chain inherits all stage caps and requires a **FRESH unassigned approval card** — no gate reuse; ≤2 incident chains per component per 24h (board-root blackboard, authored JSON, `kanban_swarm.py:222-266`); watch_patterns strike-window breaker prevents flap-spam. **Escalation:** 3rd incident/component/24h ⇒ no new pipeline, unassigned escalation card + wake with full history; target = human operator.
4. *(Substrate)* **Crash/reclaim:** 15-min claim TTL (`kanban_db.py:171`), heartbeats, PID-dead detection (:6352), stale-claim release (:3606); respawned workers resume from the prior attempt's persisted `task_runs` handoff summary — never a dead session.

### Handoffs & state substrate

Hermes is the bus; nothing else crosses stages. **Intent** = the owner-only, sole untracked `SPEC.md` in the task worktree, bound to the planner-published SHA-256 and copied into the private review sandbox; planner/build skills keep every tracked path clean around it. **Code** = the git feature branch (what review diffs, what eval grades). **Lifecycle + identity + attempt history + failure logs + structured handoff summaries** = the per-request kanban.db (`task_runs`, `kanban_db.py:1008-1011`; board pinned into every worker via HERMES_KANBAN_DB/BOARD so workers cannot see other boards). **Cross-stage facts** (incident counters, claude `total_cost_usd` postings) = board-root blackboard comments (authored, last-writer-wins). **Durable memory** = each membrane's `memories/MEMORY.md` via dreaming fold-back. **Money state** = spend.db per membrane. No shared append-markdown state file exists anywhere — the dead-handoff anti-pattern is excluded by construction. Fresh workers read ONLY their task body + parents' handoff summaries; raw sessions never cross (brief §2.1 satisfied structurally).

### Human gate (three independent locks)

> **Amended after the independent max-eval audit (2026-07-05)** — the original text below overstated lock #2 and the credential claim; see the **Post-audit amendments** section at the end for what actually shipped. The corrected model: lock #1 (structure) + a new CLI-layer ownership guard are the code-enforced guarantee; the permission denies are defense-in-depth.

1. **Structure (primary, code-enforced):** `deploy-approval` is created with NO assignee. The dispatcher's spawn query selects only ready tasks WITH an assignee (`kanban_db.py:7090-7094`) and parks unassigned cards in `skipped_unassigned` (:5703) — no code path spawns a worker onto it. `deploy-execute` is its child and stays todo until a **human** completes the approval card (`oc kanban complete <id> --summary 'approved by <name>'` — works claim-free by design, :3984-3999, from a shell outside any membrane, since a human shell has no `HERMES_KANBAN_TASK`) after receiving the eval evidence bundle. The eng-pipeline skill instructs a manual `oc kanban notify-subscribe` per card so the bundle reaches the operator (there is no auto-subscribe at graph creation — corrected below).
2. **CLI ownership guard (primary, code-enforced) + permission denies (defense-in-depth):** a WORKER (`HERMES_KANBAN_TASK` set) is refused at the CLI layer from completing/unblocking any *unassigned* card that is not its own — `hermes_cli/kanban.py` `_worker_gate_violation`, wired into `_cmd_complete`/`_cmd_unblock` — so the gate holds regardless of how the command is spelled (a substring-glob deny is trivially evaded via `--board`, double space, `sqlite3`, or `python`, so it cannot be the guarantee). On top of that, both membranes `permissions.deny` `Bash(*kanban*complete*)`, `Bash(*kanban*unblock*)`, the `kanban_unblock` tool, and destructive git (`*push*--force*`, `*reset*--hard*`, `*rm*-rf*`) at the central `deny > allow` gate (`config.py:2484-2501`) — best-effort against the realistic shell forms. `engineering-ops` allows exactly one deploy script.
3. **Credentials:** prod deploy secrets exist ONLY in `engineering-ops`'s profile `.env` (per-assignee HERMES_HOME injection, `kanban_db.py:7690-7700`), so they are not in the pre-deploy workers' process env; the engineering membrane additionally denies reads of `*/.hermes/profiles/*.env*`. This is env-scope + deny, NOT a filesystem boundary — a hostile worker with a shell needs OS-level isolation (chmod 600 / distinct uid / container) for complete secret isolation; that is the documented hardening (`docs/engineering-agent.md`). CLI auth stays per-CLI in its own home (`agent/credential_sources.py:6-7,288-317`).

**Guard rails (contract-tested):** the eng-pipeline skill runs `scripts/eng_preflight.sh`, which REFUSES (and now fails **closed** if the config can't be read) when `kanban.default_assignee` is set in the dispatching home (it would auto-assign + spawn the approval card in one tick, #27145); the skill instructs manual per-card `notify-subscribe`; `delegation.subagent_auto_approve:false`; `approvals.mode: smart`.

### Cost model (stated honestly, per red-team)

spend.db/spend_limits bound ONLY Hermes-side router tokens (halts the profile; persisted). Each `claude -p` leg is bounded by `--max-budget-usd`. **No dollar cap exists for codex** — its bounds are wall-clock (`timeout` wrapper + max_runtime + process kill). Stage skills parse `total_cost_usd` from claude's JSON output and post it to the board blackboard for the per-request ledger. Happy path ≈ $4-8/pipeline; the token tax is 8 fresh worker sessions re-paying stable profile prefixes (accepted: prompt caching stays sacred within each conversation — no mid-conversation toolset swaps anywhere).

## Consequences

**Gains:** stage order, loop bounds, crash recovery, and the deploy gate all live in the engine (SQLite + dispatcher + permission engine), not in prompt obedience; grader independence is process+model+membrane deep; the whole design is Footprint Ladder rung 2 (profile dirs + skills + one repo script + one one-line core edit).
**Risks & mitigations:** (a) a human shell can still complete the approval card carelessly — that IS the gate; audit trail records the claimer, Phase 4 injects a worker bypass attempt as a receipt. (b) Codex spend is time-bounded, not dollar-bounded — max_runtime ceilings + daily spend halt cap the blast radius. (c) Aux-judge outage fails open on goal-mode cards (`kanban_tools.py` goal gate enforces only when a judge is reachable) — the deterministic `eng_verify.sh` gate and the human evidence review remain; Phase 4 injects this outage. (d) Dispatcher is the single progress engine — state is durable; recovery is automatic on gateway restart. (e) Shared MEMORY.md inside `engineering` is a soft builder→grader channel across runs — accepted for v1; per-stage memory scoping is a documented seam. (f) The `_bound` edit and deny blocks can regress on upstream merges — both contract-tested. (g) Monitor gap between soak end and conditional cron re-arm — `oc cron status` dual-signal heartbeat watches the watcher.

## Rejected alternatives

- **Champion A as the brief wrote it (nested sub-profiles):** unsupported — profiles are strictly flat (`profiles.py:37,1831,1041`); re-seated on the kanban board per report §2.1.
- **Champion A as submitted (single membrane):** killed unpatched by the red-team fatal — any stage worker could shell `oc kanban complete <approval-id>` (claim-free completion :3984-3999; ownership guard is tool-path-only :135-165) — plus the default_assignee trapdoor (#27145), the false "$50/day enforced" claim (spend.db never sees CLI spend), and deploy creds inherited by the codex build env. All four absorbed by the merge's locks; its skeleton survives.
- **Champion B (Foreman single-session spine):** no fatals, but the spine fails the top criteria: deploy handoff dies after unblock ('unblocked' silent + excluded from `_WAKE_KINDS`, `kanban_watchers.py:416-423,508`; headless `permissions.ask` wedges); its coordinator holds `kanban_unblock` and is exempt from the ownership guard (self-openable gate); default-ON dispatcher double-drives its board; compaction + fail-open judge with no engine backstop on stage order. Harvested: the permissions second lock, `eng_verify.sh`, honest cost framing.
- **Champion C (five sibling profiles):** fatal — the born-blocked deploy gate has no creation path (`create_task` yields todo/ready only, :2392-2424; `block_task` can't block todo, :4547-4556; sticky-block needs an emitted event, :3249-3286) ⇒ naive build silently auto-deploys. Also self-held unblock lever, five membranes vs the fewest-parts criterion, and mis-cited mechanisms (creator-wake is NULL for cron-created tasks; `kanban_list` hidden from workers). Harvested: the ops credential membrane (at 2, not 5) and the different-model evaluator pin.
- **Hermes Action Bridge:** absent from the entire workspace (phase0-bridge.md); kanban `task_runs` summaries are the in-tree bounded bus. Pulling unaudited third-party code rejected as a new moving part.

## Discrepancy register (brief §3.3 vs installed 0.18.7 — installed wins)

| # | Brief claim | Installed reality |
|---|---|---|
| 1 | Nested sub-profiles possible | ABSENT — flat only (`profiles.py:37,1831`); hierarchy = kanban swarm graphs |
| 2 | `delegate_task` children inherit parent context | Children are fresh conversations, context passed explicitly (`delegate_tool.py:10`) — isolation is what we want |
| 3 | `/handoff` = agent-to-agent summary | Moves ONE session between platforms; agent handoff = kanban `task_runs` summaries (`kanban_db.py:1008-1011`) |
| 4 | "Outcomes/graders" single feature | Composition: goal judge (aux context, `goals.py:887`) + `oc_orchestrator/verify.py` + optional outcomes plugin |
| 5 | Action Bridge available | Zero footprint anywhere; kanban board substitutes |
| 6 | `claude --max-turns` reliable cap | Absent from 2.1.201 `--help` (unproven); documented cap = `--max-budget-usd`. **Codex 0.141.0 has NO caps at all** ⇒ bounding is Hermes-side (timeouts, max_runtime, kills, spend_limits) |
| 7 | ADR convention exists | No `docs/adr/`; convention is `docs/design/YYYY-MM-DD-*` — `docs/adr/` created as a deliberate new convention per the brief |
| 8 | Print-mode `--permission-mode plan` for planning | Returns only "plan ready" text; planners run `-p` with read-only `--allowedTools` |

## Triangle register

- **▲1 router vs decomposer:** coordinator only writes the board graph, receives wakes, routes escalations; decomposition lives in the plan card's read-only claude run. Enforced by card boundaries.
- **▲2 planner owns "how":** SPEC.md schema mandates a technical-approach section; the build card body says "implement exactly SPEC.md".
- **▲3 single generalist executor:** exactly one build card, codex + claude-write fallback; no FE/BE split.
- **▲4 split seam:** N parallel executor cards under the same verifier via the kanban swarm topology (`kanban_swarm.py:77-103`) — documented, not built. Spec reserves an optional `component` field.
- **▲5 state substrate:** kanban.db (lifecycle/identity/failure logs) + task_runs summaries + SPEC.md + git branch + MEMORY.md — the brief's exact quad; one task claimed exactly once (atomic ready→running, `kanban_db.py:3378`).
- **▲6 review gate before eval:** security's parent is review, eval's parent is security — recompute_ready makes eval-before-review-verdict impossible (:3287).
- **▲7 bounded loops + escalation:** every bound is a DB column or config key with a named target (§Loop families); nothing relies on a worker choosing to stop.
- **▲8 evidence-based done, independent sign-off:** eval re-runs the gate itself in a fresh process, rejects weakened tests (verify.py doctrine), fills the PLANNER's criteria matrix, and is judged by a separate aux-model context; the builder cannot complete the eval card (ownership guard + deny rules).
- **▲9 human deploy gate:** three locks (§Human gate); blocks by database structure + permission engine + credential absence, not prompt obedience.
- **▲10 security folded in:** first-class board stage with a dedicated read-only security-reviewer agent definition; critical finding blocks the chain with no agent-side override.
- **Deferred (seams only):** data/ML agent + support agent = new assignee profiles + card types on the same bus; FE/BE split = ▲4 seam; plan-time human gate = an unassigned approval card parented before build (same verified mechanism, one line in eng-pipeline).

## Deliverables map (Phase 2/3)

- `profile_templates/engineering/` — `config.yaml` (coding-style explicit OC-router pin for CLI launch, `runtime_provider.py:304-326`; `skills` scope; `spend_limits`; `approvals.mode: smart`; `permissions.deny` incl. kanban-complete/unblock + destructive git; `kanban.auto_decompose:false`; `delegation.subagent_auto_approve:false`; `hooks.pre_verify: scripts/eng_verify.sh --changed-paths-only` — documented as covering coordinator self-edits only), `SOUL.md` (30-80 lines, test-enforced), `memories/MEMORY.md` (4-section), `.no-bundled-skills`, `skills/{eng-pipeline,eng-plan,eng-build,eng-review,eng-security,eng-eval}` + pinned claude-code/codex skills (coding-profile pattern).
- `profile_templates/engineering-ops/` — minimal membrane: `config.yaml` (single-script deploy allowlist; same deny set; prod creds land in runtime `.env` post-install, NEVER in the template), `SOUL.md`, `memories/MEMORY.md`, `skills/{eng-deploy,eng-monitor,eng-incident}`.
- Reviewer/security-reviewer agent defs: version-controlled at `.hermes/agents/reviewer.md` (exists) and `.hermes/agents/security-reviewer.md` (new); the OPERATIVE defs travel inline via `claude --agents` JSON so they apply in any target repo. (`.claude/agents/` is gitignored here, so the brief's §7 `.claude/agents/*.md` path could not ship — see Post-audit amendments.)
- `scripts/eng_verify.sh` — deterministic acceptance gate (hash-freeze, tests-unchanged diff ⇒ auto-REJECT, planner's acceptance commands, `run_tests.sh <changed> -q` + changed-path-scoped ruff; never bare `ruff check .` / packaging-test canary — pre-red on clean HEAD, phase0-testing).
- SPEC.md artifact contract (tasks, runnable acceptance commands, approach, reserved `component` field) documented in eng-plan; lives in the task worktree, never committed to target-repo history (spec hash in commit message).
- Core edits (TWO — see Post-audit amendments): (1) add `engineering`, `engineering-ops` to `_bound` at `gateway/platforms/api_server.py:6426` (API-path membrane binding); (2) the CLI ownership guard `_worker_gate_violation` in `hermes_cli/kanban.py`, wired into `_cmd_complete`/`_cmd_unblock` (the code-enforced half of the human gate).
- `tests/test_engineering_profile.py` (mirrors `test_coding_delegation_profile.py`): SOUL discipline; no secrets in templates; installer pickup; `_bound` membership; **deny rules present in both configs**; **no deploy-scope keys in the engineering `.env` template**; **eng-pipeline default_assignee refusal guard**; skill-contract invariants. All via `scripts/run_tests.sh`.
- Post-install (operator guide, never shipped in templates): `oc -p engineering-ops cron add` conditional monitor re-arm; `oc kanban notify-subscribe` wiring verified.
- Docs: this ADR + `docs/engineering-agent.md` operator guide with the open-decisions register.
- Phase 4 receipts MUST include two injected red-team runs: (1) a stage worker attempting `oc kanban complete <approval-id>` via its terminal — must be denied by the permission engine; (2) an aux-judge outage during the eval card — must surface as a human-visible evidence gap, not a silent completion.
- Explicitly NOT built in v1: `hermes_cli/kanban_pipeline.py` (`oc kanban pipeline` subcommand) — deferred until the idempotent-transaction need is proven; the skill-driven `oc kanban create --parent` chain is the v1 graph writer (zero core code, all flags verified `kanban.py:305-365`).

## Post-audit amendments (2026-07-05)

An independent max-eval + godmode audit (5 fresh-context verifiers that re-ran the tests and the E2E harness and adversarially attacked the gate) found real defects. All are fixed on this branch; this section records the corrections so the decision record stays honest.

**Corrected overclaims in the text above:**
- **Two core edits, not one.** The audit proved the permission-deny second lock was a leaky substring glob: `oc kanban --board X complete <id>` (the standard form) does not even contain the substring `kanban complete`, and double-space / `sqlite3` / `python` all evade it. So a second, code-enforced lock was added: a CLI-layer ownership guard (`hermes_cli/kanban.py` `_worker_gate_violation`) that refuses a worker (`HERMES_KANBAN_TASK` set) completing/unblocking an unassigned foreign card. The core footprint is now **two edits**: the `_bound` line in `gateway/platforms/api_server.py` and this guard (with its own contract tests; the 491-test kanban suite still passes). The permission denies were also broadened to `*kanban*complete*` / `*kanban*unblock*` and destructive-git wildcards, and demoted in the docs to defense-in-depth.
- **No auto-subscribe.** The claim that the graph writer "auto-subscribes the operator channel to every card" was false — nothing auto-subscribes. The eng-pipeline skill instructs a manual `oc kanban notify-subscribe` per card (CLI verified). Corrected in the Human-gate and Guard-rails text.
- **Credential isolation is env-scope + deny, not physical absence.** Prod secrets are not in the pre-deploy workers' process env, and reads of other profiles' `.env` are denied — but a hostile shell can still attempt file reads, so OS-level isolation is the complete answer and is now the documented hardening. The "physically lack them" phrasing was softened.
- **`eng_verify.sh` does not run the SPEC's acceptance commands.** The Evaluator row / deliverables map said it did. It does not (arbitrary commands from a semi-trusted spec are not run inside the shared gate); the `eng-eval` skill now runs each acceptance command itself (step 2b) and the gate description was corrected to "tamper guard + targeted tests + changed-path ruff".
- **Deliverables map, agent defs:** `.claude/` is gitignored in this repo, so `.claude/agents/{reviewer,security-reviewer}.md` could not ship. The operative reviewer/security-reviewer definitions travel **inline** via `claude --agents`; the version-controlled canon lives at `.hermes/agents/{reviewer,security-reviewer}.md`.
- **Grader model independence made explicit.** `eng-eval` pins `claude-opus-4-8`; `eng-review` and `eng-security` now pin `claude-sonnet-5` so the grader is guaranteed a different model rather than relying on the profile default differing.

**Guard-script bugs fixed (were shipping broken):**
- `eng_verify.sh` false-FAILED on any source-only change (a `$(… | while …)` pipeline inheriting its exit under `set -euo pipefail`) — rewritten as a heredoc loop.
- `eng_verify.sh` tamper guard false-NEGATIVE: `grep -c … || echo 0` double-emitted `0\n0`, so stripping ALL asserts from a test file passed — `count_in_ref` now emits a single clean integer, and the zero-remaining-asserts case is a regression test.
- `eng_preflight.sh` failed OPEN if neither the config loader nor PyYAML could import — now fails **closed** (exit 4).

**Honestly still open (see the operator guide's known-limits and the build's final report):**
- The end-to-end proof is *structural*: `verify-engineering-pipeline.py` drives the board with claim-free completions and `dispatch --dry-run`; it does not spawn live `claude`/`codex` (a billed action) or perform a real deploy (`eng_deploy.sh --execute` is a placeholder). The brief's DoD "the full pipeline runs end-to-end on a trivial task" therefore needs one live, billed run against a real target repo + staging deploy — a human-authorized Gate. The plan→build→verify mechanism on live CLIs is already proven separately by `verify-delegation-loop.sh`.
- The eval-fail (≤2) and incident (≤2/component/24h) meta-loop caps are enforced by the coordinator querying the board (skill-level), backstopped by engine caps (`--failure-limit`, `dispatch --max`, daily spend), not by a dedicated engine counter — a documented v1 seam.

## Post-audit amendments — round 2 (2026-07-05, fresh unbiased swarm)

A second, fully independent audit swarm (fresh agents, no prior context) plus a real live
run found more real defects. Fixed on this branch:

- **The human gate had two MORE bypass routes** the first audit and the round-1 fix both
  missed (the round-1 CLI guard covered only `complete`/`unblock`): (1) a worker could
  `oc kanban promote <deploy-execute> --force` to advance the deploy card past the
  unfinished approval; (2) a worker could `oc kanban assign <approval> <profile>` to turn
  the unassigned gate card into a dispatcher-spawnable one and then self-complete it. Both
  proven on a real board. **Fix:** `_worker_gate_violation` now covers ALL state-advancing
  verbs (`complete`/`unblock`/`assign`/`reassign`/`promote`) and refuses a worker that
  acts on an unassigned card not its own OR advances a card whose parent chain contains an
  unassigned, not-done ancestor. 559 kanban tests still green; E2E receipts R4c/R4d/R4e
  now prove promote/assign/reassign are refused; +1 unit test.
- **Honest boundary added.** The auditor proved `sqlite3` direct DB writes and
  `HERMES_KANBAN_TASK` stripping both evade any software guard (permission engine returns
  `normal` for `sqlite3 kanban.db "UPDATE…"`). The operator guide now states plainly that
  the software gate stops confused/CLI-abiding workers, and a fully hostile worker requires
  OS-level isolation (separate uid, DB-file perms, ops creds unreadable by the worker uid).
- **`eng_verify.sh` gated vacuously on non-`tests/` repos** (a live run caught it): fixed
  to pytest's basename discovery; the count-based tamper guard's limit (assertion rewritten
  to the same count) is documented as the reviewer/eval's job.
- **Live run receipts:** the pipeline was actually run end-to-end with real `claude`
  (plan/review/security/eval) + codex-gated→claude-write build fallback + the opus grader,
  on a throwaway repo (~$4.65) — the DoD proof the structural E2E could not give. Negative
  cases (wrong logic, weakened test) correctly FAIL. `eng-swarm-run/receipts/live/`.
- **Still open (Gates):** a live run through the full gateway *dispatcher* (vs. driving the
  stage commands directly) and a real production deploy remain unproven — both need paid
  spend + a target; the incident self-heal is proven structurally, not from a live monitor.

## Post-audit amendments — round 3 (2026-07-05, convergence adversary)

A convergence adversary (fresh agent, enumerate every remaining verb) found two MORE gate
routes, both fixed:

- **ARCHIVE:** a worker `oc kanban archive <deploy-approval>` — `recompute_ready` counted
  an `archived` parent as satisfied, releasing deploy-execute. Fixed: `_cmd_archive` (and
  `--rm` purge) now carry the gate guard, and `_gate_ancestor` no longer treats `archived`
  as a cleared gate (only a genuine `done`).
- **CREATE:** a worker mints a brand-new card assigned to `engineering-ops` with
  `--skill eng-deploy` — spawnable, skipping the pipeline entirely. The CLI guards
  structurally cannot close this (incident self-heal legitimately creates ops cards), so
  the fix is a **deterministic deploy-side backstop**: `scripts/eng_deploy.sh` now REFUSES
  (exit 77) unless the deploy task has a `done` + **UNASSIGNED** approval ancestor. Only a
  human can complete an unassigned card (the worker guard blocks workers from completing
  unassigned cards), so `done+unassigned` is unforgeable proof of human approval for any
  CLI-abiding worker. This closes both the archive and create routes at the point of
  action; E2E receipts R4f/R4g/R6b + a unit test prove it. 547 kanban tests green.

**The converged security model (state it plainly):** the software gate — the unassigned
approval card + the CLI ownership guard across all state-advancing verbs
(complete/unblock/assign/reassign/promote/link/unlink/schedule/archive) + the deploy-side
`done+unassigned` re-check — stops a *confused or content-prompt-injected* worker that acts
through the documented CLI/tool contract. It does NOT stop a *fully hostile* worker with an
arbitrary shell on the box: such a worker can write the kanban SQLite DB directly (forge a
`done`/`completed_at`), strip its own `HERMES_KANBAN_TASK` to masquerade as a human, or
otherwise forge an approval chain. Closing that is an **OS-isolation** problem, not a
software one — run the pre-deploy workers under a uid that cannot write the board DB or read
the `engineering-ops` `.env`, and/or isolate the ops membrane in its own container/VM. The
software gate is layered defense on top of OS isolation, never a substitute for it. This is
the honest v1 posture.

## Post-audit amendments — round 4 (2026-07-05, second convergence adversary)

A second convergence adversary defeated the round-3 deploy-side re-check: the worker's OWN
stage card (e.g. `eval`) is already an ANCESTOR of the deploy card, and the own-card
exemption let a worker `complete` then `reassign none` its own card — fabricating the
`done + unassigned` "human approval" the re-check trusts. A related variant: a worker mints
a rogue engineering-ops deploy card parented under the REAL approval to ride the human's
approval of the legitimate deploy. Both fixed:

- **A worker may not UNASSIGN any card** (`_worker_unassign_violation`, wired into
  assign/reassign). Making a card unassigned fabricates a gate/placeholder — the forge
  primitive. Only the coordinator/human (no `HERMES_KANBAN_TASK`) may unassign.
- **A worker may only parent a NEW card under its OWN card** (`create` runs the gate guard
  on each `--parent`). This stops the rogue-deploy-under-real-approval injection.
- **Consequence — the coordinator owns ALL board-structure creation.** Because a worker can
  no longer mint gate structures, the incident self-heal was moved to be coordinator-driven:
  `eng-incident`/`eng-monitor` now SIGNAL the coordinator (sanitized incident spec in their
  handoff) and the coordinator (exempt) opens the fresh fix chain. This matches the ADR's
  "coordinator owns the board" principle. 559 kanban tests green; +1 unit test.

**Converged posture (final for v1).** With a worker scoped to its own task, forbidden from
unassigning any card, and able to parent new cards only under its own, a CLI-abiding worker
cannot fabricate the `done+unassigned` approval `eng_deploy.sh` requires, nor inject a
deploy card that rides a human approval. Two convergence adversaries now find no further
CLI-abiding route. The residual is unchanged and documented: a fully hostile worker with an
arbitrary shell (direct `sqlite3` DB writes, `HERMES_KANBAN_TASK` stripping) is an
OS-isolation problem — run the pre-deploy workers under a uid that cannot write the board DB
or read the `engineering-ops` `.env`. The software gate is layered defense on top of that.
