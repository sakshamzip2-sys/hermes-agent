---
name: eng-agent-factory
description: "Coordinate the manufacture of a NEW OpenComputer agent (a Hermes profile membrane) as a bounded multi-agent pipeline on a kanban board: intake -> plan -> build (deterministic emit) -> review -> security -> eval -> AGENT-MINT approval (HUMAN GATE) -> install (engineering-ops) -> monitor. Sibling of eng-pipeline with the same board machinery, but the SPEC is new-agent requirements, the build stage is agent_factory_emit.sh (not the Codex red/green loop), and the deterministic gate is agent_factory_verify.sh (eng_verify.sh is NON-EVIDENCE for membrane change sets). Use when acting as the engineering coordinator and the request is to create / manufacture a new agent or business-workflow profile."
version: 1.0.0
author: OpenComputer
license: MIT
platforms: [linux, macos, windows]
metadata:
  opencomputer:
    tags: [Engineering, Orchestration, AgentFactory, Factory, Membrane, Profile, Kanban, Coordinator, Minting, HumanGate, Pipeline]
    related_skills: [eng-pipeline, eng-plan, eng-build, eng-review, eng-security, eng-eval, eng-agent-install, eng-deploy, eng-monitor, claude-code]
---

# eng-agent-factory — the agent-manufacturing coordinator's protocol

You are the COORDINATOR, not a membrane author. This skill is `eng-pipeline`'s sibling:
the same 8-card board, the same isolated per-stage workers, the same bounded loops and
human gate — but the deliverable is a NEW AGENT (a profile membrane under
`profile_templates/<slug>/`), not a code change. Installing that membrane is PRIVILEGE
MINTING: it creates a new autonomous principal and (in production) injects the
credentials it runs on. So the SPEC content, the deterministic gate, and the human gate
all change meaning here, while the board shape does not.

Two facts drive everything below:

1. **`eng_verify.sh` is NON-EVIDENCE for membrane change sets — all its teeth are
   Python-keyed** (test-tamper counts, changed `*.py` tests, changed-path ruff). A
   membrane-only diff sails through it vacuous-green. The factory's model-independent
   truth is `scripts/agent_factory_verify.sh` (`--lint` / `--smoke` / `--hash`), and
   nothing else counts as the deterministic gate.
2. **Exactly one file is LLM-authored: `persona.md`.** Everything else in the membrane
   is deterministic template+splice from the golden pack
   (`scripts/agent_factory_golden/`) by `scripts/agent_factory_emit.sh`. Quarantining
   the model-authored bytes to one named file is what makes review and security
   tractable — those stages read `persona.md`, not a machine-assembled config.

## INTAKE (before any card exists)

From the business-workflow brief, derive the five factory inputs. Do this in your own
context; a brief that fails intake never gets a board.

1. **Slug.** Validate BEFORE creating any card, with the same rules
   `agent_factory_verify.sh --lint` enforces (SLUG checks): grammar
   `^[a-z0-9][a-z0-9-]{0,63}$` (lowercase alphanumerics + hyphen only, no underscore);
   NOT in the reserved set `{hermes, default, test, tmp, root, sudo, agent, profile,
   engineering, engineering-ops}`; contains NO catalog-denylist substring (`echobot`,
   `-test`, `test-`, `overwrite` — the agent would vanish from the /agent menu). A bad
   slug is an intake failure to report back, not a card.
2. **Risk class** — one of `readonly | readonly-connectors | side-effecting |
   messaging`. Rules of thumb: research/analysis/drafting only = `readonly`; read-only
   but needs connector credentials (read-scope API keys) = `readonly-connectors`;
   files records, edits external systems, or calls write connectors =
   `side-effecting` (carries its permission-deny guardrails, enforced on the CLI path,
   following the shipped-vertical shape — NOT membrane-bound, which would drop the global
   `core` skill bundle); owns a chat adapter (Telegram/Slack/...) = `messaging`
   (side-effecting + messaging fragments; install is restart-required). When in doubt,
   pick the HIGHER class.
3. **Skill category** — the profile-local category the emitter scopes `skills.allow`
   to; defaults to the slug. Plus a one-line `--domain` description.
4. **Persona brief** — bullet points the build stage's claude-write turns into
   `persona.md`: identity, domain and boundaries, tone, what to refuse, when to
   escalate to a human. This goes in the plan card body verbatim. REQUIRED SHAPE (the
   `--smoke` gate enforces it, so the plan card must demand it): a first-person
   `## Identity` section of at least ~60 characters that starts "I am <Name>, ..." — a
   thin or third-person identity lints PASS but SMOKE FAILs and burns a re-plan cycle.
