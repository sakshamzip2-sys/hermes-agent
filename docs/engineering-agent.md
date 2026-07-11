# Engineering Agent — operator guide

The `engineering` profile is not a single coding agent; it is the **coordinator of a
multi-agent software pipeline**. One work request becomes one kanban board whose
parent-linked stage cards run plan → build → review → security → eval → deploy → monitor.
Hermes routes; Claude Code plans/reviews/grades; Codex builds; a **human approves the
production deploy**; a monitor self-heals from incidents. Two profile membranes make it
up: `engineering` (coordinator + plan/build/review/security/eval) and `engineering-ops`
(deploy + monitor — the sole holder of production credentials).

Kanban is the execution queue and source of truth for workers. Linear is the
human-visible mirror/status board; it should reflect the Kanban graph, not replace the
dispatcher until a dedicated Linear queue adapter exists.

Design + rationale: [ADR 0001](adr/0001-engineering-agent.md). Installed-capability
receipts: [capabilities report](capabilities-report.md).
Dynamic review and isolated-eval rationale: [ADR 0003](adr/0003-dynamic-review-and-ephemeral-evals.md).

## Install

```
scripts/install_profiles.sh ~/.hermes/profiles          # CLI home: `oc -p engineering`
scripts/install_profiles.sh ~/.hermes/agent-profiles     # gateway/gallery home

# Existing profiles: refresh only operator-owned engineering control-plane files.
scripts/install_profiles.sh --refresh-engineering-control-plane ~/.hermes/profiles
scripts/install_profiles.sh --refresh-engineering-control-plane ~/.hermes/agent-profiles
```

The installer substitutes `<REPO>` in both configs with the absolute repo root (so the
`pre_verify` hook, the `eng_preflight`/`eng_verify` paths, and the ops deploy allowlist
resolve). Both profiles are self-contained (`.no-bundled-skills`): they ship their own
`claude-code`, `codex`, and `eng-*` stage skills.

The refresh form is opt-in and non-destructive. It replaces only the engineering
runtime launchers, owner-only executable metadata, operator-root pin, and versioned
review workflow, plus the operator-owned `eng-review`/`eng-security`/`eng-eval` skill
contracts. It preserves installed `SOUL.md`, memories, secrets, unrelated profiles, and
operator config; the only config migration restores a missing `engineering_eval` block
from the template or adds `engineering_eval.review_models` when an older block lacks
that key. Run it after changing the operator checkout or the installed
Git/Claude/bubblewrap/SSH/SCP executables; a normal installer re-run
continues to skip existing profiles. If a fresh seed runs before that trusted toolchain
is installed, it leaves the runtime launcher disabled without metadata and prints the
same refresh command needed to activate it.

**Before first use, wire these (never committed in the templates):**
1. **Model key** — add your OC-router `api_key` under the `model:` block of the installed
   `~/.hermes/profiles/engineering/config.yaml` (and `engineering-ops`), or run through the
   gateway which already has it. On an isolated profile home the profile reads its OWN
   config, so it will NOT inherit the base `~/.hermes/config.yaml` key — copy the key in.
2. **Production deploy** — replace `scripts/eng_deploy.sh`'s REAL-DEPLOY block with your
   real deploy command, and put its credentials in
   `~/.hermes/profiles/engineering-ops/.env` **only**. Never in the `engineering` membrane.
3. **Worker CLIs** — `claude` (and optionally `codex`) installed and authed on the host
   (`npm install -g @anthropic-ai/claude-code @openai/codex`). The worker `claude` calls
   need Anthropic auth; on a VM without a `claude.ai` login you can route them through the
   OC-router by setting, in the engineering/engineering-ops profile `.env`:
   `ANTHROPIC_BASE_URL=https://router.tryopencomputer.com` (note: no `/v1`) and
   `ANTHROPIC_AUTH_TOKEN=<your OC-router key>`. If `codex` cannot authenticate (e.g. no
   OpenAI/ChatGPT login — `codex exec` hardcodes `api.openai.com` and ignores
   `OPENAI_BASE_URL`), the `eng-build` stage automatically falls back to Claude-with-write-
   tools, so the pipeline still runs; codex is a build-speed optimization, not a requirement.
