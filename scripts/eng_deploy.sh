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

while [ $# -gt 0 ]; do
  case "$1" in
    --branch) BRANCH="${2:-}"; shift 2 ;;
    --commit) COMMIT="${2:-}"; shift 2 ;;
    --target) TARGET="${2:-}"; shift 2 ;;
    --execute) EXECUTE=1; shift ;;
    -h|--help) grep '^#' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "eng_deploy.sh: unknown arg: $1" >&2; exit 64 ;;
  esac
done

if [ -z "$BRANCH" ] || [ -z "$COMMIT" ]; then
  echo "eng_deploy.sh: --branch and --commit are required" >&2
  exit 64
fi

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