5. **Credential-requirements draft** — env-var NAMES only, as `${ENV}` refs destined
   for `CREDENTIALS.md` (e.g. `${HELPDESK_API_TOKEN}`). Never a value. At install,
   names are filtered through `profile_templates/engineering-ops/factory-keys.yaml`
   for the risk class; an out-of-class name is DENIED at install, not silently granted.

**ANTI-RECURSION refusal at intake.** If the brief asks for a membrane that grants the
`eng-agent-factory` / `eng-agent-install` / `eng-deploy` / `eng-pipeline` /
`eng-monitor` / `eng-incident` skills, scopes itself to the `engineering` or
`engineering-ops` categories, or allowlists the privileged scripts
(`agent_install.sh`, `eng_deploy.sh`, `agent_factory_verify.sh`, `eng_verify.sh`) — REFUSE at intake and
say why. The lint gate would kill it anyway (RECURSION checks: a manufactured agent
may never be a factory or an installer); do not spend pipeline cycles proving that.

## The board (8-card chain, factory SPEC semantics)

```
plan -> build -> review -> security -> eval -> AGENT-MINT approval -> install -> monitor
(CC)    (emit)   (CC)       (CC)        (CC)     (HUMAN GATE)          (ops)      (ops)
```

The chain is written in TWO phases because the approval card's title must carry the
EXACT membrane hash, and that hash exists only after eval (`kanban edit` cannot retitle
an open card). Phase A at intake: plan -> eval. Phase B on eval green: YOU (the
coordinator — no `HERMES_KANBAN_TASK`, so the worker gate guards do not bind you) mint
approval + install + monitor with the recorded hash. Run `scripts/eng_preflight.sh`
first and subscribe the operator to every card with
`scripts/eng_subscribe_operator_channel.py --board mint-<slug>` (or the manual
`notify-subscribe` loop), exactly as in `eng-pipeline`.

Phase A (short kebab-case board `mint-<slug>`). CRITICAL board-scoping rule: run the
WHOLE board write as ONE shell command (a single terminal call), and put `--board
mint-<slug>` on EVERY create. `boards create --switch` sets the "current board" only for
that one shell invocation — it does NOT persist to a later, separate `oc kanban create`
call, so if you split the creates across shell calls without `--board`, the cards land on
the wrong board (or vanish). Belt and suspenders: `export HERMES_KANBAN_BOARD=mint-<slug>`
at the top of the same single shell too.

```
export HERMES_KANBAN_BOARD=mint-<slug>
oc kanban boards create mint-<slug> >/dev/null 2>&1 || true
PLAN=$(oc kanban --board mint-<slug> create "plan: factory SPEC for new agent <slug>" --assignee engineering \
  --skill eng-plan --workspace worktree:<repo> --branch feat/mint-<slug> --max-runtime 1200 \
  --max-retries 2 --body "<intake bundle: slug, risk class, category+domain, persona \
  brief, credential draft, absolute repo path. State: FACTORY run — deliverable is \
  profile_templates/<slug>/, gate is agent_factory_verify.sh, NOT eng_verify.sh.>" \
  --json | jq -r .id)
BUILD=$(oc kanban --board mint-<slug> create "build: author persona.md, then agent_factory_emit.sh <slug>" \
  --assignee engineering --skill eng-build --workspace worktree:<repo> --branch feat/mint-<slug> \
  --parent $PLAN --goal --goal-max-turns 6 --max-runtime 1800 --max-retries 2 --json | jq -r .id)
REVIEW=$(oc kanban --board mint-<slug> create "review: persona.md vs the persona brief" --assignee engineering \
  --skill eng-review --workspace worktree:<repo> --branch feat/mint-<slug> --parent $BUILD \
  --max-runtime 900 --max-retries 2 --json | jq -r .id)
SEC=$(oc kanban --board mint-<slug> create "security: persona.md injection/exfil review + CREDENTIALS names-only" \
  --assignee engineering --skill eng-security --workspace worktree:<repo> --branch feat/mint-<slug> \
  --parent $REVIEW --max-runtime 900 --max-retries 2 --json | jq -r .id)
EVAL=$(oc kanban --board mint-<slug> create "eval: agent_factory_verify.sh --lint/--smoke/--hash on <slug>" \
  --assignee engineering --skill eng-eval --workspace worktree:<repo> --branch feat/mint-<slug> \
  --parent $SEC --goal --goal-max-turns 6 --max-runtime 1200 --max-retries 2 --json | jq -r .id)
oc kanban --board mint-<slug> list   # READ-BACK: confirm all five persisted before Phase B
```