4. **Test tooling** — the target repo's `scripts/run_tests.sh` must run in the worker's
   environment (e.g. `pytest` available). `eng_verify.sh` runs `ruff` when a runner
   (`uv`/`ruff`/`python -m ruff`) is present and skips it with a WARN otherwise; the
   targeted tests + tamper guard are always enforced.
5. **Review attestation** — generate a random 32-byte URL-safe base64 value and put it in
   the engineering profile `.env` as `OC_REVIEW_ATTESTATION_KEY`. The deterministic
   review wrapper uses it only after Claude exits and removes it from Claude's child
   environment. Do not commit it. This blocks stale/cross-candidate receipt replay; it
   does not replace OS isolation from a fully hostile same-uid process.
6. **Mandatory isolated eval** — the default is the local sandbox; only the remote host is
   optional. Leave `engineering_eval.remote.enabled: false` unless explicitly opting in.
   For remote mode, configure the dedicated eval API URL and put only its
   scoped bearer value in `OC_EVAL_API_TOKEN`; put the matching SSH key path in
   `OC_EVAL_SSH_KEY_FILE`. The engineering profile must never receive a raw cloud token.
   The fixed image needs SSH with the operator-pinned host key plus `git`, `bash`,
   `sha256sum`, and `/opt/opencomputer-eval/.venv`. The trusted evaluator generates its
   own bundle and artifact; there is no caller-supplied request or input path.
   Local mode requires Linux bubblewrap and an active virtualenv; it has no network,
   receives a cleared environment, and can write only its disposable checkout. The
   pytest/Ruff harness is read from the operator checkout (`/operator`) while the code
   under test is the candidate checkout (`/workspace`), so candidate-owned `conftest.py`,
   `pyproject.toml`, or test deletions cannot redefine the gate.

## Invoke

- CLI: `oc -p engineering` then describe the engineering request; the coordinator runs the
  `eng-pipeline` skill.
- Gateway / API: header `X-OpenComputer-Agent-Id: engineering` (both profiles are bound on
  the API chat path so their permissions/approvals and `.env` scope apply).
- The gateway's kanban **dispatcher** (on by default) spawns each stage worker as its
  parents finish. Watch progress with `oc kanban --board eng-<reqid> list` (`--board`
  is a top-level flag, before the subcommand).

## Role map

| Stage | Membrane · skill | Worker | Bounds |
|---|---|---|---|
| plan | engineering · `eng-plan` | Claude Code, read-only → `SPEC.md` (tasks + runnable acceptance commands + approach) | budget $2, runtime 1200s, retries 2 |
| build | engineering · `eng-build` | Codex `exec --full-auto` under `timeout`, bounded fix loop; Claude-write fallback | goal-max-turns 10, runtime 3600s (SIGTERM/SIGKILL), retries 2 |
| review | engineering · `eng-review` | Bounded dynamic Claude workflow: independent lenses, adversarial verification, held-out synthesis | budget $4, runtime 900s, retries 2 |
| security | engineering · `eng-security` | Same read-only workflow as a security gate; critical/high or missing evidence blocks | budget $5, runtime 900s, retries 2 |
| eval | engineering · `eng-eval` | Mandatory exact-candidate sandbox; optional ephemeral VM host | goal-max-turns 6, runtime 1200s local or explicit remote TTL, retries 2 |
| deploy-approval | (unassigned) | **A human** | — the gate — |
| deploy-execute | engineering-ops · `eng-deploy` | Runs the one allowlisted deploy script | runtime 900s, retries 1 (no auto-retry) |
| monitor | engineering-ops · `eng-monitor` | Bounded production soak; opens an incident chain on real failure | soak 1800s |

The installed profile launchers resolve the operator checkout's
`scripts/eng_review_workflow.py` and `scripts/eng_eval.py` plus the installed
`eng-review/workflows/` template; candidate copies are never executable control plane.
The metadata file pins absolute trusted executables for Git, Claude, bubblewrap, SSH,
and SCP, and the launchers derive the profile home from their own runtime directory
rather than caller `HERMES_HOME` or PATH. The review wrapper pins and hashes the
candidate, renders those values into the template, strips its attestation key, and
re-checks the candidate afterward. It signs only the CLI-generated workflow artifact
after proving the exact Workflow tool call, script bytes, completion event, restricted
tool surface, and minimum agent fan-out. Dynamic work remains inside the review card.

## Candidate-bound isolated evaluation

