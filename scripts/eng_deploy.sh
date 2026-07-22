#!/bin/bash
# eng_deploy.sh — internal Bash control invoked only by the allowlisted eng_deploy launcher.
#
# The root-owned eng_deploy launcher is the ONLY command the engineering-ops membrane
# allows for deploy, so the stage cannot improvise a second path. Maya's wired target installs a commit-reproducible
# wheel into an immutable release directory, atomically switches the service symlink, and
# verifies commit-bound health with automatic failed-activation recovery.
#
# It runs only AFTER a human completed the unassigned deploy-approval card and an operator
# staged/receipted the release materials before explicitly unblocking deploy. By default it runs
# in DRY-RUN mode only for direct/manual invocations without --execute. A spawned worker's
# zero-argument mode loads a task-scoped v3 token and executes only its exact signed release.
#
# Never echo a credential here. Prod secrets live in the engineering-ops profile .env and
# must be consumed by the real deploy command, never printed.
#
# Worker usage (exact, no model-authored arguments): /opt/opencomputer/deploy-control/eng_deploy
# Manual/test usage: eng_deploy.sh --branch <branch> --commit <sha> [--target <name>] [--wheel <path>] [--deploy-task <id>] [--approval-task <id>] [--execute]
set -euo pipefail
export PATH="/usr/sbin:/usr/bin:/sbin:/bin"
unset PYTHONPATH PYTHONHOME PYTHONSTARTUP PYTHONINSPECT OPENSSL_CONF OPENSSL_MODULES
while IFS= read -r git_variable; do
  unset "$git_variable"
done < <(compgen -A variable GIT_)

ORIGINAL_ARGC=$#
BRANCH=""
COMMIT=""
TARGET="${ENG_DEPLOY_TARGET:-staging}"
WHEEL="${ENG_DEPLOY_WHEEL:-}"
MANIFEST="${ENG_DEPLOY_MANIFEST:-}"
MANIFEST_SIGNATURE="${ENG_DEPLOY_MANIFEST_SIGNATURE:-}"
EXECUTE=0
APPROVAL_TASK=""
DEPLOY_TASK="${HERMES_KANBAN_TASK:-}"
APPROVAL_TOKEN="${ENG_DEPLOY_APPROVAL_TOKEN:-}"
APPROVAL_PUBLIC_KEY_FILE="/root/.hermes/deploy-approval/public-key.pem"
RELEASE_PUBLIC_KEY_FILE="/root/.hermes/release-manifest/public-key.pem"
APPROVAL_TOKEN_DIR="/root/.hermes/deploy-approval/tokens"
APPROVAL_USED_DIR="/root/.hermes/deploy-approval/used"
APPROVAL_DB_TRUST_ROOT="/root"
APPROVAL_DB_ROOT="/root/.hermes/kanban/boards"
PRODUCTION_UID=0
APPROVAL_TOKEN_FILE=""
ARTIFACT_ROOT="/root/deploy-artifacts"
ARTIFACT_BASENAME=""
ARTIFACT_SHA256=""
TOKEN_ARTIFACT_SHA256=""
MANIFEST_BASENAME=""
MANIFEST_SHA256=""
TOKEN_MANIFEST_SHA256=""
SIGNATURE_BASENAME=""
SIGNATURE_SHA256=""
TOKEN_SIGNATURE_SHA256=""
RELEASE_PUBLIC_KEY_SHA256=""
TOKEN_RELEASE_PUBLIC_KEY_SHA256=""
ARTIFACT_BOUND=0
NO_MODEL_ARGUMENTS=0
MAYA_HOST="${ENG_DEPLOY_MAYA_HOST:-local}"
MAYA_SERVICE="hermes-gateway.service"
MAYA_HEALTH_URL="http://127.0.0.1:8642/health"
CONTROL_ROOT="/opt/opencomputer/deploy-control"
DEPLOY_LEDGER_ROOT="/var/lib/opencomputer/deploy-ledger"
DEPLOY_FLOW_LOCK="/root/.hermes/deploy-approval/deploy-flow.lock"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
RELEASE_HELPER="$CONTROL_ROOT/eng_deploy_release.py"
PYTHON_BIN="/usr/bin/python3"
if [ "$SCRIPT_DIR" != "$CONTROL_ROOT" ]; then
  echo "eng_deploy.sh: REFUSE - deploy entrypoint is not the fixed control-plane copy." >&2
  exit 77
fi
if [ ! -x "$PYTHON_BIN" ] || [ ! -f "$RELEASE_HELPER" ]; then
  echo "eng_deploy.sh: REFUSE - fixed deploy control plane is incomplete." >&2
  exit 77
fi
if ! CONTROL_COMMIT="$("$PYTHON_BIN" -I - "$CONTROL_ROOT" <<'PY'
import hashlib
import json
import os
import stat
import sys
from pathlib import Path

root = Path(sys.argv[1]).resolve(strict=True)
manifest_path = root / "control-manifest.json"
manifest_metadata = manifest_path.lstat()
if (
    not stat.S_ISREG(manifest_metadata.st_mode)
    or manifest_metadata.st_uid != os.geteuid()
    or manifest_metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
):
    raise SystemExit(1)
manifest = json.loads(manifest_path.read_text(encoding="ascii"))
commit = manifest.get("git_commit")
if (
    manifest.get("schema_version") != 1
    or not isinstance(manifest.get("files"), dict)
    or not isinstance(commit, str)
    or len(commit) != 40
    or any(character not in "0123456789abcdef" for character in commit)
):
    raise SystemExit(1)
for name in (
    "eng_deploy",
    "eng_deploy.sh",
    "eng_deploy_release.py",
    "eng_release_manifest.py",
    "eng_deploy_sign_approval.py",
):
    expected = manifest["files"].get(name)
    path = root / name
    metadata = path.lstat()
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.geteuid()
        or metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        or hashlib.sha256(path.read_bytes()).hexdigest() != expected
    ):
        raise SystemExit(1)
