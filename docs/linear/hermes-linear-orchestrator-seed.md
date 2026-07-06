# Hermes Linear Orchestrator Seed

This seed is the first Linear project and issue set for the current goal: make Hermes execute engineering work from Linear as the source-of-truth queue, retire Hermes Kanban from new dispatch, and enforce the model policy through Maya and `oc-router`.

Use it after `oc mcp login linear` succeeds on Maya. Create the projects first, then create the issues in the listed order. The Linear issue id and URL are passed directly to workers.

## Project 1: Hermes Linear Orchestration Foundation

Goal: Hermes can read, create, claim, update, block, and complete Linear issues before and after spawning Claude Code, Codex, OpenClaw, or `swe-oc`.

Issue: Authenticate Hermes Linear MCP on Maya
Status: In Progress
Owner: Human until OAuth is complete
Acceptance criteria:
- `oc mcp list` on Maya shows `linear` enabled.
- `oc mcp login linear` has been completed interactively.
- `systemctl restart hermes-gateway` succeeds.
- A Hermes session can see the `mcp_linear_*` tools.
- A test Linear comment is created by Hermes, then removed or marked as test evidence.

Issue: Add Hermes Linear operating contract
Status: Done when this repo change lands
Owner: Hermes
Acceptance criteria:
- `agent.md` exists in the v2 repo.
- `linear-orchestrator` skill exists and references `opencomputer-agent`, `claude-code`, and `codex`.
- The contract says Linear is the source of truth and execution queue.
- The contract says Hermes Kanban is legacy/read-only for Linear-orchestrated work.
- The contract includes the current model policy.

Issue: Seed current migration projects and issues in Linear
Status: Ready
Owner: Hermes after Linear OAuth
Acceptance criteria:
- The projects in this file exist in Linear.
- Every issue in this file exists in Linear with status, acceptance criteria, and dependencies.
- The first execution issue links back to this seed file.

## Project 2: Router Model Policy

Goal: `oc-router` routes model families and effort levels to the intended defaults for Hermes.

Issue: Preserve Codex xhigh in OpenAI Messages dispatch
Status: Done when router tests pass
Owner: Codex
Acceptance criteria:
- OpenAI Messages dispatch defaults Opus and Sonnet family requests to `gpt-5.5-xhigh`.
- Haiku family dispatch remains on `gpt-5.4-mini`.
- Dispatch config normalization preserves effort suffixes such as `-xhigh`.
- Tests cover family defaults and explicit suffix-preserving mappings.

Issue: Add native Sonnet 5 aliases to router Claude maps
Status: Done when router tests pass
Owner: Codex
Acceptance criteria:
- Antigravity default model mapping includes `claude-sonnet-5`.
- Bedrock default model mapping includes `claude-sonnet-5`.
- Tests cover the new Sonnet 5 aliases.

Issue: Apply Maya model profile policy
Status: Done
Owner: Hermes
Acceptance criteria:
- Default Hermes profile uses `claude-sonnet-5`.
- `delegation.model` is `claude-sonnet-5`.
- Root `cron.model` is `claude-haiku-4-5`.
- `swe-oc` and `swe-oc-ops` use `claude-opus-4-8`.
- `swe-oc` and `swe-oc-ops` set `agent.reasoning_effort` to `xhigh`.
- `swe-oc` and `swe-oc-ops` cron defaults are `claude-haiku-4-5`.

## Project 3: Linear Queue Adapter

Goal: Make Linear the dispatch mechanism for Hermes orchestration on Maya.

Issue: Design Linear issue lifecycle mapping
Status: Ready
Owner: Hermes
Acceptance criteria:
- Mapping exists for Linear issue id, identifier, URL, assignee/profile, state, blocked reason, worker run id, and verification evidence.
- The mapping preserves human deploy gates as unassigned Linear issues unless the human explicitly approves.
- Missing Linear OAuth stops the loop and writes a clear diagnostic without falling back to Kanban.

Issue: Implement Linear issue claim and worker launch
Status: Ready
Owner: Codex
Acceptance criteria:
- A Linear issue can be claimed or moved In Progress by Hermes.
- The worker receives the Linear issue URL, repo path, profile/model policy, and verification commands.
- Tests cover duplicate claims, blocked-state propagation, and no-Kanban dispatch.

Issue: Implement Linear completion and blocked updates
Status: Ready
Owner: Codex
Acceptance criteria:
- When a worker completes, Hermes comments verification evidence on Linear.
- Linear state changes only after acceptance criteria are satisfied.
- Failed verification leaves Linear In Progress or Blocked with a diagnostic.

## Project 4: Hermes Engineering Loop

Goal: Hermes visibly runs planning, execution, review, testing, deployment approval, and monitoring through Linear.

Issue: Validate the planning to execution handoff
Status: Ready
Owner: Hermes
Acceptance criteria:
- Hermes reads a Linear issue and posts a plan comment.
- Hermes spawns the intended worker with the Linear issue URL.
- The execution evidence proves no Hermes Kanban command or DB path was used as the dispatcher.

Issue: Validate the review and testing handoff
Status: Ready
Owner: Hermes
Acceptance criteria:
- A reviewer different from the implementation worker is spawned.
- Test commands and review findings are posted to Linear.
- The issue is not moved Done until review and tests pass.

Issue: Keep production deployment as a human gate
Status: Ready
Owner: Human
Acceptance criteria:
- Deploy approval issues are unassigned by default.
- Hermes comments the deployment plan but does not deploy without explicit human approval.
- No bot worker is spawned on a deploy approval issue before explicit human approval.

Issue: Monitor production and loop failures back into Linear
Status: Ready
Owner: Hermes cron
Acceptance criteria:
- Monitor jobs use `claude-haiku-4-5`.
- A production failure creates or updates a Linear issue.
- The monitor links evidence, suspected root cause, and next worker recommendation.

## Project 5: External Capacity and Optional UI

Goal: Track known external blockers and optional visual work without mixing them with core orchestration.

Issue: Track claude.ai usage cap as external blocker
Status: Blocked
Owner: Human or platform account owner
Acceptance criteria:
- Linear issue records the router error class `503/400` from upstream capacity.
- The issue states this is external to Hermes and `oc-router` when capacity is exhausted.
- SWE-OC tasks remain blocked until the third-party plan has capacity.

Issue: Frontend Linear board UI
Status: Backlog
Owner: Frontend
Acceptance criteria:
- Decide whether the browser board reads Linear directly or through Hermes.
- If built, it shows Linear columns, assignees, blocked reasons, and issue links.
- It is explicitly optional and not required for the Hermes Linear migration.
