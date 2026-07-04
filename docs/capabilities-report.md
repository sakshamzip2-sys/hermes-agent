# Capabilities Report — installed reality for the `engineering` profile build (Phase 0)

Date: 2026-07-04 · Repo: hermes-agent fork @ `main` d58c5b38e · Version: **0.18.7** (pyproject)
Method: 5 parallel recon auditors over the installed codebase; every verdict carries file:line receipts.
Rule applied throughout: **where the build brief's assumptions conflict with the installed code, the installed code wins** (discrepancies in §2).

Related: build brief (external, `eng-swarm-run/BRIEF.md`), ADR `docs/adr/0001-engineering-agent.md` (Phase 1), operator guide `docs/engineering-agent.md` (Phase 5).

---

## 1. Feature matrix (installed 0.18.7)

| Feature | Verdict | Invocation | Key receipts |
|---|---|---|---|
| `/goal` durable objective + plan-edit-run-verify loop | **supported** | `/goal [text\|draft\|show\|pause\|resume\|clear\|status\|wait <pid>\|unwait]`, `/subgoal`; config `goals.max_turns` (20), `goals.require_approval` | `hermes_cli/goals.py:1,252` (Ralph loop; 5-field completion contract outcome/verification/constraints/boundaries/stop_when), `gateway/slash_commands.py:2230`, `cli-config.yaml.example:1090` |
| `pre_verify` hooks (project gates before a coding turn finishes) | **supported** | config.yaml `hooks:` block (shell) or plugin `ctx.register_hook("pre_verify", fn)`; `oc hooks list\|test\|revoke\|doctor` | `agent/conversation_loop.py:5085`, `hermes_cli/hooks.py:11,142-150` (payload has `changed_paths`), cap `agent.max_verify_nudges`=3 (`hermes_cli/config.py:1023`) |
| Outcomes / independent grader that loops the agent | **partial — composition, not one feature** | (a) goal judge: separate auxiliary-model context, verdicts done/continue/wait, loops the agent (`hermes_cli/goals.py:887,195`); (b) `outcomes` plugin: per-turn 0-1 scoring, default OFF, does NOT loop (`plugins/outcomes/config.py:3`); (c) `plugins/oc_orchestrator/verify.py`: deterministic gate — "a task is NEVER marked done on worker self-report", rejects weakened tests, failures route to recovery (`verify.py:3,16`) | The claimed shape = (a)+(c) composed |
| Kanban board (lifecycle, worker identity, crash recovery) | **supported** | `oc kanban init\|create\|claim\|complete\|block\|dispatch\|reclaim\|swarm\|runs…`, `/kanban`, agent tools `kanban_*` (toolsets.py:79); dispatcher runs inside the gateway | `hermes_cli/kanban_db.py:1,2369` (host:pid claimer), `:3378` (atomic ready→running), `:3606` (stale-claim release), `:171` (15-min claim TTL), `:1008` (task_runs carry PID, heartbeat, **structured handoff summary for downstream workers**) |
| `delegate_task` sub-agents | **partial — children do NOT inherit parent history** | tool `delegate_task(goal, context, toolsets, agent_type, model, background, tasks[])`; agent types = `.hermes/agents/*.md` manifests | `tools/delegate_tool.py:10` ("fresh conversation (no parent history)"), `:46` (no recursive delegation), `tools/async_delegation.py:5`; caps `delegation.max_iterations`=50, `max_concurrent_children`=3, `max_spawn_depth` 1-3 (`cli-config.yaml.example:1052-1055`) |
| `/handoff` | **partial — different feature than assumed** | `/handoff <platform>` transfers the SAME session CLI→messaging platform via `state.db handoff_state` | `hermes_cli/cli_commands_mixin.py:518`, `hermes_state.py:6051,758`. Agent-to-agent handoff actually lives in kanban `task_runs` handoff summaries (`kanban_db.py:1008-1011`) |
| Nested sub-profiles | **ABSENT** | — | `hermes_cli/profiles.py:37` (`^[a-z0-9][a-z0-9_-]{0,63}$` — no `/`), `:1831` (single path segment only), `:1041` (clone excludes profiles/ subtree). Profiles are strictly flat |
| Persistent memory (MEMORY.md/USER.md/FTS) | **supported** | `memory` tool; `session_search` (FTS5); fold-back via `dreaming` plugin (on_session_end) + `/dream-all` | `tools/memory_tool.py:5`, `plugins/dreaming/plugin.yaml:3`, `tools/session_search_tool.py:21` |
| Loop caps (turn / budget / retry) | **supported** | `goals.max_turns` (20) + `goals.require_approval` (human gate on every continuation); `agent.max_verify_nudges` (3); `delegation.max_iterations` (50); **`spend_limits.{session_max_usd,daily_max_usd,monthly_max_usd}` — money caps that HALT the loop, persisted in spend.db**; kanban claim TTL + per-task `max_runtime_seconds` + `dispatch --max/--failure-limit`; oc_orchestrator hard caps (depth 3, fanout 10, spawns 200; "budget is a HARD pre-spend debit") | `hermes_cli/goals.py:47`, `cli-config.yaml.example:1076-1082`, `plugins/oc_orchestrator/caps.py:10,23` |
| Hermes Action Bridge | **ABSENT** | — | Zero footprint across the whole workspace (no dir, dep, or reference). Kanban board is the in-tree substitute for a cross-agent bus |