print(commit)
PY
)"; then
  echo "eng_deploy.sh: REFUSE - fixed deploy control manifest verification failed." >&2
  exit 77
fi

path_metadata() {
  "$PYTHON_BIN" -I - "$1" <<'PY'
import os
import stat
import sys

metadata = os.lstat(sys.argv[1])
if stat.S_ISREG(metadata.st_mode):
    kind = "regular"
elif stat.S_ISDIR(metadata.st_mode):
    kind = "directory"
elif stat.S_ISLNK(metadata.st_mode):
    kind = "symlink"
else:
    kind = "other"
print(metadata.st_uid, format(stat.S_IMODE(metadata.st_mode), "o"), kind)
PY
}

acquire_deploy_flow_lock() {
  local previous_umask
  previous_umask="$(umask)"
  umask 077
  if ! exec 9>>"$DEPLOY_FLOW_LOCK"; then
    umask "$previous_umask"
    echo "eng_deploy.sh: REFUSE - deployment flow lock could not be opened." >&2
    exit 77
  fi
  umask "$previous_umask"
  if ! "$PYTHON_BIN" -I - "$DEPLOY_FLOW_LOCK" 9 <<'PY'
import fcntl
import os
import stat
import sys

path = sys.argv[1]
fd = int(sys.argv[2])
path_metadata = os.lstat(path)
fd_metadata = os.fstat(fd)
if (
    not stat.S_ISREG(path_metadata.st_mode)
    or path_metadata.st_uid != os.geteuid()
    or stat.S_IMODE(path_metadata.st_mode) != 0o600
    or path_metadata.st_nlink != 1
    or (path_metadata.st_dev, path_metadata.st_ino)
    != (fd_metadata.st_dev, fd_metadata.st_ino)
):
    raise SystemExit(1)
fcntl.flock(fd, fcntl.LOCK_EX)
PY
  then
    echo "eng_deploy.sh: REFUSE - deployment flow lock is unsafe." >&2
    exit 77
  fi
}

hash_artifact() {
  "$PYTHON_BIN" -I - "$1" <<'PY'
import hashlib
import os
import stat
import sys

path = sys.argv[1]
flags = os.O_RDONLY
if hasattr(os, "O_NOFOLLOW"):
    flags |= os.O_NOFOLLOW
try:
    fd = os.open(path, flags)
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        raise OSError("artifact is not a regular file")
    if st.st_uid != os.geteuid() or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise OSError("artifact ownership or mode is unsafe")
    parent = os.path.dirname(path)
    parent_st = os.lstat(parent)
    if not stat.S_ISDIR(parent_st.st_mode) or parent_st.st_uid != os.geteuid():
        raise OSError("artifact directory ownership or type is unsafe")
    if parent_st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise OSError("artifact directory mode is unsafe")
    digest = hashlib.sha256()
    with os.fdopen(fd, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
except Exception:
    sys.exit(1)
print(digest.hexdigest())
PY
}

validate_artifact_path() {
  local canonical wheel_base
  case "$WHEEL" in
    /*) ;;
    *) echo "eng_deploy.sh: unsafe artifact path (must be absolute): $WHEEL" >&2; exit 64 ;;
  esac
  if [ -L "$WHEEL" ]; then
    echo "eng_deploy.sh: unsafe artifact path (symlinks are not allowed): $WHEEL" >&2
    exit 64
  fi
  canonical="$("$PYTHON_BIN" -I -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$WHEEL")"
  if [ "$canonical" != "$WHEEL" ]; then
    echo "eng_deploy.sh: unsafe artifact path (must be canonical): $WHEEL" >&2
    exit 64
  fi
  if [ ! -f "$WHEEL" ]; then
    echo "eng_deploy.sh: wheel not found: $WHEEL" >&2
    exit 66
  fi
  wheel_base="${WHEEL##*/}"
  case "$wheel_base" in
    (*[!A-Za-z0-9_.-]* | "" | -* | *..*) echo "eng_deploy.sh: invalid artifact basename: $wheel_base" >&2; exit 64 ;;
    (*.whl) ;;
    (*) echo "eng_deploy.sh: artifact must be a .whl file: $wheel_base" >&2; exit 64 ;;
  esac
  if [ "$EXECUTE" -eq 1 ] && [ "$WHEEL" != "$ARTIFACT_ROOT/$wheel_base" ]; then
    echo "eng_deploy.sh: real deploy artifact must be staged directly under the fixed artifact root." >&2
    exit 64
  fi
  ARTIFACT_BASENAME="$wheel_base"
  ARTIFACT_SHA256="$(hash_artifact "$WHEEL")" || {
    echo "eng_deploy.sh: could not hash artifact: $WHEEL" >&2
    exit 66
  }
  ARTIFACT_BOUND=1
}

validate_release_material_path() {
  local path="$1" kind="$2" expected_suffix="$3" canonical basename digest
  case "$path" in
    /*) ;;
    *) echo "eng_deploy.sh: unsafe $kind path (must be absolute): $path" >&2; exit 64 ;;
  esac
  if [ -L "$path" ]; then
    echo "eng_deploy.sh: unsafe $kind path (symlinks are not allowed): $path" >&2
    exit 64
  fi
  canonical="$("$PYTHON_BIN" -I -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$path")"
  if [ "$canonical" != "$path" ] || [ ! -f "$path" ]; then
    echo "eng_deploy.sh: unsafe or missing $kind path: $path" >&2
    exit 66
  fi
  basename="${path##*/}"
  case "$basename" in
    (*[!A-Za-z0-9_.-]* | "" | -* | *..*)
      echo "eng_deploy.sh: invalid $kind basename: $basename" >&2
      exit 64
      ;;
    (*"$expected_suffix") ;;
    (*) echo "eng_deploy.sh: invalid $kind basename: $basename" >&2; exit 64 ;;
  esac
  if [ "$EXECUTE" -eq 1 ] && [ "$path" != "$ARTIFACT_ROOT/$basename" ]; then
    echo "eng_deploy.sh: real deploy $kind must be staged directly under the fixed artifact root." >&2
    exit 64
  fi
  digest="$(hash_artifact "$path")" || {
    echo "eng_deploy.sh: could not hash $kind: $path" >&2
    exit 66
  }
  case "$kind" in
    manifest) MANIFEST_BASENAME="$basename"; MANIFEST_SHA256="$digest" ;;
    signature) SIGNATURE_BASENAME="$basename"; SIGNATURE_SHA256="$digest" ;;
    *) echo "eng_deploy.sh: internal release material kind error" >&2; exit 70 ;;
  esac
}

