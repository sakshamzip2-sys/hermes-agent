#!/usr/bin/env bash
# eng_deploy.sh — the SINGLE allowlisted deploy entrypoint for the engineering pipeline.
#
# This is a SAFE PLACEHOLDER. Adopters replace the body with their real deploy command
# (App Runner deploy, VM redeploy, container push, etc.). It is the ONLY command the
# engineering-ops membrane's permissions allow for deploy (Bash(<REPO>/scripts/eng_deploy.sh*)),
# so the deploy stage cannot improvise a second path.
#
# It runs only AFTER a human completed the unassigned deploy-approval card (the kanban
# dispatcher spawns the deploy worker only once that gate is cleared). By default it runs
# in DRY-RUN mode and performs NO real deployment — it records what WOULD be deployed and
# exits 0, so the pipeline's deploy stage can fire end-to-end without touching production
# until an adopter wires a real target and passes --execute.
#
# Never echo a credential here. Prod secrets live in the engineering-ops profile .env and
# must be consumed by the real deploy command, never printed.
#
# Usage: eng_deploy.sh --branch <branch> --commit <sha> [--target <name>] [--execute]
set -euo pipefail

BRANCH=""
COMMIT=""
TARGET="${ENG_DEPLOY_TARGET:-staging}"
EXECUTE=0
APPROVAL_TASK=""

while [ $# -gt 0 ]; do
  case "$1" in
    --branch) BRANCH="${2:-}"; shift 2 ;;
    --commit) COMMIT="${2:-}"; shift 2 ;;
    --target) TARGET="${2:-}"; shift 2 ;;
    --approval-task) APPROVAL_TASK="${2:-}"; shift 2 ;;
    --execute) EXECUTE=1; shift ;;
    -h|--help) grep '^#' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "eng_deploy.sh: unknown arg: $1" >&2; exit 64 ;;
  esac
done

if [ -z "$BRANCH" ] || [ -z "$COMMIT" ]; then
  echo "eng_deploy.sh: --branch and --commit are required" >&2
  exit 64
fi

# --- INDEPENDENT HUMAN-APPROVAL RE-CHECK (do not trust "the dispatcher only spawned me
# after the gate") --------------------------------------------------------------------
# The deploy worker verifies for ITSELF that a human approved this deploy, so a rogue or
# minted deploy card (e.g. a worker that archived the approval, or created a fresh
# engineering-ops deploy card out of thin air) cannot deploy. The unforgeable signal: an
# ancestor card that is status=done AND UNASSIGNED. Only a human can complete an
# unassigned card — the worker gate guard (hermes_cli/kanban.py _worker_gate_violation)
# refuses a worker (HERMES_KANBAN_TASK set) completing an unassigned card — so a
# done+unassigned approval ancestor proves a human cleared the gate. (A worker that writes
# the SQLite DB directly or strips HERMES_KANBAN_TASK evades this — that is the documented
# OS-isolation boundary; run this membrane under a uid that cannot write the board DB.)
#
# FAIL-CLOSED (hardened after the agent-factory red-team, ADR-0002): this check is now
# UNCONDITIONAL. The prior guard ran ONLY `if [ -n "${HERMES_KANBAN_TASK:-}" ]`, so any
# principal that is neither a spawned worker nor a human (e.g. a manufactured autonomous
# agent with no worker env) skipped the gate entirely and deployed. That worker-vs-human
# dichotomy is invalid, so approval is verified in every invocation. Worker context
# (HERMES_KANBAN_TASK set) => walk the parent chain for a done+unassigned ancestor.
# Non-worker context => require --approval-task naming a done+unassigned card. Neither =>
# REFUSE. There is no skip env var.
approved="$(python3 - "${APPROVAL_TASK}" <<'PY' 2>/dev/null || echo ERROR
import os, sys
try:
    from hermes_cli import kanban_db as kb
except Exception:
    print("ERROR"); sys.exit(0)
explicit = (sys.argv[1] if len(sys.argv) > 1 else "") or ""
worker = os.environ.get("HERMES_KANBAN_TASK") or ""
board = os.environ.get("HERMES_KANBAN_BOARD") or None
if not worker and not explicit:
    print("NO_APPROVAL"); sys.exit(0)
try:
    conn = kb.connect(board=board)
except Exception:
    print("ERROR"); sys.exit(0)

def is_human_done(card):
    if card is None:
        return False
    assignee = (getattr(card, "assignee", "") or "").strip()
    status = getattr(card, "status", "") or ""
    return status == "done" and not assignee

if worker:
    # Walk the parent chain for a done + unassigned ancestor.
    seen, stack, found = set(), [worker], False
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        if len(seen) > 256:
            break
        try:
            for pid in kb.parent_ids(conn, cur):
                p = kb.get_task(conn, pid)
                if p is None:
                    continue
                if is_human_done(p):
                    found = True
                    stack = []
                    break
                stack.append(pid)
        except Exception:
            pass
    print("APPROVED" if found else "NOT_APPROVED")
else:
    # Non-worker: the explicit approval card itself must be done + unassigned.
    try:
        card = kb.get_task(conn, explicit)
    except Exception:
        card = None
    print("APPROVED" if is_human_done(card) else "NOT_APPROVED")
PY
)"
if [ "$approved" != "APPROVED" ]; then
  echo "eng_deploy.sh: REFUSE — no human approval for this deploy (got: ${approved})." >&2
  echo "  Worker runs need a done+UNASSIGNED approval ancestor; direct runs need" >&2
  echo "  --approval-task <id> naming a done+unassigned card. A deploy requires human approval." >&2
  exit 77
fi
echo "eng_deploy.sh: human-approval verified (done + unassigned gate card)."

STAMP="$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || echo unknown)"

if [ "$EXECUTE" -eq 0 ]; then
  echo "eng_deploy.sh: DRY-RUN (no real deploy performed)"
  echo "  would deploy branch=$BRANCH commit=$COMMIT target=$TARGET at $STAMP"
  echo "DEPLOY: DRY-RUN OK (branch=$BRANCH commit=$COMMIT target=$TARGET ts=$STAMP)"
  exit 0
fi

# --- REAL DEPLOY (adopters implement this block) ----------------------------------
# Replace with your real deploy command. Keep it a single reviewed operation; do NOT
# add force-push, reset --hard, or destructive git here (they are denied by policy).
echo "eng_deploy.sh: --execute requested but no real deploy target is wired in this template." >&2
echo "  Implement the REAL DEPLOY block in scripts/eng_deploy.sh before using --execute." >&2
exit 70