Remote hosting is an optional extension of the mandatory eval card, not a ninth delivery
stage. The trusted runtime builds and binds the exact commit/tree/bundle/artifact plus
independent review/security evidence. It uploads an operator-owned harness archive
beside the candidate bundle, then runs operator pytest/Ruff config against the candidate
checkout. `scripts/eng_eval.py` writes a durable report under the configured evidence
root. A usable receipt requires `ready_for_human_approval=true` and provider-confirmed
cleanup. It still parks at the same unassigned human approval card.

The dedicated `oc-compute` eval boundary selects the image, server type, region, client
key, host public key, and bootstrap from operator policy. Callers cannot send cloud-init
or arbitrary user data, and SSH never uses first-use trust.
Failed deletion remains pending and is reconciled until provider absence is confirmed.

## The three bounded loops

1. **Executor fix loop** (build): goal-max-turns + runtime + `timeout` wrapper + retries →
   `gave_up`. Escalation: `gave_up`/`timed_out`/`crashed`/`blocked` wake the operator; one
   re-route to build, then the human.
2. **Eval-fail loop**: hard max **2 regenerations** (counted from the board, not memory) →
   one re-plan → an unassigned escalation card + human wake.
3. **Incident loop**: ≤ **2 incident chains per component per 24h** (board-root blackboard) →
   the 3rd escalates to a human. Every redeploy re-crosses a **fresh** human approval.

Every bound is a real engine column or config key (proven by
`verify-engineering-pipeline.py` R8), never prose.

## The human deploy gate (three independent locks)

1. **Structure** — the `deploy-approval` card is created with **no assignee**; the
   dispatcher's spawn query only spawns *assigned* ready tasks, so it parks the card in
   `skipped_unassigned` and never runs it. A human completes it claim-free:
   `oc kanban complete <approval-id> --summary 'approved by <name>'` from a shell **outside
   any agent membrane**.
2. **CLI ownership guard (code-enforced) + permission denies (defense-in-depth)** — a
   worker (`HERMES_KANBAN_TASK` set) is refused at the CLI layer (`hermes_cli/kanban.py`
   `_worker_gate_violation`) from advancing the gate via ANY state-changing verb —
   `complete`, `unblock`, `promote`, `assign`, `reassign`, `schedule`, `link`,
   `unlink`, `block`, `edit`, or `reclaim` against a foreign card. It holds regardless
   of command spelling and allows the coordinator/human (no `HERMES_KANBAN_TASK`). On top
   of that both membranes `deny` `Bash(*kanban*complete*)`,
   `Bash(*kanban*unblock*)`, and the `kanban_unblock` tool, plus destructive git —
   best-effort against the realistic shell forms.

   **Honest boundary (do not oversell the gate):** these guards stop a *confused or
   content-prompt-injected* worker that acts through the documented CLI/tool contract. A
   *fully hostile* worker with an arbitrary shell on the same box can still bypass any
   software gate — it can write the SQLite kanban DB directly (`sqlite3 kanban.db "UPDATE
   …"`) or strip its own `HERMES_KANBAN_TASK` to masquerade as a human. Closing that is an
   **OS-isolation** problem, not a software one: run the pre-deploy workers under a uid
   that cannot write the board DB or read the `engineering-ops` `.env`, or isolate the ops
   membrane in its own container/VM. The software gate is defense-in-depth on top of that,
   not a substitute for it.
3. **Credentials** — production secrets live only in the `engineering-ops` `.env`, so they
   are not in the pre-deploy workers' process env, and the engineering membrane denies
   reads of `*/.hermes/profiles/*.env*`. This is env-scope + deny, **not** a filesystem
   boundary: for a fully hostile worker, set OS file perms (`chmod 600` the ops `.env`,
   ideally a distinct uid or a container) — that is the complete isolation.