verify_artifact_unchanged() {
  local current_sha256
  current_sha256="$(hash_artifact "$WHEEL")" || {
    echo "eng_deploy.sh: artifact disappeared before installation: $WHEEL" >&2
    exit 78
  }
  if [ "$current_sha256" != "$ARTIFACT_SHA256" ]; then
    echo "eng_deploy.sh: REFUSE - artifact changed after approval verification." >&2
    exit 78
  fi
}

verify_release_materials_unchanged() {
  local current
  verify_artifact_unchanged
  current="$(hash_artifact "$MANIFEST")" || exit 78
  [ "$current" = "$MANIFEST_SHA256" ] || {
    echo "eng_deploy.sh: REFUSE - manifest changed after approval verification." >&2
    exit 78
  }
  current="$(hash_artifact "$MANIFEST_SIGNATURE")" || exit 78
  [ "$current" = "$SIGNATURE_SHA256" ] || {
    echo "eng_deploy.sh: REFUSE - manifest signature changed after approval verification." >&2
    exit 78
  }
  current="$(hash_artifact "$RELEASE_PUBLIC_KEY_FILE")" || exit 78
  [ "$current" = "$RELEASE_PUBLIC_KEY_SHA256" ] || {
    echo "eng_deploy.sh: REFUSE - release public key changed after approval verification." >&2
    exit 78
  }
}

while [ $# -gt 0 ]; do
  case "$1" in
    --branch) BRANCH="${2:-}"; shift 2 ;;
    --commit) COMMIT="${2:-}"; shift 2 ;;
    --target) TARGET="${2:-}"; shift 2 ;;
    --wheel) WHEEL="${2:-}"; shift 2 ;;
    --manifest) MANIFEST="${2:-}"; shift 2 ;;
    --manifest-signature) MANIFEST_SIGNATURE="${2:-}"; shift 2 ;;
    --approval-task) APPROVAL_TASK="${2:-}"; shift 2 ;;
    --deploy-task|--task-id) DEPLOY_TASK="${2:-}"; shift 2 ;;
    --execute) EXECUTE=1; shift ;;
    -h|--help) grep '^#' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "eng_deploy.sh: unknown arg: $1" >&2; exit 64 ;;
  esac
done

# Authorization is evaluated while holding the same serialized flow lock as
# replay mutation and activation. A queued deployment therefore cannot carry a
# token or board approval checked before the wait into a later execution.
if [ "$EXECUTE" -eq 1 ] \
   || { [ "$ORIGINAL_ARGC" -eq 0 ] && [ -n "$DEPLOY_TASK" ]; }; then
  acquire_deploy_flow_lock
fi

