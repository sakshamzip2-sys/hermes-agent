# Hermes Linear Orchestrator Seed

This seed is the first Linear project and issue set for the current goal: keep Hermes Kanban as the agent execution queue, mirror the same task state into Linear for human visibility, and enforce the model policy through Maya and `oc-router`.

Use it after `oc mcp login linear` succeeds on Maya. Create the projects first, then create the issues in the listed order. Linear issue ids and URLs are linked to Kanban tasks; Kanban remains the dispatch surface until a separately approved Linear queue adapter exists.

## Project 1: Hermes Linear Orchestration Foundation

Goal: Hermes can read, create, claim, update, block, and complete Linear issues before and after spawning Claude Code, Codex, OpenClaw, or `swe-oc`.

Issue: Authenticate Hermes Linear MCP on Maya
Status: In Progress
Owner: Human until OAuth is complete
Acceptance criteria:
- `oc mcp list` on Maya shows `linear` enabled.
- `oc mcp login linear` has been completed interactively.
- `systemctl restart hermes-gateway` succeeds.
- A Hermes session can see the `mcp__linear__*` tools.
- A test Linear comment is created by Hermes, then removed or marked as test evidence.

Issue: Add Hermes Linear operating contract
Status: Done when this repo change lands
Owner: Hermes
Acceptance criteria:
- `agent.md` exists in the v2 repo.
- `linear-orchestrator` skill exists and references `opencomputer-agent`, `claude-code`, and `codex`.
- The contract says Hermes Kanban is the execution queue and source of truth for workers.
- The contract says Linear is the human-visible mirror for task status and evidence.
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

## Project 3: Linear/Kanban Mirror Adapter

Goal: Keep Linear and Hermes Kanban connected on Maya without removing Kanban from the agent workflow.

Issue: Design Linear issue lifecycle mapping
Status: Ready
Owner: Hermes
Acceptance criteria:
- Mapping exists for Linear issue id, identifier, URL, assignee/profile, state, blocked reason, worker run id, and verification evidence.
- The mapping preserves human deploy gates as unassigned Linear issues unless the human explicitly approves.
- Missing Linear OAuth stops the mirror loop and writes a clear diagnostic without falling back to raw Linear GraphQL or copied tokens.

Issue: Link Linear issues to Kanban worker launch
Status: Ready
Owner: Codex
Acceptance criteria:
- A Kanban task can carry or discover its linked Linear issue id and URL.
- The worker receives the Kanban task context plus the Linear issue URL, repo path, profile/model policy, and verification commands.
- Tests cover duplicate Linear issues, blocked-state propagation, and Kanban remaining the dispatcher.

Issue: Implement Linear completion and blocked updates
Status: Ready
Owner: Codex
Acceptance criteria:
- When a worker completes, Hermes comments verification evidence on Linear.
- Linear state changes only after acceptance criteria are satisfied.
- Failed verification leaves Linear In Progress or Blocked with a diagnostic.

## Project 4: Hermes Engineering Loop

Goal: Hermes visibly runs planning, execution, review, testing, deployment approval, and monitoring through Kanban execution with Linear visibility.

Issue: Validate the planning to execution handoff
Status: Ready
Owner: Hermes
Acceptance criteria:
- Hermes reads the Kanban task and linked Linear issue, then posts or mirrors a plan comment.
- Hermes spawns the intended worker from the Kanban task with the Linear issue URL in context.
- The execution evidence proves the Kanban task id and Linear issue marker match.

Issue: Validate the review and testing handoff
Status: Ready
Owner: Hermes
Acceptance criteria:
- A reviewer different from the implementation worker is spawned.
- Test commands and review findings are mirrored to Linear.
- The Linear issue is not moved Done until the Kanban task reaches Done after review and tests pass.

Issue: Keep production deployment as a human gate
Status: Ready
Owner: Human
Acceptance criteria:
- Deploy approval cards remain unassigned in Kanban and are mirrored as unassigned approval issues in Linear.
- Hermes comments the deployment plan but does not deploy without explicit human approval.
- No bot worker is spawned on a deploy approval issue before explicit human approval.

Issue: Monitor production and loop failures back into Linear
Status: Ready
Owner: Hermes cron
Acceptance criteria:
- Monitor jobs use `claude-haiku-4-5`.
- A production failure creates or updates a Kanban incident task and mirrors it to Linear.
- The monitor links evidence, suspected root cause, and next worker recommendation in the mirrored Linear issue.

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
