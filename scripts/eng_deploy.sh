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
# Usage: eng_deploy.sh --branch <branch> --commit <sha> [--target <name>] [--wheel <path>] [--deploy-task <id>] [--approval-task <id>] [--execute]
set -euo pipefail

BRANCH=""
COMMIT=""
TARGET="${ENG_DEPLOY_TARGET:-staging}"
WHEEL="${ENG_DEPLOY_WHEEL:-}"
EXECUTE=0
APPROVAL_TASK=""
DEPLOY_TASK="${HERMES_KANBAN_TASK:-}"
APPROVAL_TOKEN="${ENG_DEPLOY_APPROVAL_TOKEN:-}"
APPROVAL_PUBLIC_KEY_FILE="/root/.hermes/deploy-approval/public-key.pem"
MAYA_HOST="${ENG_DEPLOY_MAYA_HOST:-root@100.124.164.84}"
MAYA_SERVICE="${ENG_DEPLOY_MAYA_SERVICE:-hermes-gateway.service}"
MAYA_HEALTH_URL="${ENG_DEPLOY_MAYA_HEALTH_URL:-http://127.0.0.1:8642/health}"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

resolve_repo_python() {
  local path_py candidate cwd_root
  cwd_root="$(git -C "${PWD:-.}" rev-parse --show-toplevel 2>/dev/null || true)"
  for candidate in "$cwd_root/.venv/bin/python3" "$cwd_root/.venv/bin/python" \
                   "$cwd_root/venv/bin/python3" "$cwd_root/venv/bin/python" \
                   "$REPO_ROOT/.venv/bin/python3" "$REPO_ROOT/.venv/bin/python" \
                   "$REPO_ROOT/venv/bin/python3" "$REPO_ROOT/venv/bin/python"; do
    [ -n "$candidate" ] && [ -x "$candidate" ] && { printf '%s\n' "$candidate"; return 0; }
  done
  path_py="$(command -v python3 2>/dev/null || true)"
  case "$path_py" in
    /usr/bin/python3|/Library/Developer/CommandLineTools/usr/bin/python3|"") ;;
    *) printf '%s\n' "$path_py"; return 0 ;;
  esac
  if [ -n "${VIRTUAL_ENV:-}" ]; then
    for candidate in "$VIRTUAL_ENV/bin/python3" "$VIRTUAL_ENV/bin/python"; do
      [ -x "$candidate" ] && { printf '%s\n' "$candidate"; return 0; }
    done
  fi
  [ -n "$path_py" ] && printf '%s\n' "$path_py" || printf '%s\n' python3
}
PYTHON_BIN="$(resolve_repo_python)"

while [ $# -gt 0 ]; do
  case "$1" in
    --branch) BRANCH="${2:-}"; shift 2 ;;
    --commit) COMMIT="${2:-}"; shift 2 ;;
    --target) TARGET="${2:-}"; shift 2 ;;
    --wheel) WHEEL="${2:-}"; shift 2 ;;
    --approval-task) APPROVAL_TASK="${2:-}"; shift 2 ;;
    --deploy-task|--task-id) DEPLOY_TASK="${2:-}"; shift 2 ;;
    --execute) EXECUTE=1; shift ;;
    -h|--help) grep '^#' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "eng_deploy.sh: unknown arg: $1" >&2; exit 64 ;;
  esac
done

if [ -n "${ENG_DEPLOY_APPROVAL_PUBLIC_KEY_FILE:-}" ]; then
  echo "eng_deploy.sh: REFUSE - caller-supplied approval public-key file is not allowed." >&2
  echo "  Install the trusted verification key at /root/.hermes/deploy-approval/public-key.pem instead." >&2
  exit 77
fi
if [ -n "${ENG_DEPLOY_APPROVAL_PUBLIC_KEY:-}" ]; then
  echo "eng_deploy.sh: ignoring caller-supplied approval public key; using deploy-side trust anchor." >&2
fi

if [ -z "$BRANCH" ] || [ -z "$COMMIT" ]; then
  echo "eng_deploy.sh: --branch and --commit are required" >&2
  exit 64
fi