Version claims verified via git ancestry (no CHANGELOG exists): kanban first shipped **v0.13.0** ✓, `/handoff` **v0.14.0** ✓, goal evidence-judging + `pre_verify` **v0.18.0** ✓ (caveat: the fork's interim 0.17.1 VM wheel has evidence-judging but NOT `pre_verify` — LMI/Sameeksha at 0.17.1 lack it).

## 2. Discrepancies vs the brief (installed version wins)

1. **No nested sub-profiles** → brief's Champion A cannot be built as specified. Nearest native hierarchy: kanban swarm graphs (`oc kanban swarm` ships planner/workers/verifier/synthesizer topologies, `hermes_cli/kanban_swarm.py`) and delegate `agent_type` manifests.
2. **`delegate_task` children are context-isolated** (fresh conversation; context passed explicitly via the `context` param) — the brief said "inherit parent context". Isolation is what the target architecture wants anyway.
3. **`/handoff` is not an agent-to-agent summary tool** — it moves one session between platforms. The agent-to-agent handoff substrate is the kanban `task_runs` structured handoff summary.
4. **No single "Outcomes/grader" feature** — the independent-verifier role is a composition: goal judge (separate aux context, loops the agent) + `oc_orchestrator/verify.py` (deterministic, distrusts self-report) + optional `outcomes` plugin scoring.
5. **Action Bridge absent** — Champion C must swap the bridge for the kanban board or pull third-party code (rejected: new moving part, unaudited).
6. **Claude Code 2.1.201: `--max-turns` is NOT in `--help`** (fork skills still use it; CLI tolerates unknown flags so acceptance is unproven). The documented cap is **`--max-budget-usd`** (print mode). **Codex 0.141.0 has NO turn or budget caps at all** — only `--sandbox` + `--ask-for-approval`. ⇒ Loop bounding MUST live on the Hermes side: terminal `timeout` (default 180s, foreground hard cap 600s), process kill, `spend_limits`, `goals.max_turns`, kanban `max_runtime_seconds`.
7. **No ADR convention in docs/** (convention is `docs/design/YYYY-MM-DD-*.md` + top-level contract files). The brief explicitly demands `docs/adr/0001-engineering-agent.md`; we create `docs/adr/` per the brief and record this as a deliberate new convention.
8. **Claude Code print mode + `--permission-mode plan` returns only "plan ready" text** — the coding profile's skill documents this; planners must run `-p` with read-only `--allowedTools`, not plan mode.

## 3. Profile conventions (mirror these exactly)

- Templates live in `profile_templates/<name>/`: `config.yaml` + `SOUL.md` + `memories/MEMORY.md` (4 sections: Preferences/Corrections/Patterns/Lessons learned), optional `skills/` tree + `.no-bundled-skills` marker (self-contained skill set, skips global sync — the `coding` profile does this), optional `CONNECTORS.md`.
- **SOUL.md discipline is test-enforced**: 30-80 lines, identity-only, no code fences (`tests/test_coding_delegation_profile.py:42,46-52`), sections Identity/Voice/Operating principles/Boundaries/Autonomy/Memory discipline + the shared "Using your skills" and "Self-Evolution Loop" appendix.
- Install: `scripts/install_profiles.sh ~/.hermes/profiles` (CLI home, `oc -p <name>`) and/or `~/.hermes/agent-profiles` (gateway gallery home, selected per-request by `X-OpenComputer-Agent-Id` header / `oc_agent_id` body). Installer substitutes `<REPO>` in `external_dirs`; idempotent (skips if SOUL.md exists).
- **Dropping a dir into `profile_templates/` is sufficient** for: installer pickup, messaging `/agent` catalog (`gateway/persona_bindings.py:99-108`), gateway template-fallback skill seeding, `agent_exists` validation.
- Runtime selection: CLI `oc -p <name>`; dedicated gateway `oc -p <name> gateway run`; multiplex gateway serves all profiles at `/p/<name>/`; API per-request header. Sessions isolate per profile (`agent-profiles/<slug>/state.db`, fails CLOSED if unavailable — `api_server.py:6548`).
- **Membrane allow-list caveat**: full membrane binding (approvals/permissions/.env secret scope) on the API path only applies to slugs in `_bound = {"security"}` at `gateway/platforms/api_server.py:6426` — add `engineering` there if the profile needs its approvals/permissions blocks enforced on API-served chats.
- Model pinning: 11/12 templates use a bare `model: claude-*` string (inherits provider/base_url from base config via `resolve_runtime_provider`, `hermes_cli/runtime_provider.py:304-326,1550`); only `coding` pins OC-router explicitly (`provider: custom, base_url: https://router.tryopencomputer.com/v1`) because direct CLI launch would otherwise auto-route claude-* to Anthropic. **CLI-launchable profiles must copy the coding-style explicit router pin; never hardcode a vendor URL.**
- Cron: templates ship none; per-profile cron is created post-install (`oc -p <name> cron …`); cron store is HERMES_HOME-scoped.
- Agent capability manifests (`.hermes/agents/<slug>.md`, frontmatter pins toolsets/model at spawn via `_apply_agent_def`, `api_server.py:1768`, `tools/agent_defs.py`) — repo ships atlas/forge/ledger/quill/**reviewer**/sage/scout.

## 4. Worker CLI invocation (verified on this machine)

- **The fork has no dedicated spawn tool for coding CLIs.** Delegation = skills instructing the generic `terminal`/`process` tools: `terminal(command="claude -p … ", timeout=…)`, `terminal(command="codex exec --full-auto …", pty=true, background=true)` then `process(action=poll|log|submit|kill)`. Plumbing: `tools/terminal_tool.py` (pty param, default timeout 180s, foreground hard cap 600s, output 50KB truncation 40% head/60% tail), `tools/process_registry.py` (ptyprocess spawn, 200KB rolling log, kill via pty.terminate→SIGTERM→tree-kill).
- Bundled instruction skills: `skills/autonomous-ai-agents/{claude-code,codex,opencode,opencomputer-agent}` (shipped to every profile via `skill_bundles/core.yml:29`).
- **Prior art — `profile_templates/coding/` is a working PLAN→EXECUTE→VERIFY router**: Claude Code plans read-only (`claude -p … --allowedTools 'Read Glob Grep' --output-format json`), Codex executes (`codex exec --full-auto`, pty+background), Hermes verifies by running tests itself; Claude-with-write-tools fallback executor; tmux session-per-agent lifecycle; proven by `verify-delegation-loop.sh` + 15 tests (`tests/test_coding_delegation_profile.py`). **Gaps vs the target pipeline: no review stage (only a /personality overlay), no security stage, no eval/grader stage, no deploy stage (human-gated out), no monitor stage; the router is the sole grader of work it routed.** These gaps are exactly what `engineering` adds.
- `claude` 2.1.201 flags (from `--help`): `-p/--print`, `--output-format json|stream-json`, `--json-schema`, `--allowedTools/--disallowedTools/--tools`, `--permission-mode {acceptEdits,auto,bypassPermissions,manual,dontAsk,plan}`, `--max-budget-usd` (print only), `--model`, `--effort`, `--agents <json>` + `--agent <name>`, `--fallback-model`, `--bare`, `--bg`, `-w/--worktree`, `--no-session-persistence`. `--max-turns` absent from help (see §2.6). `.claude/agents/` dir support is documented in the bundled skill, not in `--help`.
- `codex` 0.141.0 flags: `exec` (one-shot), `--json` (JSONL events), `-o/--output-last-message`, `--output-schema`, `-m`, `-s {read-only,workspace-write,danger-full-access}`, `-a {untrusted,on-failure,on-request,never}`, `--skip-git-repo-check`, `-C <dir>`, `--ephemeral`, `-c key=value`; `--full-auto`/`--yolo` hidden but accepted (clap-verified). **No turn/budget caps.** Also `codex app-server` — the fork can route entire turns through it via the opt-in `codex_app_server` runtime (`agent/transports/codex_app_server.py:126`, `/codex-runtime`).
- Auth: Claude Code `~/.claude/.credentials.json` (600); Codex `~/.codex/auth.json` + `config.toml`; fork pools both (`agent/credential_sources.py:6-7,288-317`) and never deletes the CLIs' own files. `deploy-coding-profile-to-vm.sh` installs CLIs but never copies credentials. **Auth stays per-CLI in its own home — no scattering.**

## 5. Verification tooling (feeds pre_verify + acceptance)

- Canonical test entry: **`scripts/run_tests.sh <files> -q`** (AGENTS.md mandates it over bare pytest; hermetic `env -i`, per-file subprocesses). Full suite ≈ 5.6h serial / 1,660 files — **never a gate**; targeted file median ~6s (proven: `tests/test_utils_truthy_values.py` green in 0.41s).
- Lint: ruff with exactly one blocking rule (PLW1514); `uv run ruff check <changed paths>` (proven green, 0.09s). `ty` typecheck advisory. TS: per-package `npm run typecheck`.
- **Proven pre_verify gate for a trivial change**: `scripts/run_tests.sh tests/<file> -q && uv run ruff check <changed paths>` — <1s combined, no uv sync needed.
- **Pre-red caveats on clean HEAD** (a naive gate will false-fail): `ruff check .` → 1,318 errors (1,315 in vendor/); `scripts/check-windows-footguns.py --all` → exit 1 (3 fork files); `tests/test_packaging_metadata.py` → 1 pre-existing failure. Gates must scope to changed paths.
- No pre-commit hooks exist; enforcement is CI-side (8 LPT slices from `test_durations.json`).
- AGENTS.md rubric (constrains the build): **Footprint Ladder** — extend existing → CLI+skill → check_fn-gated tool → plugin → MCP catalog → new core tool LAST; `.env` secrets-only, behavior in config.yaml; prompt caching sacred (never mutate past context/swap toolsets mid-conversation); tests = invariant contracts, hermetic, via run_tests.sh; plugins never modify core files.

## 6. Reusable machinery map (build on these, don't reinvent)

| Need | In-tree machinery |
|---|---|
| Coordinator loop w/ done-condition | `/goal` completion contract + goal judge (separate aux context) + `goals.max_turns` + `goals.require_approval` |
| Deterministic done-gate distrusting workers | `plugins/oc_orchestrator/verify.py` (tests-unchanged + command-green, recovery routing) |
| Task lifecycle / worker identity / crash recovery / handoff artifact | kanban board + `task_runs` handoff summaries + dispatcher-in-gateway + `oc kanban swarm` graphs |
| Bounded worker spawn | `delegate_task` (+ `.hermes/agents/*.md` manifests) with `delegation.*` caps; oc_orchestrator hard caps |
| Money stops | `spend_limits.{session,daily,monthly}_max_usd` (halts goal/cron/CLI loops, persisted spend.db) |
| Production monitor | plugin-declared monitors (`hermes_cli/monitor_manager.py` + `process_registry` watch_patterns + circuit breaker; matches injected as `[IMPORTANT:]` messages); gateway `/health`, `/health/detailed`; cron dual-signal heartbeat; kanban dispatcher watchdog. **No incident subsystem exists — incident semantics are new work layered on monitors + kanban** |
| Independent reviewer identity | `.hermes/agents/reviewer.md` manifest (exists) |
| Human gates | `goals.require_approval`, approvals block (`approvals.mode: smart`, `destructive_slash_confirm`), permissions block (per-binary ask-gates, security profile pattern), `subagent_auto_approve: false` |

## 7. Bottom line for Phase 1

All seven pipeline roles are realizable from native primitives; the genuinely new work is: (1) the pipeline protocol itself (stage skills + handoff artifact schema), (2) incident semantics on top of monitors+kanban, (3) profile packaging + caps wiring + tests. The three viable architectures to debate: kanban-swarm-native pipeline · single profile + delegated stage roles (extends the proven `coding` router pattern) · sibling role-profiles over the kanban bus (bridge is out). Champion A as written in the brief (nested sub-profiles) is not buildable — re-seated on kanban swarm.