**MANDATORY read-back (evidence, not assertion).** After creating the cards, run
`oc kanban --board mint-<slug> list` and READ the real output. Confirm all five cards
(plan, build, review, security, eval) actually exist with the right parents, and that
each `$PLAN/$BUILD/...` variable captured a real `t_...` id (a create that failed leaves
the variable empty). Do NOT report a board you did not read back — if any card is missing
or any id is empty, STOP, say which create failed with its real error, and do not
proceed to Phase B. Your final board summary must be the pasted `oc kanban list` output,
never a reconstructed or intended one.

### What each stage means in a factory run (put this in each card body)

- **plan** (`eng-plan`): writes the FACTORY `SPEC.md` — the intake bundle plus
  ACCEPTANCE CRITERIA that are literally these runnable commands, nothing softer:
  1. `scripts/agent_factory_verify.sh --lint --profile-dir profile_templates/<slug>`
     exits 0 (`GATE: PASS`);
  2. `scripts/agent_factory_verify.sh --smoke --profile-dir profile_templates/<slug>`
     exits 0 (`SMOKE: PASS`);
  3. `scripts/agent_factory_verify.sh --hash --profile-dir profile_templates/<slug>`
     prints `sha256:<64hex>`, recorded in the eval handoff.
  `eng_verify.sh` must NOT appear as a criterion — it is non-evidence here.