# --- INDEPENDENT HUMAN-APPROVAL RE-CHECK (do not trust "the dispatcher only spawned me
# after the gate") --------------------------------------------------------------------
# The deploy worker verifies for ITSELF that a human approved THIS deploy task, so a
# rogue or minted deploy card cannot deploy by pointing at some floating approval card.
# The CLI-abiding signal is a DIRECT PARENT card that is status=done AND UNASSIGNED
# with a real Kanban `completed` event. Only a human should complete an unassigned card:
# the worker gate guard (hermes_cli/kanban.py _worker_gate_violation) refuses a worker
# (HERMES_KANBAN_TASK set) completing one. The completion-event backstop makes a bare
# `UPDATE tasks SET status='done', assignee=NULL` fail closed; stronger protection against
# arbitrary DB writers still needs a non-board approval anchor.
#
# FAIL-CLOSED (hardened after the agent-factory red-team, ADR-0002): this check is now
# UNCONDITIONAL. The prior guard ran ONLY `if [ -n "${HERMES_KANBAN_TASK:-}" ]`, so any
# principal that is neither a spawned worker nor a human (e.g. a manufactured autonomous
# agent with no worker env) skipped the gate entirely and deployed. That worker-vs-human
# dichotomy is invalid, so approval is verified in every invocation. Worker context
# Every invocation must name the deploy task: workers get it from HERMES_KANBAN_TASK,
# direct/manual calls pass --deploy-task. The approval must be a direct parent of that
# deploy task. --approval-task narrows which parent is accepted; without it, exactly one
# done+unassigned direct parent must exist.
approved="$("$PYTHON_BIN" - "${APPROVAL_TASK}" "${DEPLOY_TASK}" <<'PY' 2>/dev/null || echo ERROR
import os, sys
try:
    from hermes_cli import kanban_db as kb
except Exception:
    print("ERROR"); sys.exit(0)
explicit = (sys.argv[1] if len(sys.argv) > 1 else "") or ""
deploy_task = (sys.argv[2] if len(sys.argv) > 2 else "") or ""
board = os.environ.get("HERMES_KANBAN_BOARD") or None
if not deploy_task:
    print("NO_DEPLOY_TASK"); sys.exit(0)
try:
    conn = kb.connect(board=board)
except Exception:
    print("ERROR"); sys.exit(0)

def has_completion_event(task_id):
    try:
        row = conn.execute(
            "SELECT 1 FROM task_events WHERE task_id = ? AND kind = 'completed' LIMIT 1",
            (task_id,),
        ).fetchone()
    except Exception:
        return False
    return row is not None

def is_human_done(card):
    if card is None:
        return False
    assignee = (getattr(card, "assignee", "") or "").strip()
    status = getattr(card, "status", "") or ""
    task_id = getattr(card, "id", "") or ""
    return status == "done" and not assignee and has_completion_event(task_id)

try:
    deploy = kb.get_task(conn, deploy_task)
except Exception:
    deploy = None
if deploy is None:
    print("NO_DEPLOY_TASK"); sys.exit(0)
try:
    parents = list(kb.parent_ids(conn, deploy_task))
except Exception:
    print("ERROR"); sys.exit(0)
if explicit:
    if explicit not in parents:
        print("APPROVAL_NOT_PARENT"); sys.exit(0)
    try:
        card = kb.get_task(conn, explicit)
    except Exception:
        card = None
    print(f"APPROVED:{explicit}" if is_human_done(card) else "NOT_APPROVED")
else:
    approved = []
    for pid in parents:
        try:
            card = kb.get_task(conn, pid)
        except Exception:
            card = None
        if is_human_done(card):
            approved.append(pid)
    if len(approved) == 1:
        print(f"APPROVED:{approved[0]}")
    elif not approved:
        print("NOT_APPROVED")
    else:
        print("AMBIGUOUS_APPROVAL")
PY
)"
case "$approved" in
  APPROVED:*) VERIFIED_APPROVAL_TASK="${approved#APPROVED:}" ;;
  *)
    echo "eng_deploy.sh: REFUSE — no human approval for this deploy (got: ${approved})." >&2
    echo "  Deploy runs need a deploy task with a done+UNASSIGNED direct-parent approval card;" >&2
    echo "  workers use HERMES_KANBAN_TASK, direct runs must pass --deploy-task <id>." >&2
    exit 77
    ;;
esac