# Spawned deploy workers use this exact zero-argument mode. All execution facts come
# from the signed token; only its validated basename is joined to the fixed artifact
# root. The token is verified below before any deploy operation occurs.
if [ "$ORIGINAL_ARGC" -eq 0 ] && [ -n "$DEPLOY_TASK" ]; then
  case "$DEPLOY_TASK" in
    (*[!A-Za-z0-9_.-]* | "" | -* | *..*)
      echo "eng_deploy.sh: unsafe HERMES_KANBAN_TASK value." >&2
      exit 64
      ;;
  esac
  if [ -z "$APPROVAL_TOKEN" ]; then
    APPROVAL_TOKEN_FILE="$APPROVAL_TOKEN_DIR/$DEPLOY_TASK.token"
    token_dir_meta="$(path_metadata "$APPROVAL_TOKEN_DIR" 2>/dev/null || true)"
    read -r token_dir_uid token_dir_mode token_dir_kind <<< "$token_dir_meta"
    if [ -L "$APPROVAL_TOKEN_DIR" ] || [ "$token_dir_uid" != "0" ] \
       || [ $((8#${token_dir_mode:-777} & 077)) -ne 0 ] \
       || [ "$token_dir_kind" != "directory" ]; then
      echo "eng_deploy.sh: root-owned approval token directory is missing or unsafe." >&2
      exit 77
    fi
    token_meta="$(path_metadata "$APPROVAL_TOKEN_FILE" 2>/dev/null || true)"
    read -r token_uid token_mode token_kind <<< "$token_meta"
    if [ -L "$APPROVAL_TOKEN_FILE" ] || [ "$token_uid" != "0" ] \
       || [ $((8#${token_mode:-777} & 077)) -ne 0 ] \
       || [ "$token_kind" != "regular" ]; then
      echo "eng_deploy.sh: root-owned task-scoped approval token is missing or unsafe." >&2
      exit 77
    fi
    IFS= read -r APPROVAL_TOKEN < "$APPROVAL_TOKEN_FILE" || true
  fi
  token_fields="$("$PYTHON_BIN" -I - 3<<<"$APPROVAL_TOKEN" <<'PY' 2>/dev/null || true
import base64
import json
import os
import re
import sys

try:
    token = os.fdopen(3, "r", encoding="ascii").read().rstrip("\n")
    payload_b64 = token.split(".", 1)[0]
    payload = json.loads(base64.urlsafe_b64decode(payload_b64 + "=" * (-len(payload_b64) % 4)))
    names = (
        "branch", "commit", "deploy_task", "target", "artifact_basename",
        "artifact_sha256", "manifest_basename", "manifest_sha256",
        "signature_basename", "signature_sha256", "release_public_key_sha256",
    )
    values = [payload[name] for name in names]
    if any(not isinstance(value, str) or not value or re.search(r"[\x00-\x1f\x7f]", value) for value in values):
        raise ValueError
    (
        branch, commit, deploy_task, target, artifact, digest, manifest,
        manifest_digest, signature, signature_digest, release_key_digest,
    ) = values
    if target != "maya-hermes-wheel":
        raise ValueError
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.whl", artifact) or ".." in artifact:
        raise ValueError
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.manifest\.json", manifest) or ".." in manifest:
        raise ValueError
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.manifest\.sig", signature) or ".." in signature:
        raise ValueError
    if any(not re.fullmatch(r"[0-9a-f]{64}", value) for value in (manifest_digest, signature_digest, release_key_digest)):
        raise ValueError
except Exception:
    print("BAD_EXECUTION_TOKEN")
    sys.exit(0)
print("\t".join(values))
PY
)"
  if [ "$token_fields" = "BAD_EXECUTION_TOKEN" ] || [ -z "$token_fields" ]; then
    echo "eng_deploy.sh: unsafe or incomplete artifact-bound execution token." >&2
    exit 64
  fi
  IFS=$'\t' read -r BRANCH COMMIT token_deploy_task TARGET ARTIFACT_BASENAME TOKEN_ARTIFACT_SHA256 \
    MANIFEST_BASENAME TOKEN_MANIFEST_SHA256 SIGNATURE_BASENAME TOKEN_SIGNATURE_SHA256 \
    TOKEN_RELEASE_PUBLIC_KEY_SHA256 <<< "$token_fields"
  if [ "$token_deploy_task" != "$DEPLOY_TASK" ]; then
    echo "eng_deploy.sh: REFUSE - token deploy task does not match HERMES_KANBAN_TASK." >&2
    exit 77
  fi
  WHEEL="$ARTIFACT_ROOT/$ARTIFACT_BASENAME"
  MANIFEST="$ARTIFACT_ROOT/$MANIFEST_BASENAME"
  MANIFEST_SIGNATURE="$ARTIFACT_ROOT/$SIGNATURE_BASENAME"
  EXECUTE=1
  NO_MODEL_ARGUMENTS=1
fi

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
if ! git check-ref-format --branch "$BRANCH" >/dev/null 2>&1; then
  echo "eng_deploy.sh: branch is not a valid Git branch name." >&2
  exit 64
fi

if [ "$EXECUTE" -eq 1 ] && [ -z "$WHEEL" ]; then
  echo "eng_deploy.sh: --target $TARGET requires --wheel <path> or an artifact-bound worker token." >&2
  exit 64
fi
if [ -n "$WHEEL" ]; then
  validate_artifact_path
fi
if [ -n "$MANIFEST" ]; then
  validate_release_material_path "$MANIFEST" manifest .manifest.json
fi
if [ -n "$MANIFEST_SIGNATURE" ]; then
  validate_release_material_path "$MANIFEST_SIGNATURE" signature .manifest.sig
fi
if [ "$EXECUTE" -eq 1 ] && { [ -z "$MANIFEST" ] || [ -z "$MANIFEST_SIGNATURE" ]; }; then
  echo "eng_deploy.sh: real deploy requires a signed release manifest." >&2
  exit 64
fi
if [ "$EXECUTE" -eq 1 ]; then
  RELEASE_PUBLIC_KEY_SHA256="$(hash_artifact "$RELEASE_PUBLIC_KEY_FILE")" || {
    echo "eng_deploy.sh: fixed release manifest public key is missing or unsafe." >&2
    exit 77
  }
fi
if [ "$NO_MODEL_ARGUMENTS" -eq 1 ] && [ "$TOKEN_ARTIFACT_SHA256" != "$ARTIFACT_SHA256" ]; then
  echo "eng_deploy.sh: REFUSE - APPROVAL_TOKEN_MISMATCH for artifact SHA-256." >&2
  exit 77
fi
if [ "$NO_MODEL_ARGUMENTS" -eq 1 ] && {
  [ "$TOKEN_MANIFEST_SHA256" != "$MANIFEST_SHA256" ] \
    || [ "$TOKEN_SIGNATURE_SHA256" != "$SIGNATURE_SHA256" ] \
    || [ "$TOKEN_RELEASE_PUBLIC_KEY_SHA256" != "$RELEASE_PUBLIC_KEY_SHA256" ];
}; then
  echo "eng_deploy.sh: REFUSE - APPROVAL_TOKEN_MISMATCH for signed release materials." >&2
  exit 77
fi
if [ "$EXECUTE" -eq 1 ] && [ "$ARTIFACT_BOUND" -ne 1 ]; then
  echo "eng_deploy.sh: real deploy requires an artifact-bound approval token." >&2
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
approved="$("$PYTHON_BIN" -I - "${APPROVAL_TASK}" "${DEPLOY_TASK}" \
  "${HERMES_KANBAN_DB:-}" \
  "${HERMES_KANBAN_HOME:-${HERMES_HOME:-$HOME/.hermes}}" \
  "${HERMES_KANBAN_BOARD:-}" \
  "${NO_MODEL_ARGUMENTS}" \
  "${APPROVAL_DB_TRUST_ROOT}" \
  "${APPROVAL_DB_ROOT}" \
  "${PRODUCTION_UID}" <<'PY' 2>/dev/null || echo ERROR
import os
import re
import sqlite3
import stat
import sys
import time
from pathlib import Path

explicit = (sys.argv[1] if len(sys.argv) > 1 else "") or ""
deploy_task = (sys.argv[2] if len(sys.argv) > 2 else "") or ""
if not deploy_task:
    print("NO_DEPLOY_TASK"); sys.exit(0)

override = (sys.argv[3] if len(sys.argv) > 3 else "").strip()
board = (sys.argv[5] if len(sys.argv) > 5 else "").strip()
production = (sys.argv[6] if len(sys.argv) > 6 else "") == "1"
if production:
    trust_root = Path(sys.argv[7])
    boards_root = Path(sys.argv[8])
    expected_uid = int(sys.argv[9])
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", board):
        print("UNSAFE_APPROVAL_DB"); sys.exit(0)
    expected_db = boards_root / board / "kanban.db"
    if override and override != str(expected_db):
        print("UNSAFE_APPROVAL_DB"); sys.exit(0)
    db_path = expected_db
    try:
        if (
            not trust_root.is_absolute()
            or boards_root != trust_root / ".hermes" / "kanban" / "boards"
            or db_path.resolve(strict=True) != db_path
        ):
            raise ValueError
        db_path.relative_to(trust_root)
        paths = [trust_root]
        current = trust_root
        for component in db_path.relative_to(trust_root).parts:
            current /= component
            paths.append(current)
        for path in paths:
            metadata = path.lstat()
            is_db = path == db_path
            if (
                stat.S_ISLNK(metadata.st_mode)
                or metadata.st_uid != expected_uid
                or metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
                or (is_db and not stat.S_ISREG(metadata.st_mode))
                or (not is_db and not stat.S_ISDIR(metadata.st_mode))
            ):
                raise ValueError
    except (OSError, ValueError):
        print("UNSAFE_APPROVAL_DB"); sys.exit(0)
elif override:
    db_path = Path(override)
else:
    root = Path((sys.argv[4] if len(sys.argv) > 4 else "").strip())
    if not board:
        current = root / "kanban" / "current"
        try:
            board = current.read_text(encoding="utf-8").strip()
        except OSError:
            board = "default"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", board) or ".." in board:
        print("ERROR"); sys.exit(0)
    db_path = root / "kanban.db" if board == "default" else root / "kanban" / "boards" / board / "kanban.db"
if not db_path.is_absolute() or db_path.is_symlink() or not db_path.is_file():
    print("ERROR"); sys.exit(0)
conn = None

def open_connection():
    candidate = sqlite3.connect(str(db_path), timeout=5.0)
    candidate.row_factory = sqlite3.Row
    candidate.execute("PRAGMA query_only=ON")
    candidate.execute("PRAGMA busy_timeout=5000")
    return candidate

for attempt in range(10):
    try:
        conn = open_connection()
        break
    except sqlite3.OperationalError:
        if attempt == 9:
            break
        time.sleep(0.1)
if conn is None:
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

def is_human_done(row):
    if row is None:
        return False
    assignee = (row["assignee"] or "").strip()
    status = row["status"] or ""
    task_id = row["id"] or ""
    return status == "done" and not assignee and has_completion_event(task_id)

deploy = None
for attempt in range(10):
    try:
        deploy = conn.execute(
            "SELECT id, status, assignee FROM tasks WHERE id = ?", (deploy_task,)
        ).fetchone()
        if deploy is not None:
            break
    except sqlite3.OperationalError:
        pass
    if attempt < 9:
        conn.close()
        time.sleep(0.1)
        conn = open_connection()
if deploy is None:
    print("NO_DEPLOY_TASK"); sys.exit(0)
try:
    parents = [
        row[0]
        for row in conn.execute(
            "SELECT parent_id FROM task_links WHERE child_id = ? ORDER BY parent_id",
            (deploy_task,),
        )
    ]
except Exception:
    print("ERROR"); sys.exit(0)
if explicit:
    if explicit not in parents:
        print("APPROVAL_NOT_PARENT"); sys.exit(0)
    try:
        card = conn.execute(
            "SELECT id, status, assignee FROM tasks WHERE id = ?", (explicit,)
        ).fetchone()
    except Exception:
        card = None
    print(f"APPROVED:{explicit}" if is_human_done(card) else "NOT_APPROVED")
else:
    approved = []
    for pid in parents:
        try:
            card = conn.execute(
                "SELECT id, status, assignee FROM tasks WHERE id = ?", (pid,)
            ).fetchone()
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

signed_approval="$("$PYTHON_BIN" -I - "${APPROVAL_PUBLIC_KEY_FILE}" "${BRANCH}" "${COMMIT}" "${DEPLOY_TASK}" "${VERIFIED_APPROVAL_TASK}" "${TARGET}" "${ARTIFACT_BASENAME}" "${ARTIFACT_SHA256}" "${ARTIFACT_BOUND}" "${MANIFEST_BASENAME}" "${MANIFEST_SHA256}" "${SIGNATURE_BASENAME}" "${SIGNATURE_SHA256}" "${RELEASE_PUBLIC_KEY_SHA256}" 3<<<"$APPROVAL_TOKEN" <<'PY' 2>/dev/null || echo ERROR
import base64
import json
import os
import stat
import subprocess
import sys
import tempfile
import time

(
    key_file,
    branch,
    commit,
    deploy_task,
    approval_task,
    target,
    artifact_basename,
    artifact_sha256,
    artifact_bound,
    manifest_basename,
    manifest_sha256,
    signature_basename,
    signature_sha256,
    release_public_key_sha256,
) = sys.argv[1:15]
token = os.fdopen(3, "r", encoding="ascii").read().rstrip("\n")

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
            return text.encode("ascii") + (b"" if text.endswith("\n") else b"\n"), None
        raw = base64.b64decode(text, validate=True)
        if len(raw) != 32:
            return None, "BAD_APPROVAL_PUBLIC_KEY"
        der = bytes.fromhex("302a300506032b6570032100") + raw
        body = base64.b64encode(der).decode("ascii")
        lines = "\n".join(body[index:index + 64] for index in range(0, len(body), 64))
        return f"-----BEGIN PUBLIC KEY-----\n{lines}\n-----END PUBLIC KEY-----\n".encode("ascii"), None
    except Exception:
        return None, "BAD_APPROVAL_PUBLIC_KEY"


def verify_ed25519(public_key_pem, message, signature):
    openssl = "/usr/bin/openssl"
    if not os.path.isfile(openssl):
        return False
    with tempfile.TemporaryDirectory(prefix="eng-deploy-verify-") as directory:
        paths = [os.path.join(directory, name) for name in ("key.pem", "message", "signature")]
        for path, data in zip(paths, (public_key_pem, message, signature)):
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
        result = subprocess.run(
            [openssl, "pkeyutl", "-verify", "-pubin", "-inkey", paths[0], "-rawin", "-in", paths[1], "-sigfile", paths[2]],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return result.returncode == 0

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
    if not verify_ed25519(public_key, payload_b64.encode("ascii"), signature):
        raise ValueError("invalid signature")
    payload = json.loads(payload_raw.decode("utf-8"))
except Exception:
    print("BAD_APPROVAL_TOKEN")
    sys.exit(0)
expected = {
    "v": 3 if artifact_bound == "1" else 1,
    "scope": "eng-deploy-approval",
    "branch": branch,
    "commit": commit,
    "deploy_task": deploy_task,
    "approval_task": approval_task,
}
if artifact_bound == "1":
    expected.update({
        "target": target,
        "artifact_basename": artifact_basename,
        "artifact_sha256": artifact_sha256,
        "manifest_basename": manifest_basename,
        "manifest_sha256": manifest_sha256,
        "signature_basename": signature_basename,
        "signature_sha256": signature_sha256,
        "release_public_key_sha256": release_public_key_sha256,
    })
for key, value in expected.items():
    if payload.get(key) != value:
        print("APPROVAL_TOKEN_MISMATCH")
        sys.exit(0)
try:
    exp = int(payload.get("exp", 0))
except Exception:
    print("BAD_APPROVAL_TOKEN")
    sys.exit(0)
now = int(time.time())
if exp <= now:
    print("APPROVAL_TOKEN_EXPIRED")
    sys.exit(0)
if exp > now + 600:
    print("APPROVAL_TOKEN_TTL_INVALID")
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
  echo "  ENG_DEPLOY_APPROVAL_TOKEN must bind the commit, wheel, signed manifest, and fixed release-key fingerprint." >&2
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
if ! [[ "$COMMIT" =~ ^[0-9a-f]{40}$ ]]; then
  echo "eng_deploy.sh: real deploy commit must be a full lowercase git SHA." >&2
  exit 64
fi

case "$TARGET" in
  maya-hermes-wheel)
    if [ "$CONTROL_COMMIT" != "$COMMIT" ]; then
      echo "eng_deploy.sh: REFUSE - fixed deploy controls do not match the approved commit." >&2
      exit 77
    fi
    if [ "$MAYA_HOST" != "local" ]; then
      echo "eng_deploy.sh: remote/self-SSH deploy is disabled; run the ops membrane on Maya." >&2
      exit 64
    fi
    if [ -n "${ENG_DEPLOY_MAYA_SERVICE:-}" ] \
       && [ "$ENG_DEPLOY_MAYA_SERVICE" != "$MAYA_SERVICE" ]; then
      echo "eng_deploy.sh: ENG_DEPLOY_MAYA_SERVICE cannot override the fixed approved service." >&2
      exit 64
    fi
    if [ -n "${ENG_DEPLOY_MAYA_HEALTH_URL:-}" ] \
       && [ "$ENG_DEPLOY_MAYA_HEALTH_URL" != "$MAYA_HEALTH_URL" ]; then
      echo "eng_deploy.sh: ENG_DEPLOY_MAYA_HEALTH_URL cannot override the fixed approved endpoint." >&2
      exit 64
    fi
    case "$MAYA_SERVICE" in
      (*[!A-Za-z0-9_.@:-]* | "" | -*) echo "eng_deploy.sh: invalid ENG_DEPLOY_MAYA_SERVICE: $MAYA_SERVICE" >&2; exit 64 ;;
    esac
    [ -f "$RELEASE_HELPER" ] || { echo "eng_deploy.sh: release helper is missing." >&2; exit 70; }
    echo "eng_deploy.sh: starting atomic local release service=$MAYA_SERVICE target=$TARGET"
    verify_release_materials_unchanged
    # Persist an exact activation intent before spending the token. This closes the
    # crash window between the replay write and helper startup while keeping every
    # different binding and every completed token fail-closed.
    token_digest="$(printf '%s' "$APPROVAL_TOKEN" | "$PYTHON_BIN" -I -c 'import hashlib,sys; print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())')"
    install -d -m 700 "$APPROVAL_USED_DIR"
    used_dir_meta="$(path_metadata "$APPROVAL_USED_DIR" 2>/dev/null || true)"
    read -r used_dir_uid used_dir_mode used_dir_kind <<< "$used_dir_meta"
    if [ -L "$APPROVAL_USED_DIR" ] || [ "$used_dir_uid" != "$(id -u)" ] \
       || [ $((8#${used_dir_mode:-777} & 077)) -ne 0 ] \
       || [ "$used_dir_kind" != "directory" ]; then
      echo "eng_deploy.sh: approval replay ledger directory is unsafe." >&2
      exit 77
    fi
    used_record_path="$APPROVAL_USED_DIR/$token_digest"
    used_record="$($PYTHON_BIN -I - \
      "$token_digest" "$BRANCH" "$COMMIT" "$DEPLOY_TASK" "$VERIFIED_APPROVAL_TASK" \
      "$TARGET" "$ARTIFACT_BASENAME" "$ARTIFACT_SHA256" "$MANIFEST_BASENAME" \
      "$MANIFEST_SHA256" "$SIGNATURE_BASENAME" "$SIGNATURE_SHA256" \
      "$RELEASE_PUBLIC_KEY_SHA256" "$MAYA_SERVICE" "$MAYA_HEALTH_URL" <<'PY'
import json
import sys

names = (
    "token_sha256", "branch", "commit", "deploy_task", "approval_task", "target",
    "artifact_basename", "artifact_sha256", "manifest_basename", "manifest_sha256",
    "signature_basename", "signature_sha256", "release_public_key_sha256", "service",
    "health_url",
)
if len(sys.argv[1:]) != len(names):
    raise SystemExit(1)
payload = {"schema_version": 1, **dict(zip(names, sys.argv[1:]))}
print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
PY
)"
    replay_record_status() {
      "$PYTHON_BIN" -I - "$1" "$APPROVAL_USED_DIR" "$used_record_path" "$token_digest" 3<<<"$used_record" <<'PY'
import hmac
import os
import re
import stat
import sys

action, directory, path, token_digest = sys.argv[1:]
expected = (os.fdopen(3, "r", encoding="ascii").read().rstrip("\n") + "\n").encode("ascii")
directory_stat = os.lstat(directory)
if (
    action not in {"check", "complete", "abandon"}
    or not stat.S_ISDIR(directory_stat.st_mode)
    or directory_stat.st_uid != os.geteuid()
    or directory_stat.st_mode & (stat.S_IRWXG | stat.S_IRWXO)
    or os.path.dirname(path) != directory
    or os.path.basename(path) != token_digest
    or not re.fullmatch(r"[0-9a-f]{64}", token_digest)
):
    raise SystemExit(1)
completed_path = f"{path}.completed"
intent_path = f"{path}.intent"

def read_exact(candidate):
    fd = os.open(candidate, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        metadata = os.fstat(fd)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or stat.S_IMODE(metadata.st_mode) != 0o600
            or metadata.st_nlink not in {1, 2}
        ):
            raise SystemExit(1)
        with os.fdopen(fd, "rb", closefd=False) as handle:
            observed = handle.read()
    finally:
        os.close(fd)
    if not hmac.compare_digest(observed, expected):
        raise SystemExit(1)

def fsync_directory():
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)

def ensure_exact(candidate):
    temporary = os.path.join(directory, f".{os.path.basename(candidate)}.tmp")
    try:
        read_exact(candidate)
    except FileNotFoundError:
        if os.path.lexists(temporary):
            read_exact(temporary)
        else:
            fd = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            try:
                with os.fdopen(fd, "wb", closefd=False) as handle:
                    handle.write(expected)
                    handle.flush()
                    os.fsync(handle.fileno())
            finally:
                os.close(fd)
        try:
            os.link(temporary, candidate, follow_symlinks=False)
        except FileExistsError:
            read_exact(candidate)
        fsync_directory()
    if os.path.lexists(temporary):
        read_exact(temporary)
        os.unlink(temporary)
        fsync_directory()

record_existed = os.path.lexists(path)
if action == "check":
    if not record_existed and os.path.lexists(completed_path):
        raise SystemExit(1)
    if not record_existed:
        ensure_exact(intent_path)
    ensure_exact(path)
    if os.path.lexists(completed_path):
        ensure_exact(completed_path)
        print("COMPLETED")
    elif os.path.lexists(intent_path):
        ensure_exact(intent_path)
        print("MATCH_INTENT" if record_existed else "CREATED")
    else:
        print("MATCH")
elif action == "complete":
    if not record_existed:
        raise SystemExit(1)
    ensure_exact(path)
    ensure_exact(completed_path)
    if os.path.lexists(intent_path):
        read_exact(intent_path)
        os.unlink(intent_path)
        fsync_directory()
    print("COMPLETED")
else:
    if not record_existed or os.path.lexists(completed_path):
        raise SystemExit(1)
    ensure_exact(path)
    if os.path.lexists(intent_path):
        read_exact(intent_path)
        os.unlink(intent_path)
        fsync_directory()
    print("ABANDONED")
PY
    }
    used_record_status="$(replay_record_status check)" || {
      echo "eng_deploy.sh: REFUSE - approval token replay record is unsafe or bound to a different deployment." >&2
      exit 77
    }
    if [ "$used_record_status" != "MATCH" ] \
       && [ "$used_record_status" != "MATCH_INTENT" ] \
       && [ "$used_record_status" != "CREATED" ]; then
      if [ "$used_record_status" != "COMPLETED" ]; then
        echo "eng_deploy.sh: REFUSE - approval token replay record status is invalid." >&2
        exit 77
      fi
    fi
    activation_recovery_state() {
      "$PYTHON_BIN" -I - "$DEPLOY_LEDGER_ROOT" "$COMMIT" "$ARTIFACT_SHA256" <<'PY'
import os
import re
import stat
import sys

root, commit, artifact_sha256 = sys.argv[1:]
if not re.fullmatch(r"[0-9a-f]{40}", commit) or not re.fullmatch(
    r"[0-9a-f]{64}", artifact_sha256
):
    raise SystemExit(1)
release = f"{commit}-{artifact_sha256[:16]}"
journal = os.path.join(root, f".{release}.activation.json")
ledger = os.path.join(root, f"{release}.json")
try:
    directory = os.lstat(root)
except FileNotFoundError:
    print("NONE")
    raise SystemExit(0)
if (
    not stat.S_ISDIR(directory.st_mode)
    or directory.st_uid != os.geteuid()
    or directory.st_mode & (stat.S_IRWXG | stat.S_IRWXO)
):
    raise SystemExit(1)

def present(path, mode):
    try:
        metadata = os.lstat(path)
    except FileNotFoundError:
        return False
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.geteuid()
        or stat.S_IMODE(metadata.st_mode) != mode
        or metadata.st_nlink != 1
    ):
        raise SystemExit(1)
    return True

if present(journal, 0o600):
    print("IN_PROGRESS")
elif present(ledger, 0o444):
    print("COMPLETED")
else:
    print("NONE")
PY
    }
    remove_task_token() {
      if [ -z "$APPROVAL_TOKEN_FILE" ]; then
        return 0
      fi
      token_file_digest="$($PYTHON_BIN -I - "$APPROVAL_TOKEN_FILE" <<'PY'
import hashlib
import os
import stat
import sys

fd = os.open(sys.argv[1], os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
try:
    metadata = os.fstat(fd)
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.geteuid()
        or metadata.st_mode & (stat.S_IRWXG | stat.S_IRWXO)
    ):
        raise SystemExit(1)
    with os.fdopen(fd, "rb", closefd=False) as handle:
        token = handle.read().rstrip(b"\n")
finally:
    os.close(fd)
print(hashlib.sha256(token).hexdigest())
PY
)" || {
        echo "eng_deploy.sh: REFUSE - task token file changed before successful cleanup." >&2
        exit 77
      }
      if [ "$token_file_digest" != "$token_digest" ]; then
        echo "eng_deploy.sh: REFUSE - task token file changed before successful cleanup." >&2
        exit 77
      fi
      rm -f -- "$APPROVAL_TOKEN_FILE"
    }
    if [ "$used_record_status" = "COMPLETED" ]; then
      completion_status="$(replay_record_status complete)" || {
        echo "eng_deploy.sh: REFUSE - completed activation record or intent is unsafe." >&2
        exit 77
      }
      if [ "$completion_status" != "COMPLETED" ]; then
        echo "eng_deploy.sh: REFUSE - completed activation record is invalid." >&2
        exit 77
      fi
      if [ -z "$APPROVAL_TOKEN_FILE" ]; then
        echo "eng_deploy.sh: REFUSE - this signed approval token is already spent; it already completed its one-use deployment." >&2
        exit 77
      fi
      if [ -e "$APPROVAL_TOKEN_FILE" ] || [ -L "$APPROVAL_TOKEN_FILE" ]; then
        remove_task_token
        echo "eng_deploy.sh: cleaned retained token for an already completed activation."
      else
        echo "eng_deploy.sh: concurrent activation already completed and cleaned its task token."
      fi
      echo "DEPLOY: EXECUTE OK (branch=$BRANCH commit=$COMMIT target=$TARGET host=local service=$MAYA_SERVICE ts=$STAMP)"
      exit 0
    fi
    if [ "$used_record_status" != "CREATED" ] \
       && [ "$used_record_status" != "MATCH" ] \
       && [ "$used_record_status" != "MATCH_INTENT" ]; then
      echo "eng_deploy.sh: REFUSE - approval token replay record status is invalid." >&2
      exit 77
    fi
    if [ "$used_record_status" = "MATCH" ] \
       || [ "$used_record_status" = "MATCH_INTENT" ]; then
      recovery_state="$(activation_recovery_state)" || {
        echo "eng_deploy.sh: REFUSE - activation recovery state is unsafe." >&2
        exit 77
      }
      if [ "$recovery_state" = "NONE" ] \
         && [ "$used_record_status" != "MATCH_INTENT" ]; then
        remove_task_token
        echo "eng_deploy.sh: REFUSE - spent token has no resumable activation journal or ledger." >&2
        exit 77
      fi
      if [ "$recovery_state" != "NONE" ] \
         && [ "$recovery_state" != "IN_PROGRESS" ] \
         && [ "$recovery_state" != "COMPLETED" ]; then
        echo "eng_deploy.sh: REFUSE - activation recovery state is invalid." >&2
        exit 77
      fi
      echo "eng_deploy.sh: resuming exact previously authorized activation."
    fi
    activation_recovery_args=()
    if ! /usr/bin/systemctl is-active --quiet "$MAYA_SERVICE"; then
      activation_recovery_args=(--allow-inactive-previous-service)
      echo "eng_deploy.sh: predecessor is inactive; using signed recovery activation."
    fi
    set +e
    "$PYTHON_BIN" -I "$RELEASE_HELPER" activate \
      --artifact "$WHEEL" \
      --artifact-sha256 "$ARTIFACT_SHA256" \
      --commit "$COMMIT" \
      --signature "$MANIFEST_SIGNATURE" \
      --manifest-sha256 "$MANIFEST_SHA256" \
      --signature-sha256 "$SIGNATURE_SHA256" \
      --release-public-key-sha256 "$RELEASE_PUBLIC_KEY_SHA256" \
      --service "$MAYA_SERVICE" \
      --health-url "$MAYA_HEALTH_URL" \
      "${activation_recovery_args[@]}"
    helper_status=$?
    set -e
    if [ "$helper_status" -ne 0 ]; then
      recovery_state="$(activation_recovery_state)" || recovery_state=UNSAFE
      if [ "$recovery_state" = "NONE" ]; then
        abandon_status="$(replay_record_status abandon)" || abandon_status=UNSAFE
        if [ "$abandon_status" != "ABANDONED" ]; then
          echo "eng_deploy.sh: REFUSE - failed activation intent could not be closed." >&2
          exit 77
        fi
        remove_task_token
      fi
      exit "$helper_status"
    fi
    completion_status="$(replay_record_status complete)" || {
      echo "eng_deploy.sh: activation succeeded but the one-use completion record could not be committed." >&2
      exit 77
    }
    if [ "$completion_status" != "COMPLETED" ]; then
      echo "eng_deploy.sh: activation succeeded but the one-use completion record is invalid." >&2
      exit 77
    fi
    remove_task_token
    echo "DEPLOY: EXECUTE OK (branch=$BRANCH commit=$COMMIT target=$TARGET host=local service=$MAYA_SERVICE ts=$STAMP)"
    exit 0
    ;;
esac

echo "eng_deploy.sh: --execute requested but no real deploy target is wired for target=$TARGET." >&2
echo "  Supported target: maya-hermes-wheel with --wheel <path> or ENG_DEPLOY_WHEEL." >&2
exit 70
