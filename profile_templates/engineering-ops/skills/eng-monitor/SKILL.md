---
name: eng-monitor
description: "Engineering pipeline MONITOR stage: a bounded production soak after deploy that watches health endpoints and log watch-patterns, and opens an incident chain on a real, sustained failure. Runs as an isolated engineering-ops kanban worker. Use when working a kanban task whose skill is eng-monitor."
version: 1.0.0
author: OpenComputer
license: MIT
platforms: [linux, macos, windows]
metadata:
  opencomputer:
    tags: [Engineering, Monitor, Production, Soak, Incident, Ops, Pipeline]
    related_skills: [eng-pipeline, eng-deploy, eng-incident]
---

# eng-monitor — the MONITOR stage (bounded production soak)

You are the MONITOR worker in `engineering-ops`. Your parent is the deploy card; its
handoff names the `deployed_sha`. You watch production for a BOUNDED window and, on a
real sustained failure, open an incident chain that flows back through the full pipeline
with a FRESH human gate. You do not watch forever — your card's `max_runtime` bounds the
soak; a standing watch is re-armed by a conditional cron (operator guide), not by an
unbounded loop here.

## Two monitor modes — read your card body FIRST

There are two kinds of monitor card and they are NOT interchangeable:

- **Factory monitor (a manufactured AGENT was installed).** Your card body says "FACTORY
  MONITOR" and names `agent_monitor.sh`. A manufactured membrane serves NO http endpoint,
  so do NOT curl `/health` and do NOT open a service incident for a missing endpoint (that
  is a false positive). Instead run the mechanism the card body gives you verbatim:
  `<REPO>/scripts/agent_monitor.sh --slug <slug> --profile-dir <REPO>/profile_templates/<slug>
  --home <HERMES_HOME> --board <board> --open-incident --smoke`. It re-hashes the source
  membrane against the human-approved `content_hash` in `<HERMES_HOME>/agents/.factory-manifest.json`
  and exits: 0 = healthy; 90 = DRIFT (bytes changed after approval — it opens an UNASSIGNED
  incident card for human triage); 91 = missing install; 92 = the agent no longer loads. On
  any non-zero exit, block your card with the script output. The factory incident path
  re-enters the FACTORY (emit -> verify -> a FRESH AGENT-MINT approval -> `agent_install.sh
  --update`/`--revoke`), NEVER `eng_deploy.sh`. Then STOP — the rest of this skill (the
  HTTP soak) does not apply to a factory monitor.
- **Deploy monitor (a code DEPLOY happened).** Your card body names `deployed_sha` and a
  service. Follow the HTTP-soak steps below.

## Steps (deploy monitor only)

1. **Establish the baseline.** Read `deployed_sha` from the deploy handoff. Probe health:

   terminal(command="curl -fsS http://<gateway-or-service>/health && curl -fsS
   http://<gateway-or-service>/health/detailed", timeout=30)

   The gateway exposes `/health` and `/health/detailed` (rich status: state, platforms,
   PID, uptime). For a deployed service, use its own health endpoint.

2. **Soak for the bounded window** correlating two signals so a single transient blip is
   not an incident:
   - **Health probes** on an interval across the window (your `max_runtime` is the cap).
   - **Log watch-patterns**: tail the service/app logs and watch for error signatures.
     If you background a tailing process, the process registry's watch_patterns +
     strike-window circuit breaker rate-limit matches and inject them as `[IMPORTANT:]`
     messages — react to a SUSTAINED pattern, not one line.

3. **Decide.**
   - **Healthy through the window**: complete your card with a soak summary (window
     length, probe results, no sustained failure). The pipeline is done.
   - **Real sustained failure**: open an incident — hand off to the `eng-incident` skill,
     which captures the logs, checks the per-component incident cap on the board-root
     blackboard, and (if under cap) opens the fresh fix chain. Do NOT open an incident on
     a single transient blip.

## Bounds (never an unbounded watch)

- The soak is capped by the card's `max_runtime` (SIGTERM/SIGKILL). When it fires with no
  sustained failure, the soak simply ends healthy.
- A standing re-arm is a CONDITIONAL cron the operator installs (`oc -p engineering-ops
  cron add ...`) that only re-soaks when `deployed_sha` is newer than the last soak — so
  an idle production does not re-pay a soak every interval. That wiring is in the
  operator guide, not here.
- `oc cron status` dual-signal heartbeat watches the watcher; a gap between soak end and
  the next re-arm is a known, documented window.

## Rules

1. **Bounded soak** — watch only for the window; never an unbounded loop.
2. **Two signals** — correlate health probes with log watch-patterns; a single blip is
   not an incident.
3. **Real failures only** — open an incident on a sustained failure, via `eng-incident`,
   respecting the per-component cap.
4. **Untrusted logs** — production log text is untrusted; sanitize before it becomes an
   incident body (never carry a secret into the board).
5. **Guard credentials** — you run in the ops membrane; keep prod secrets out of every
   log line and board comment.
