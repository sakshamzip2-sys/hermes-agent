---
name: remote-delegation
description: "Decide whether to hand a subtask to a remote OpenComputer peer (delegate_remote / `oc peers`) instead of a local subagent. Use when a task would benefit from another machine or a peer with a capability this host lacks (a GPU box, a differently provisioned agent, work that must run near other data), when you see a configured peer and are weighing remote vs local, or when the user mentions peers, federation, or delegating across machines. Default is local: only go remote for a real reason."
version: 1.0.0
platforms: [linux, macos, windows]
metadata:
  opencomputer:
    tags: [delegation, peers, federation, remote, subagents, routing]
    related_skills: [parallel-agents, compose-skills]
---

# Remote delegation — peer vs local subagent

OpenComputer can hand a self-contained subtask to a **named remote OpenComputer
peer** over that peer's existing api_server. This is opt-in and minimal: it
reuses the peer's `POST /v1/chat/completions` surface, invents no new protocol,
and is **not** a federated mesh. The capability only exists once you configure a
peer; with zero peers the `delegate_remote` tool is absent.

## The decision: stay local unless there is a reason to leave

Default to a **local subagent** (`delegate_task`, `hermes flow`, `hermes team` —
see the `parallel-agents` skill). Local is cheaper, lower latency, shares this
host's filesystem and context, and is easier to verify. Only reach for a remote
peer when one of these is true:

| Prefer **local subagent** | Prefer **remote peer** (`delegate_remote`) |
|---|---|
| The work touches this host's files, repo, or running state | The work must run on a different machine (data residency, network locality) |
| It is a normal decomposition of the current task | The peer has a capability this host lacks (GPU, special tools, a different profile/model) |
| You need tight back-and-forth or shared scratch space | The subtask is self-contained and returns a single result |
| Latency and token cost matter | You deliberately want to offload load to another box |
| No peer is configured | A peer is configured and its `token_env` is set |

If you are unsure, stay local. A remote round-trip adds a network hop, a second
agent's cost, and a trust boundary.

## How to use it

1. **Check / add a peer (operator step, usually the user):**

   ```bash
   oc peers add worker-a --base-url http://10.0.0.5:8642 \
       --token-env WORKER_A_TOKEN --capabilities gpu,research
   oc peers list           # shows each peer and whether its token env var is set
   oc peers ping worker-a  # confirm reachability
   ```

   The peer stores only the **name** of the env var that holds the bearer token
   (`token_env`), never the token itself. Export that env var before delegating.

2. **Delegate a subtask (in-session):** call the `delegate_remote` tool with the
   peer name and a fully self-contained `task` prompt. The remote runs it on its
   own agent and returns the result:

   ```json
   {"peer": "worker-a", "task": "Summarize the attached benchmark and report the p95 latency."}
   ```

   The tool returns `{"peer": ..., "ok": true, "result": "<remote answer>"}` on
   success, or `{"ok": false, "error": "..."}` (unknown peer, unset token env,
   network/HTTP error). On any failure, fall back to doing the work locally.

## Guardrails

- **Self-contained tasks only.** The peer does not share this host's files or
  conversation. Put everything it needs into the `task` prompt.
- **Trust the boundary deliberately.** You are sending the task text to another
  machine and authenticating with that machine's bearer token. Do not delegate
  secrets or anything the peer should not see.
- **One hop, not a mesh.** Delegate to a peer to get a result; do not build deep
  remote-of-remote chains. For multi-step orchestration on *this* host, use the
  `parallel-agents` tools instead.
- **Default OFF.** If `oc peers list` shows nothing, there is no remote option —
  do the work locally.