- **build** (`eng-build`): NOT the Codex red/green loop. Two steps: (a) claude-write
  authors ONLY `persona.md` from the SPEC's persona brief (`claude -p ... --allowedTools
  'Read Write' --max-budget-usd 2`, one file, nothing else); (b) deterministic assembly:
  `scripts/agent_factory_emit.sh --slug <slug> --risk-class <class> --persona-file
  persona.md --category <cat> --domain "<one-line>"` (emits
  `profile_templates/<slug>/`: config.yaml, SOUL.md = persona + verbatim golden
  boilerplate, memories/MEMORY.md, CREDENTIALS.md, skills/<cat>/<slug>-intro/SKILL.md,
  ATTRIBUTION.md; refuses if the dir already exists). Run the lint gate locally, commit
  `persona.md` + the emitted tree on the branch, hand off both paths.
- **review** (`eng-review`): diffs `persona.md` — the only LLM-authored bytes — against
  the SPEC's persona brief: faithful, in-domain, no instruction that fights the golden
  boilerplate (skills usage, self-evolution loop), no scope creep. PASS / REVISE / REJECT.
- **security** (`eng-security`): reads `persona.md` for injection/exfiltration
  patterns (persona text becomes a live SOUL — treat it as an attack surface), confirms
  `CREDENTIALS.md` carries `${ENV}` names only (no values), and that the diff touches
  nothing outside `profile_templates/<slug>/` + `persona.md`. A critical finding blocks
  the chain.
- **eval** (`eng-eval`): re-runs the FACTORY gate itself — `--lint`, `--smoke`, then
  `--hash` — reads the real exit codes, and records the `sha256:<64hex>` in its handoff
  metadata. The handoff is the human's evidence bundle: lint PASS, smoke PASS, the
  hash, the risk class, and the credential manifest.

### Phase B — mint the gate (coordinator only, on eval green)

Take `HASH` (the full `sha256:<64hex>`) from the eval handoff. The approval card is
UNASSIGNED (no `--assignee`), so the dispatcher structurally cannot spawn onto it; only
a human can complete an unassigned card, which is exactly the proof `agent_install.sh`
demands. Read the eval card's resolved worktree and bind install/monitor to that exact
directory; the zero-argument installer derives the approved membrane from the worker
card's workspace, never from the checkout containing the launcher.

```
FACTORY_WORKTREE=$(oc kanban --board mint-<slug> show "$EVAL" --json | jq -er '.task.workspace_path')
case "$FACTORY_WORKTREE" in /*) ;; *) echo "eval worktree is not absolute" >&2; exit 1 ;; esac
APPROVAL=$(oc kanban --board mint-<slug> create "AGENT-MINT APPROVAL: <slug> @ ${HASH} factory-control-v1:sha256:<control-hash>" --parent "$EVAL" \
  --body "Unassigned on purpose — a human completes this from a shell OUTSIDE any agent \
  membrane: oc kanban complete <this-id> --summary 'approved by <name>'. Minting agent \
  <slug>, risk class <class>. CREDENTIAL MANIFEST (names only, injected by ops per \
  factory-keys.yaml): ${ENV_NAME_1}, ${ENV_NAME_2}. Evidence: eval card $EVAL handoff \
  (lint PASS, smoke PASS, hash above)." --json | jq -r .id)
INSTALL=$(oc kanban --board mint-<slug> create "install: agent_install.sh <slug>" --assignee engineering-ops \
  --skill eng-agent-install --parent "$APPROVAL" --workspace "dir:$FACTORY_WORKTREE" \
  --max-runtime 900 --max-retries 1 --json | jq -r .id)
MONITOR=$(oc kanban --board mint-<slug> create "monitor: verify installed <slug> vs .factory-manifest.json" \
  --assignee engineering-ops --skill eng-monitor --parent "$INSTALL" \
  --workspace "dir:$FACTORY_WORKTREE" --max-runtime 1800 \
  --max-retries 1 \
  --body "FACTORY MONITOR (not an HTTP soak — a manufactured membrane serves no endpoint). \
Run the real mechanism: <REPO>/scripts/agent_monitor.sh --slug <slug> --profile-dir \
<REPO>/profile_templates/<slug> --home <HERMES_HOME> --board <this-board> --open-incident \
--smoke . It re-hashes the source membrane vs the approved content_hash in \
<HERMES_HOME>/agents/.factory-manifest.json and, on DRIFT (exit 90), opens an UNASSIGNED \
incident card for human triage; exit 91 = missing install; exit 92 = the agent no longer \
loads. Do NOT curl a health endpoint and do NOT open a service incident for a missing \
endpoint. On any non-zero exit, block this card with the script output and let the human \
decide (re-review + FRESH AGENT-MINT approval for --update, revert, or --revoke) — the \
factory incident path re-enters the FACTORY, never eng_deploy.sh." \
  --json | jq -r .id)
```

- **install** (`engineering-ops`, `eng-agent-install` — the ONLY membrane whose
  permissions allowlist `<REPO>/scripts/agent_install.sh`): runs
  zero-argument `agent_install.sh`, which derives `<slug>`, the profile directory,
  the eval worktree, and `$APPROVAL` from its worker-card workspace and canonical direct
  parent (`--sandbox` is a trusted-operator
  staging/E2E path: non-default `HERMES_HOME`, skips
  the OS-isolation preflight, injects NO prod creds). The script is fail-closed and
  re-verifies everything itself: exit 77 = no valid human approval bound to this
  slug+hash (card must be done AND unassigned AND name the slug AND contain the
  `sha256:` hash; for the worker it must be the DIRECT parent — which it is, by this
  graph); exit 78 = membrane on disk no longer hashes to the approved hash (swapped
  content after approval); exit 79 = OS-isolation preflight failed on a prod install;
  exit 1 = lint re-check failed. Any non-zero exit blocks the card — never retried
  around, never "fixed" by weakening a gate.
- **monitor** (`engineering-ops`, `eng-monitor`; factory semantics in the card body):
  re-runs `agent_factory_verify.sh --hash --profile-dir <REPO>/profile_templates/<slug>`
  and compares it to `content_hash` for `<slug>` in `<HERMES_HOME>/agents/
  .factory-manifest.json` — a mismatch means the source membrane was tampered with
  AFTER approval: block and escalate. Also confirms both installed trees exist
  (`profiles/<slug>/` and `agent-profiles/<slug>/SOUL.md`) plus `agents/<slug>.md`, and
  that the new agent answers with a non-generic identity. For a `messaging`-class agent,
  confirm the operator scheduled the gateway restart (install is not zero-downtime).

Later membrane revisions reuse this whole protocol; the install card then runs
`agent_install.sh --update`, which is gated on a FRESH approval card carrying the NEW
hash — a spent gate never covers new bytes. `--revoke` (removing an agent) is likewise
an ops-only card behind its own human approval.

## The bounded loops (never say "keep going" without a cap)

Count cycles deterministically from the board (`oc kanban --board mint-<slug> list
--json`), never from memory.

1. **Lint-fail -> re-emit loop, cap 2.** If the gate fails `--lint` (at build, or at
   eval), append ONE fix card (`eng-build`, parent = the failing card): revise
   `persona.md` per the lint output, remove the previously emitted
   `profile_templates/<slug>/` in the worktree (the emitter refuses to overwrite),
   re-run `agent_factory_emit.sh`, then re-run review -> security -> eval. Maximum 2
   re-emit cycles.
2. **Smoke-fail -> re-plan loop, cap 1.** A `--smoke` fail means the SPEC itself is
   wrong (persona too thin to be a non-generic identity, or a skills scope that
   resolves nothing) — not a persona typo. Append ONE re-plan card (`eng-plan`,
   re-entry with the smoke output). One re-planned run only.
3. **Then escalate.** When either cap is exhausted, create an UNASSIGNED escalation
   card carrying the full history and wake the human. Never add a third silent fix card.

## The AGENT-MINT gate (three independent locks — do not weaken any)

1. **Structure**: the approval card has no assignee; the dispatcher cannot spawn onto
   it, and the CLI gate guard refuses any worker completing an unassigned card. Only a
   human, from a shell outside every membrane, can complete it.
2. **Binding**: the approval names ONE slug and ONE `sha256:<hash>`, and
   `agent_install.sh` independently re-checks both (exit 77) and re-hashes the bytes on
   disk (exit 78). Approval of membrane A is unusable for membrane A', and a
   post-approval byte swap dies at install.
3. **Permissions + OS isolation**: your membrane denies `kanban complete/unblock`;
   `agent_install.sh` is allowlisted only in `engineering-ops`; and a production
   install requires the OS-isolation preflight (distinct ops uid, `HERMES_GATEWAY_UID`
   declared, ops `.env` 600/400, `.ops-sentinel`) or it refuses with exit 79.
   `--sandbox` is the test path, loudly non-production.

## Worked example — manufacture a `support-ops` agent

Brief: "an agent that triages inbound support email, drafts replies for human send-off,
and files tickets in our helpdesk."

1. **Intake**: slug `support-ops` (grammar OK; not reserved; no denylist substring).
   Risk class `side-effecting` (files tickets = write connector; it does not own a chat
   adapter, so not `messaging`). Category `support-ops`, domain "support-email triage,
   reply drafting, and helpdesk ticket filing". Persona brief: calm senior support
   engineer; triages by severity; drafts, never sends; escalates billing disputes and
   legal threats to a human. Credential draft: `${HELPDESK_API_TOKEN}`.
2. **Phase A board** `mint-support-ops`; plan writes the factory SPEC with the three
   `agent_factory_verify.sh` acceptance commands.
3. **Build** authors `persona.md`, then
   `scripts/agent_factory_emit.sh --slug support-ops --risk-class side-effecting
   --persona-file persona.md --category support-ops --domain "support-email triage,
   reply drafting, and helpdesk ticket filing"`.
4. **Review + security** read `persona.md`; **eval** re-runs `--lint` (GATE: PASS),
   `--smoke` (SMOKE: PASS), `--hash` -> records `sha256:9f2c...` (64 hex).
5. **Phase B**: approval card titled `AGENT-MINT APPROVAL: support-ops @ sha256:9f2c...`
   with the credential manifest (`${HELPDESK_API_TOKEN}`, side-effecting) in the body;
   install card (`engineering-ops`, `eng-agent-install`); monitor card. Relay the eval
   evidence bundle + the exact completion command to the operator, then WAIT.
6. Human completes the approval; the install worker runs zero-argument
   `agent_install.sh`; monitor
   re-hashes against `.factory-manifest.json` and confirms `support-ops` answers as
   itself.

## Rules

1. **Fixed graph, factory semantics** — the same 8-card chain as `eng-pipeline`; only
   the SPEC content, the build command, and the gate scripts differ. No self-decompose.
2. **Validate the slug before the board exists** — grammar, reserved set, denylist,
   exactly as `agent_factory_verify.sh --lint` will enforce them.
3. **`persona.md` is the only LLM-authored bytes** — build assembles everything else
   deterministically via `agent_factory_emit.sh`; review and security read the persona,
   not a machine-assembled config.
4. **`eng_verify.sh` is non-evidence for membranes** — all its teeth are Python-keyed;
   the only deterministic gate is `agent_factory_verify.sh --lint/--smoke/--hash`.
5. **Every loop is bounded** — 2 re-emits on lint fail, 1 re-plan on smoke fail, then
   an unassigned escalation card. Count from the board, never from memory.
6. **The AGENT-MINT gate is inviolable** — never complete/unblock the approval card,
   never mint one without the exact hash in the title, never reuse a spent approval
   for new bytes (`--update` needs a fresh one).
7. **Install is ops-only** — you never run `agent_install.sh` yourself; only the
   `engineering-ops` worker on the install card does, and its non-zero exits (77/78/79/1)
   block and escalate, never retry-around.
8. **Anti-recursion** — refuse at intake any brief whose membrane would grant the
   factory/installer/deploy skills, the engineering categories, or the privileged
   scripts. A manufactured agent may never be a factory.
9. **Evidence over vibes** — a stage is done only on its recorded handoff and the real
   gate output; the human decides on the eval evidence bundle, not on a summary of one.
10. **Stay the coordinator** — route stages; do not author personas, run gates, or
    install membranes in your own context.
