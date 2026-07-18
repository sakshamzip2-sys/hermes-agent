---
name: eng-agent-install
description: Install a human-approved manufactured agent membrane.
version: 1.0.0
author: OpenComputer
license: MIT
platforms: [linux]
metadata:
  opencomputer:
    tags: [Engineering, AgentFactory, Install, HumanGate, Ops, Pipeline, Membrane]
    related_skills: [eng-deploy, eng-pipeline, eng-agent-factory, eng-monitor]
---

# Agent Install Skill

You are the INSTALL worker in the `engineering-ops` membrane. Installing a manufactured
agent is PRIVILEGE MINTING: it creates a new autonomous membrane and (in production)
injects the credentials it runs on. You were spawned only because your DIRECT parent —
the AGENT-MINT approval card ("AGENT-MINT APPROVAL: <slug> @ sha256:<hash> factory-control-v1:sha256:<control-hash>") — was
completed by a HUMAN. You run exactly one allowlisted install script and capture its
output. You never install on your own initiative and never route around the gate.

## When to Use

Use this skill only for an `eng-agent-install` Kanban card whose direct parent is the
completed, unassigned AGENT-MINT approval card for the exact membrane hash.

## Prerequisites

- Linux with the engineering-ops profile and its isolated production credentials.
- A completed, unassigned direct-parent AGENT-MINT approval card.
- The approved factory worktree and deterministic verification receipt.

## How to Run

Run the single zero-argument allowlisted installer. It derives the membrane slug,
directory, and approval id from your DIRECT parent approval card:

   terminal(command="<REPO>/scripts/agent_install.sh", workdir="<repo>", timeout=600)

The unattended worker path is production-only and accepts no model-authored arguments.
The trusted operator may invoke explicit `--sandbox --home <non-default HERMES_HOME>`
arguments for the E2E staging path; sandbox targets a throwaway home, skips the
OS-isolation preflight, and injects NO prod credentials.

The script re-proves everything itself; it does not trust that you were spawned after
the gate. It verifies the approval card is `status=done` AND UNASSIGNED (only a human
can complete an unassigned card), names YOUR slug, carries the approved
`sha256:<64hex>`, and — because `HERMES_KANBAN_TASK` is set for you — is a DIRECT
parent of your card. It then hashes the membrane on disk against the approved hash,
runs the OS-isolation preflight (production only), and re-runs the static lint gate.
Only then does it stage one complete immutable release and activate the CLI profile,
gateway profile, global skill category, gallery card, and per-agent manifest through one
atomic `agent-releases/<slug>/current` pointer switch. The authoritative receipt is
`agents/<slug>.factory.json`; `.factory-manifest.json` is a locked compatibility index.
Production installs inject risk-class-filtered credentials by name before activation.

Do NOT improvise a second install path — no manual `cp` into `~/.hermes`, no hand-edited
config, no direct `.env` writes. Those are not allowlisted and are not your job.

## Quick Reference

### Exit codes

- **exit 77 — no valid human approval bound to this slug+hash.** The approval card is
  missing, not done, assigned (a worker touched it), names a different slug, or carries
  no hash — or it is not your direct parent. DO NOT RETRY. The approval itself is wrong
  or forged; re-running cannot fix it. Block your card with the script's refusal line
  and escalate to the human.
- **exit 78 — the membrane on disk does not hash to the approved hash.** The bytes
  changed after the human approved them (swapped content). DO NOT RETRY and do not
  "re-emit to make the hash match" — that defeats the binding. Block and escalate: the
  human must re-review and complete a FRESH approval card for the new hash.
- **exit 79 — OS-isolation preflight failed.** The production host has no distinct ops
  uid (`HERMES_GATEWAY_UID` undeclared or equal to yours), the ops `.env` is not
  600/400, or the `.ops-sentinel` is missing — the gateway uid could read the ops
  membrane. This is Gate 1 and it is ship-blocking. Report the exact preflight lines
  and STOP; a human must provision the isolation. For a test install, run `--sandbox`
  instead — never weaken the prod check.