**Guard rail:** run `scripts/eng_preflight.sh` before building a board (the `eng-pipeline`
skill does). It **refuses (exit 3)** if `kanban.default_assignee` is set — which would let
the dispatcher auto-assign and spawn the unassigned approval card (#27145) and evaporate
the gate — and **fails closed (exit 4)** if it cannot read the config to check.

## Post-install wiring (operator, not shipped in templates)

- **Monitor re-arm** — a conditional cron that re-soaks only when the deployed sha is newer
  than the last soak: `oc -p engineering-ops cron add ...` (see `eng-monitor`). Avoids a
  standing soak on idle production.
- **Escalation delivery** — subscribe your operator/dev Slack channel to a board's cards
  so `gave_up`/`blocked`/eval-bundle wakes reach you. Prefer the bulk helper:
  `scripts/eng_subscribe_operator_channel.py --board <board>`. It resolves
  `ENG_OPERATOR_CHAT_ID`, `SLACK_DEV_CHANNEL`, `SLACK_ENGINEERING_CHANNEL`, or
  `SLACK_HOME_CHANNEL` from the Hermes env and writes `kanban_notify_subs` for every
  current card without echoing the channel id. Manual fallback:
  `oc kanban notify-subscribe <task-id> --platform <p> --chat-id <id>`.

## Reproduce the proof

```
python3 verify-engineering-pipeline.py                     # 12 E2E receipts on the real engine
scripts/run_tests.sh tests/test_engineering_profile.py -q  # 25 contract tests
```

The E2E proof drives the real 8-card board with claim-free completions and
`dispatch --dry-run` (no paid worker spawns): it shows the gate holds (unassigned approval
is skipped, deploy stays blocked), the permission lock denies the agent bypass, a human
completion unblocks deploy as `engineering-ops`, an incident opens a fresh gate, and the
deterministic gate rejects a weakened test.

## Open-decisions register

**Resolved for v1 (built):**

| ▲ | Decision | How |
|---|---|---|
| 1 | Coordinator = router, planner = decomposer | coordinator only writes the board + routes; decomposition is the plan card's read-only Claude run |
| 2 | Planner owns "how" | `SPEC.md` mandates a technical-approach section; build implements it verbatim |
| 3/4 | Single generalist executor | one `build` card (Codex + Claude-write fallback); no FE/BE split |
| 5 | State substrate | kanban.db (lifecycle/identity/failure logs + `task_runs` handoff summaries) + `SPEC.md` + git branch + `MEMORY.md` |
| 6 | Review gate before eval | `security` parents `review`, `eval` parents `security` — ordering enforced by parent links |
| 7 | Bounded loops + escalation | every bound is a DB column/config key with a named escalation target |
| 8 | Evidence-based done, independent grader | eval re-runs `eng_verify.sh` itself, judges on a different model, in a fresh context; the builder cannot complete the eval card |
| 9 | Human deploy gate | three locks (structure + permissions + credentials) |
| 10 | Security folded in | first-class `security` stage; critical finding is a hard block with no agent override |

**Deferred (seams left, not built):**

| Item | The clean seam |
|---|---|
| Data/ML agent, standalone support agent | new assignee profiles + card types on the same board bus |
| Front-end / back-end executor split | N parallel `build` cards under one verifier (kanban swarm topology); `SPEC.md` reserves a `COMPONENT:` field |
| Plan-time human gate | an unassigned approval card parented before `build` — the same verified mechanism, one line in `eng-pipeline` |
| `oc kanban pipeline` core subcommand | the v1 graph writer is the skill-driven `oc kanban create --parent` chain (zero core code); promote to a subcommand only when an idempotent-transaction need is proven |

## Known limits (honest)

- **Codex spend is bounded by wall-clock only** (timeout + max_runtime + process kill);
  Codex 0.141.0 has no dollar/turn cap. `spend_limits` bound only Hermes-side router tokens.
- **Aux-judge outage fails open** on goal-mode cards; the deterministic `eng_verify.sh` gate
  and the human evidence review at the approval card are the backstops.
- **Dispatcher is the single progress engine**; if the gateway is down, boards freeze
  (durable, auto-recovering on restart).
- The `_bound` edit and the permission deny blocks must survive upstream merges — both are
  contract-tested (`tests/test_engineering_profile.py`), keep them on the merge watchlist.
- `.claude/agents/` is gitignored in this repo, so the operative reviewer/security defs
  remain useful reference material, but the operative multi-agent behavior is the bundled
  dynamic workflow.
- **Remote eval is not a release authorization.** It is disabled by default, incurs a
  bounded provider cost when enabled, and can only make evidence ready for the human gate.
- **The supplemental artifact is integrity-checked evidence, not the runtime under test.**
  Trusted Git creates it. Remote candidate code never receives it; the source bundle is
  cloned and executed. Do not claim artifact-runtime equivalence.