signed_approval="$("$PYTHON_BIN" - "${APPROVAL_TOKEN}" "${APPROVAL_PUBLIC_KEY_FILE}" "${BRANCH}" "${COMMIT}" "${DEPLOY_TASK}" "${VERIFIED_APPROVAL_TASK}" <<'PY' 2>/dev/null || echo ERROR
import base64
import json
import os
import stat
import sys
import time

try:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
except Exception:
    print("NO_APPROVAL_CRYPTO")
    sys.exit(0)

token, key_file, branch, commit, deploy_task, approval_task = sys.argv[1:7]

def b64url_decode(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))

TRUSTED_PUBLIC_KEY_FILE = "/root/.hermes/deploy-approval/public-key.pem"


def load_public_key(file_name):
    if not file_name:
        return None, "NO_APPROVAL_PUBLIC_KEY"
    try:
        trusted = os.path.realpath(TRUSTED_PUBLIC_KEY_FILE)
        actual = os.path.realpath(file_name)
    except Exception:
        return None, "BAD_APPROVAL_PUBLIC_KEY"
    if actual != trusted:
        return None, "BAD_APPROVAL_PUBLIC_KEY"
    try:
        st = os.stat(actual)
        parent_st = os.stat(os.path.dirname(actual))
    except Exception:
        return None, "NO_APPROVAL_PUBLIC_KEY"
    if st.st_uid != os.geteuid() or parent_st.st_uid != os.geteuid():
        return None, "BAD_APPROVAL_PUBLIC_KEY"
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return None, "BAD_APPROVAL_PUBLIC_KEY"
    if parent_st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return None, "BAD_APPROVAL_PUBLIC_KEY"
    try:
        with open(actual, "r", encoding="utf-8") as handle:
            text = handle.read().strip()
    except Exception:
        return None, "BAD_APPROVAL_PUBLIC_KEY"
    if not text:
        return None, "NO_APPROVAL_PUBLIC_KEY"
    try:
        if "BEGIN PUBLIC KEY" in text:
            key = serialization.load_pem_public_key(text.encode("utf-8"))
            if not isinstance(key, Ed25519PublicKey):
                return None, "BAD_APPROVAL_PUBLIC_KEY"
            return key, None
        raw = base64.b64decode(text, validate=True)
        return Ed25519PublicKey.from_public_bytes(raw), None
    except Exception:
        return None, "BAD_APPROVAL_PUBLIC_KEY"

if not token:
    print("NO_SIGNED_APPROVAL")
    sys.exit(0)
parts = token.split(".")
if len(parts) != 2:
    print("BAD_APPROVAL_TOKEN")
    sys.exit(0)
payload_b64, sig_b64 = parts
public_key, err = load_public_key(key_file)
if err:
    print(err)
    sys.exit(0)
try:
    payload_raw = b64url_decode(payload_b64)
    signature = b64url_decode(sig_b64)
    public_key.verify(signature, payload_b64.encode("ascii"))
    payload = json.loads(payload_raw.decode("utf-8"))
except (InvalidSignature, Exception):
    print("BAD_APPROVAL_TOKEN")
    sys.exit(0)
expected = {
    "v": 1,
    "scope": "eng-deploy-approval",
    "branch": branch,
    "commit": commit,
    "deploy_task": deploy_task,
    "approval_task": approval_task,
}
for key, value in expected.items():
    if payload.get(key) != value:
        print("APPROVAL_TOKEN_MISMATCH")
        sys.exit(0)
try:
    exp = int(payload.get("exp", 0))
except Exception:
    print("BAD_APPROVAL_TOKEN")
    sys.exit(0)
if exp < int(time.time()):
    print("APPROVAL_TOKEN_EXPIRED")
    sys.exit(0)
if not payload.get("nonce"):
    print("BAD_APPROVAL_TOKEN")
    sys.exit(0)
print("SIGNED_APPROVAL_OK")
PY
)"
if [ "$signed_approval" != "SIGNED_APPROVAL_OK" ]; then
  echo "eng_deploy.sh: REFUSE — signed approval token invalid for this deploy (got: ${signed_approval})." >&2
  echo "  Deploy runs need both the done+UNASSIGNED direct-parent approval card and" >&2
  echo "  ENG_DEPLOY_APPROVAL_TOKEN verified against the fixed deploy-side trust anchor /root/.hermes/deploy-approval/public-key.pem, bound to branch/commit/task ids." >&2
  exit 77
