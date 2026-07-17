---
name: eng-agent-factory
description: Coordinate a human-gated agent manufacturing pipeline.
version: 1.0.0
author: OpenComputer
license: MIT
platforms: [linux, macos]
metadata:
  opencomputer:
    tags: [Engineering, AgentFactory, Membrane, Kanban, HumanGate]
    related_skills: [eng-pipeline, eng-plan, eng-build, eng-review, eng-security, eng-eval, eng-agent-install, eng-monitor]
---

# Agent Factory Skill

You are the coordinator, not the membrane author. Manufacture a new Hermes profile
through a bounded, independently reviewed pipeline; never mint privileges from your
own context or bypass the human AGENT-MINT gate.

## When to Use

Use this skill when the requested deliverable is a new agent or business-workflow
profile under `profile_templates/<slug>/`. Use `eng-pipeline` for ordinary code
delivery and refuse requests to manufacture protected engineering profiles.

## Prerequisites

- Linux or macOS with the engineering profile and canonical Kanban board.
- `scripts/agent_factory_emit.sh` and `scripts/agent_factory_verify.sh`.
- The engineering stage profiles and isolated `engineering-ops` installer.
- A human able to review and complete an unassigned AGENT-MINT approval card.

Validate these inputs before creating any card:

1. **Slug:** `^[a-z0-9][a-z0-9-]{0,63}$`; reject reserved names, test/catalog
   denylist names, and `engineering` or `engineering-ops`.
2. **Risk class:** `readonly`, `readonly-connectors`, `side-effecting`, or
   `messaging`. Choose the higher class when uncertain.
3. **Skill category and domain:** one category plus a one-line domain.
4. **Persona brief:** identity, boundaries, tone, refusals, and human escalation.
   Require a first-person `## Identity` section with a substantive identity.
5. **Credential names:** `${ENV_NAME}` references only, never values.

Refuse any membrane that grants factory, installer, deploy, pipeline, monitor, or
incident privileges; scopes itself to engineering categories; or allowlists factory
and deploy scripts. A manufactured agent may never manufacture or deploy agents.

## How to Run

Build one board named `mint-<slug>` in two phases. Phase A creates plan through eval.
Phase B starts only after eval records a green deterministic gate and exact hash.

Always put `--board mint-<slug>` on every Kanban command in one `terminal` call. A
board switch does not persist across calls. Read the real board back after each phase.

## Quick Reference

`plan -> build -> review -> security -> eval -> AGENT-MINT -> install -> monitor`

| Stage | Owner | Evidence |
|---|---|---|
| plan | engineering | Factory SPEC and runnable acceptance commands |
| build | engineering | `persona.md` plus deterministic emitted membrane |
| review | engineering | Persona-to-SPEC verdict |
| security | engineering | Injection, secret, recursion, and scope verdict |
| eval | engineering | Lint, smoke, and exact content hash |
| AGENT-MINT | human | Done, unassigned, exact slug and hash |
| install | engineering-ops | Installed release receipt |
| monitor | engineering-ops | Hash, load, and identity proof |

`eng_verify.sh` is non-evidence for membrane-only changes. The deterministic gate is
`scripts/agent_factory_verify.sh --lint`, `--smoke`, and `--hash`.

## Procedure

### 1. Create Phase A

Create parent-linked plan, build, review, security, and eval cards on branch
`feat/mint-<slug>`. Assign them to `engineering`, set bounded runtimes and retries,
and make eval a goal card. Put the complete intake bundle and absolute repo path in
the plan body.

Read back `oc kanban --board mint-<slug> list`. Stop if any captured task id is empty
or any parent, assignee, skill, branch, or worktree is wrong.

### 2. Enforce Stage Contracts

- **Plan:** write `SPEC.md` with the intake bundle and these exact acceptance gates:
  `agent_factory_verify.sh --lint`, `--smoke`, and `--hash`.
- **Build:** author only `persona.md`; then run `agent_factory_emit.sh` with slug,
  risk class, persona, category, and domain. Commit persona and emitted tree.
- **Review:** compare the persona with the brief. Return PASS, REVISE, or REJECT.
- **Security:** reject prompt injection, exfiltration, credential values, privileged
  recursion, or changes outside the persona and emitted profile.
- **Eval:** independently rerun lint, smoke, and hash. Record the full
  `sha256:<64hex>`, risk class, and credential-name manifest.

### 3. Create Phase B

Resolve the eval card's absolute worktree. Create an unassigned direct-child approval
whose title binds the slug, exact content hash, and factory-control hash:

`AGENT-MINT APPROVAL: <slug> @ sha256:<hash> factory-control-v1:sha256:<hash>`

Its body must name the risk class, credential names, eval card, and exact human
completion command. Then create:

- an `engineering-ops` install card using `eng-agent-install`, directly parented by
  the approval and bound to the eval worktree;
- an `engineering-ops` monitor card using `eng-monitor`, directly parented by install.

Read the board back and relay the eval evidence to the human. Wait for the human;
never complete or unblock the approval from an agent context.

### 4. Install and Monitor

The install worker runs zero-argument `scripts/agent_install.sh`. It independently
checks the done-and-unassigned direct parent, exact slug and hash, current bytes,
OS isolation, credentials allowlist, and deterministic lint. Exit 77, 78, 79, or 1
blocks without retry.

The monitor runs `scripts/agent_monitor.sh --open-incident --smoke`. It compares the
source hash with the active release receipt and verifies profile, gallery, load, and
identity. Drift, missing install, or identity failure blocks and creates an unassigned
factory incident for human triage.

## Pitfalls

- Do not use `eng_verify.sh` as factory evidence.
- Do not let the build author anything except `persona.md`.
- Do not create Phase B before eval supplies the exact hash.
- Do not assign the AGENT-MINT card or let a worker complete it.
- Do not install from a checkout other than the eval card's resolved worktree.
- Do not retry around exit 77, 78, 79, or 1.
- Do not auto-reinstall drifted bytes.
- Do not reuse an approval for update or revoke.

Loops are bounded from board state: at most two lint-fail re-emits and one smoke-fail
re-plan. After either cap, create an unassigned escalation card with the full history.

## Verification

Before reporting success, capture:

1. Phase A and Phase B board read-backs with the correct parent chain.
2. `GATE: PASS`, `SMOKE: PASS`, and the exact `sha256:<64hex>`.
3. Human approval that is done, unassigned, and bound to slug and hash.
4. Install receipt with content hash, path, sandbox state, and restart requirement.
5. Monitor output proving active receipt equality, load, and non-generic identity.

Updates and revocations repeat the same pipeline and require a fresh exact-hash human
approval. A summary is never a substitute for these artifacts.