- **exit 1 — the membrane failed the lint gate.** Should be near-impossible after a
  hash match (the approved bytes passed lint at eval), so it means the approved
  artifact itself is bad or the golden pack drifted since approval. Block with the
  lint output; the fix flows back through the pipeline (re-emit), never through a
  hand-edit here.

Any non-zero exit: do NOT complete green. Block your card with the real (redacted)
error. A refused install is a human escalation, not an auto-retry.

## Procedure

### Record the receipt

On `INSTALL: OK`, your handoff summary MUST carry:

1. **The content hash** — the approved `sha256:<64hex>` the script echoed (this is the
   audit link from the human's approval to the installed bytes).
2. **The install path** — the target `HERMES_HOME` and `profiles/<slug>/`.
3. **The sandbox flag** — `sandbox=true|false`, so nobody mistakes a staging install
   for a production mint.
4. **A restart-required note** — per the restart matrix below; for a messaging-class
   agent, say explicitly that the adapter is NOT live until the gateway restarts.

NEVER put a credential, token, or secret value into the summary, the board, or a log
line. The script injects credentials by name only; keep it that way.

### Apply the restart matrix

- **Zero restart** — gallery card (`agents/<slug>.md`), active-release receipt
  (`agents/<slug>.factory.json`), compatibility index (`.factory-manifest.json`), and
  agent-bind: the gateway resolves
  `agent-profiles/<slug>/SOUL.md` and the pre-written `profiles/<slug>/config.yaml`
  lazily on the first request, so a readonly/readonly-connectors agent is usable at
  once.
- **Restart REQUIRED** — **messaging adapters**: a messaging-class agent's chat
  platform adapter only starts when the gateway boots, so the agent cannot receive
  messages until a restart. Note this in your handoff; the restart itself is an operator
  action, not yours.
- **Note on `membrane_bound`:** manufactured business agents are deliberately NOT
  membrane-bound (binding would repoint their skill home and drop the global `core`
  bundle), so no restart is needed for permission binding — their deny guardrails enforce
  on the CLI path, and the install already published their skill category into the global
  pool for the gateway path. `gateway.membrane_bound` remains an opt-in mechanism for
  self-contained ops profiles only; if you ever install one, its binding needs a gateway
  re-read (restart).

### Update or revoke

- `--update` activates a complete new release with one atomic pointer switch. It is
  gated on a FRESH approval card carrying the NEW hash; a spent approval never
  authorizes new bytes.
- `--revoke` removes the active pointer first, then the managed links, release, and
  compatibility-index entry; it still demands a valid approval card naming the slug.

## Pitfalls

### Rules

1. **Human gate is inviolable** — install only after the human completed the AGENT-MINT
   approval card. You can NEVER complete that card yourself: it is unassigned, and the
   CLI gate guard refuses a worker (`HERMES_KANBAN_TASK` set) completing an unassigned
   card. Do not try, do not ask another agent to, do not mint a substitute card.
2. **One allowlisted script** — run exactly `<REPO>/scripts/agent_install.sh`; no
   manual copies, no config hand-edits, no second path.
3. **77/78 are terminal** — a bad approval or swapped bytes is escalation material,
   never a retry; only a fresh human approval on the true hash unblocks.
4. **79 stops production** — no OS isolation means no prod install, full stop;
   `--sandbox` is the only test detour and it must never target the default home.
5. **Guard credentials** — injection is by allowlisted name (factory-keys.yaml per
   risk class) from the ops `.env`; never echo a value anywhere.
6. **Record the mint** — hash, path, sandbox flag, restart note; the monitor and any
   future update/revoke key off this receipt.

## Verification

Before completing the card, verify the command exited zero, the emitted content hash
matches the approval, the receipt names the actual install path and sandbox state, and
the handoff records whether a gateway restart is required. Never report green from a
partial install or from a retried refusal.