fi
echo "eng_deploy.sh: human-approval verified (done + unassigned gate card + signed approval token)."

STAMP="$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || echo unknown)"

if [ "$EXECUTE" -eq 0 ]; then
  echo "eng_deploy.sh: DRY-RUN (no real deploy performed)"
  echo "  would deploy branch=$BRANCH commit=$COMMIT target=$TARGET at $STAMP"
  echo "DEPLOY: DRY-RUN OK (branch=$BRANCH commit=$COMMIT target=$TARGET ts=$STAMP)"
  exit 0
fi

# --- REAL DEPLOY TARGETS ----------------------------------------------------------
# Keep each target a single reviewed operation. Do NOT add force-push, reset --hard,
# or destructive git here (they are denied by policy).
case "$TARGET" in
  maya-hermes-wheel)
    if [ -z "$WHEEL" ]; then
      echo "eng_deploy.sh: --target maya-hermes-wheel requires --wheel <path> or ENG_DEPLOY_WHEEL." >&2
      exit 64
    fi
    if [ ! -f "$WHEEL" ]; then
      echo "eng_deploy.sh: wheel not found: $WHEEL" >&2
      exit 66
    fi
    case "$MAYA_HOST" in
      (*[!A-Za-z0-9_.@:-]* | "" | -*) echo "eng_deploy.sh: invalid ENG_DEPLOY_MAYA_HOST: $MAYA_HOST" >&2; exit 64 ;;
    esac
    case "$MAYA_SERVICE" in
      (*[!A-Za-z0-9_.@:-]* | "" | -*) echo "eng_deploy.sh: invalid ENG_DEPLOY_MAYA_SERVICE: $MAYA_SERVICE" >&2; exit 64 ;;
    esac
    case "$MAYA_HEALTH_URL" in
      (http://127.0.0.1:* | http://localhost:* | http://[::1]*) ;;
      (*) echo "eng_deploy.sh: ENG_DEPLOY_MAYA_HEALTH_URL must be loopback HTTP, got: $MAYA_HEALTH_URL" >&2; exit 64 ;;
    esac
    wheel_base="$(basename "$WHEEL")"
    case "$wheel_base" in
      (*[!A-Za-z0-9_.-]* | "" | -* | *..*) echo "eng_deploy.sh: invalid wheel basename: $wheel_base" >&2; exit 64 ;;
    esac
    if [ "$MAYA_HOST" = "local" ]; then
      echo "eng_deploy.sh: deploying wheel locally on Maya service=$MAYA_SERVICE target=$TARGET"
      python3 -m pip install --break-system-packages --force-reinstall --no-deps "$WHEEL"
      systemctl restart "$MAYA_SERVICE"
      systemctl is-active "$MAYA_SERVICE"
      curl -fsS "$MAYA_HEALTH_URL" >/dev/null
      echo "DEPLOY: EXECUTE OK (branch=$BRANCH commit=$COMMIT target=$TARGET host=local service=$MAYA_SERVICE ts=$STAMP)"
      exit 0
    fi
    remote_wheel="/root/$wheel_base"
    echo "eng_deploy.sh: deploying wheel to Maya host=$MAYA_HOST service=$MAYA_SERVICE target=$TARGET"
    scp -q -- "$WHEEL" "$MAYA_HOST:$remote_wheel"
    ssh -o BatchMode=yes -- "$MAYA_HOST" bash -s -- "$remote_wheel" "$MAYA_SERVICE" "$MAYA_HEALTH_URL" <<'REMOTE'
set -euo pipefail
remote_wheel="$1"
service="$2"
health_url="$3"
python3 -m pip install --break-system-packages --force-reinstall --no-deps "$remote_wheel"
systemctl restart "$service"
systemctl is-active "$service"
curl -fsS "$health_url" >/dev/null
REMOTE
    echo "DEPLOY: EXECUTE OK (branch=$BRANCH commit=$COMMIT target=$TARGET host=$MAYA_HOST service=$MAYA_SERVICE ts=$STAMP)"
    exit 0
    ;;
esac

echo "eng_deploy.sh: --execute requested but no real deploy target is wired for target=$TARGET." >&2
echo "  Supported target: maya-hermes-wheel with --wheel <path> or ENG_DEPLOY_WHEEL." >&2
exit 70
