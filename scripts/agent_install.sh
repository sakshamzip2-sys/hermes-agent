#!/usr/bin/env bash
# agent_install.sh — the SINGLE allowlisted install entrypoint for the AGENT FACTORY.
#
# Installing a manufactured agent is PRIVILEGE MINTING: it creates a new autonomous
# membrane and (in production) injects the credentials it runs on. So this is an
# engineering-ops-only action behind the human deploy gate — the sibling of eng_deploy.sh
# — and it is FAIL-CLOSED by construction. Every existing kanban gate keys off
# HERMES_KANBAN_TASK to tell a worker from a human; a manufactured agent is NEITHER, so
# that dichotomy is invalid here. This script therefore demands affirmative, artifact-
# bound proof and refuses in every other state, with NO in-band bypass:
#
#   exit 77  no human approval bound to THIS slug+hash (missing/forgeable/mismatched card)
#   exit 78  the membrane on disk does not hash to the approved hash (swapped content)
#   exit 79  OS-isolation preflight failed (prod install on a host where the gateway uid
#            could read the ops membrane) — Gate 1, ship-blocking; use --sandbox for tests
#   exit  1  the membrane failed agent_factory_verify.sh --lint
#
# Actions: (default) install | --update | --revoke
# Usage:
#   agent_install.sh --profile-dir <path/to/SLUG> --approval-task <id> [--home <HERMES_HOME>]
#                    [--repo <root>] [--sandbox] [--update] [--revoke] [--slug <slug>]
#
# Never echo a credential. Prod secrets live in engineering-ops/.env and are injected by
# name (filtered through factory-keys.yaml), never printed.
set -euo pipefail

PATH=/usr/sbin:/usr/bin:/sbin:/bin
export PATH
unset PYTHONHOME PYTHONPATH PYTHONSTARTUP PYTHONINSPECT PYTHONWARNINGS PYTHONBREAKPOINT
unset OPENSSL_CONF OPENSSL_MODULES BASH_ENV ENV CDPATH GIT_CONFIG_GLOBAL GIT_CONFIG_SYSTEM
PYTHON_BIN=/usr/bin/python3
[ -x "$PYTHON_BIN" ] || {
  echo "agent_install.sh: REFUSE — trusted /usr/bin/python3 is unavailable." >&2
  exit 70
}

ARGUMENT_COUNT=$#
ACTION="install"
PROFILE_DIR=""
APPROVAL_TASK=""
HOME_DIR="${HERMES_HOME:-$HOME/.hermes}"
HOME_EXPLICIT=0
REPO=""
SANDBOX=0
ACCEPT_SHARED_UID=0
SLUG=""

while [ $# -gt 0 ]; do
  case "$1" in
    --profile-dir) PROFILE_DIR="${2:-}"; shift 2 ;;
    --approval-task) APPROVAL_TASK="${2:-}"; shift 2 ;;
    --home) HOME_DIR="${2:-}"; HOME_EXPLICIT=1; shift 2 ;;
    --repo) REPO="${2:-}"; shift 2 ;;
    --slug) SLUG="${2:-}"; shift 2 ;;
    --sandbox) SANDBOX=1; shift ;;
    # Explicit operator override for a SINGLE-UID host (like a personal root VM) where the
    # OS-isolation preflight (distinct ops uid) can never be satisfied. It installs into the
    # DEFAULT production home and waives ONLY the exit-79 isolation check — the human-approval
    # gate (77), the content-hash binding (78), and the lint re-check are ALL still enforced.
    # The operator is affirming that on this box every profile already shares one uid (the
    # documented residual), so software isolation adds nothing here. NOT for a multi-tenant host.
    --accept-shared-uid-risk) ACCEPT_SHARED_UID=1; shift ;;
    --update) ACTION="update"; shift ;;
    --revoke) ACTION="revoke"; shift ;;
    -h|--help) grep '^#' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "agent_install.sh: unknown arg: $1" >&2; exit 64 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
CONTROL_ROOT="${HERMES_AGENT_CONTROL_ROOT:-$SCRIPT_DIR}"

# The installer, verifier, and credential policy are one immutable control release.
# Validate owner, mode, manifest membership, and bytes on every invocation; approval
# below binds the exact policy digest so changing releases invalidates old approvals.
CONTROL_INFO="$("$PYTHON_BIN" -I - "$CONTROL_ROOT" "$0" <<'PY'
import hashlib
import json
import os
import stat
import sys
from pathlib import Path

root = Path(sys.argv[1]).resolve(strict=True)
running = Path(sys.argv[2]).resolve(strict=True)
if running != root / "agent_install.sh":
    raise SystemExit("running installer is outside the control root")
required = {
    "agent_install.sh": 0o555,
    "agent_factory_verify.sh": 0o555,
    "factory-keys.yaml": 0o444,
    "using-your-skills.md": 0o444,
    "self-evolution-loop.md": 0o444,
}
manifest_path = root / "control-manifest.json"
manifest_meta = manifest_path.lstat()
if not stat.S_ISREG(manifest_meta.st_mode) or stat.S_IMODE(manifest_meta.st_mode) != 0o444:
    raise SystemExit("unsafe control manifest metadata")
if manifest_meta.st_uid != os.geteuid():
    raise SystemExit("unsafe control manifest owner")
manifest_bytes = manifest_path.read_bytes()
manifest = json.loads(manifest_bytes.decode("ascii"))
if manifest.get("schema_version") != 1 or manifest.get("factory_policy_version") != 1:
    raise SystemExit("unsupported factory control manifest")
files = manifest.get("files")
if not isinstance(files, dict):
    raise SystemExit("invalid factory control manifest")
for name, mode in required.items():
    path = root / name
    metadata = path.lstat()
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.geteuid()
        or stat.S_IMODE(metadata.st_mode) != mode
    ):
        raise SystemExit(f"unsafe factory control file: {name}")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if files.get(name) != digest:
        raise SystemExit(f"factory control manifest mismatch: {name}")
release_digest = hashlib.sha256(manifest_bytes).hexdigest()
print(f"factory-control-v1:sha256:{release_digest}")
PY
)" || {
  echo "agent_install.sh: REFUSE — immutable factory control validation failed." >&2
  exit 78
}
FACTORY_CONTROL_BINDING="$CONTROL_INFO"
VERIFY="$CONTROL_ROOT/agent_factory_verify.sh"
FACTORY_KEYS="$CONTROL_ROOT/factory-keys.yaml"

# Kanban workers receive a profile-local HERMES_HOME. Resolve the one admissible
# engineering-ops profile location back to the global Hermes root before deriving
# profiles/, kanban/, or agent-profiles/ paths.
if [ "$HOME_EXPLICIT" -eq 0 ] && [ -n "${HERMES_HOME:-}" ]; then
  HOME_DIR="$("$PYTHON_BIN" -I - "$HOME_DIR" "${HERMES_ENGINEERING_OPS_PROFILE:-engineering-ops}" <<'PY'
import sys
from pathlib import Path

home = Path(sys.argv[1]).expanduser().resolve(strict=True)
ops_profile = sys.argv[2]
if home.name == ops_profile and home.parent.name in {"profiles", "agent-profiles"}:
    home = home.parent.parent
print(home)
PY
)" || {
    echo "agent_install.sh: REFUSE — HERMES_HOME is not a safe existing Hermes root." >&2
    exit 78
  }
fi
export HERMES_GLOBAL_HOME="$HOME_DIR"

# The unattended engineering-ops permission is intentionally the exact
# zero-argument command. Derive the only admissible install target from this
# worker card's single canonical, done+unassigned direct parent. Explicit
# arguments remain available only to a separately approved trusted operator.
if [ "$ARGUMENT_COUNT" -eq 0 ]; then
  if [ -z "${HERMES_KANBAN_TASK:-}" ]; then
    echo "agent_install.sh: REFUSE — zero-argument mode requires a kanban worker task." >&2
    exit 77
  fi
  DERIVED_INSTALL="$("$PYTHON_BIN" -I - "${HERMES_KANBAN_TASK}" "$FACTORY_CONTROL_BINDING" <<'PY' 2>/dev/null || true
import os
import re
import sqlite3
import sys
from pathlib import Path

worker_task, policy_binding = sys.argv[1:3]
board = os.environ.get("HERMES_KANBAN_BOARD") or None
db_path = os.environ.get("HERMES_KANBAN_DB", "").strip()
if not db_path:
    home = Path(os.environ.get("HERMES_GLOBAL_HOME") or Path.home() / ".hermes")
    if not board:
        try:
            board = (home / "kanban" / "current").read_text(encoding="utf-8").strip()
        except OSError:
            board = "default"
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", board):
        raise SystemExit(1)
    db_path = str(
        home / "kanban.db"
        if board == "default"
        else home / "kanban" / "boards" / board / "kanban.db"
    )
if not os.path.isabs(db_path) or not os.path.isfile(db_path):
    raise SystemExit(1)
conn = sqlite3.connect(db_path)
conn.execute("PRAGMA query_only=ON")
conn.row_factory = sqlite3.Row
matches = []
worker = conn.execute(
    "SELECT id, workspace_path FROM tasks WHERE id = ?", (worker_task,)
).fetchone()
if worker is None:
    raise SystemExit(1)
workspace = str(worker["workspace_path"] or "")
if not os.path.isabs(workspace) or any(char in workspace for char in "\t\r\n"):
    raise SystemExit(1)
workspace = str(Path(workspace).resolve(strict=True))
rows = conn.execute(
    """
    SELECT t.id, t.status, t.assignee, t.title
    FROM task_links AS l JOIN tasks AS t ON t.id = l.parent_id
    WHERE l.child_id = ? ORDER BY t.id
    """,
    (worker_task,),
).fetchall()
for card in rows:
    status = str(card["status"] or "")
    assignee = str(card["assignee"] or "").strip()
    title = str(card["title"] or "").strip()
    match = re.fullmatch(
        r"AGENT-MINT APPROVAL:\s*([a-z0-9][a-z0-9-]{0,63})\s*@\s*"
        r"sha256:[0-9a-f]{64}\s+" + re.escape(policy_binding),
        title,
    )
    if status == "done" and not assignee and match:
        matches.append((str(card["id"]), match.group(1)))
if len(matches) != 1:
    raise SystemExit(1)
print(*matches[0], workspace, sep="\t")
PY
)"
  IFS=$'\t' read -r APPROVAL_TASK SLUG PROFILE_ROOT <<EOF
$DERIVED_INSTALL
EOF
  if [ -z "$APPROVAL_TASK" ] || [ -z "$SLUG" ] || [ -z "$PROFILE_ROOT" ]; then
    echo "agent_install.sh: REFUSE — worker must have exactly one canonical done+unassigned AGENT-MINT direct parent." >&2
    exit 77
  fi
  PROFILE_DIR="$PROFILE_ROOT/profile_templates/$SLUG"
fi

if [ -z "$REPO" ] && [ -n "$PROFILE_DIR" ]; then
  REPO="$(cd "$PROFILE_DIR/../.." 2>/dev/null && pwd || true)"
fi
if [ "$ACTION" != "revoke" ] && { [ -z "$REPO" ] || [ ! -d "$REPO" ]; }; then
  echo "agent_install.sh: REFUSE — could not resolve the approved profile repository." >&2
  exit 78
fi

# Derive slug: explicit flag, else the profile-dir basename.
if [ -z "$SLUG" ] && [ -n "$PROFILE_DIR" ]; then
  SLUG="$(basename "$(cd "$PROFILE_DIR" 2>/dev/null && pwd || echo "$PROFILE_DIR")")"
fi
if [ -z "$SLUG" ]; then
  echo "agent_install.sh: cannot determine slug (pass --slug or --profile-dir)" >&2
  exit 64
fi

# --- APPROVAL PROOF (UNCONDITIONAL — the fail-closed core) ------------------------
# There is no worker-vs-human conditional and no skip env var. An approval task id is
# ALWAYS required; the card must be status=done AND unassigned (only a human can complete
# an unassigned card — the worker gate guard refuses a worker doing so), and its body/title
# must name THIS slug and the approved hash. If HERMES_KANBAN_TASK is set (we are the ops
# install worker), the approval must additionally be a DIRECT parent of our card.
if [ -z "$APPROVAL_TASK" ]; then
  echo "agent_install.sh: REFUSE — --approval-task is required (no human approval => no install)" >&2
  exit 77
fi

APPROVED_HASH="$("$PYTHON_BIN" -I - "$APPROVAL_TASK" "$SLUG" "${HERMES_KANBAN_TASK:-}" "$FACTORY_CONTROL_BINDING" <<'PY' 2>/dev/null || echo "ERROR"
import os, re, sqlite3, sys
from pathlib import Path
task_id, slug, worker_task, policy_binding = sys.argv[1:5]
board = os.environ.get("HERMES_KANBAN_BOARD") or None
try:
    db_path = os.environ.get("HERMES_KANBAN_DB", "").strip()
    if not db_path:
        home = Path(os.environ.get("HERMES_GLOBAL_HOME") or Path.home() / ".hermes")
        if not board:
            try:
                board = (home / "kanban" / "current").read_text(encoding="utf-8").strip()
            except OSError:
                board = "default"
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", board):
            raise ValueError
        db_path = str(
            home / "kanban.db"
            if board == "default"
            else home / "kanban" / "boards" / board / "kanban.db"
        )
    if not os.path.isabs(db_path) or not os.path.isfile(db_path):
        raise ValueError
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA query_only=ON")
    conn.row_factory = sqlite3.Row
    card = conn.execute(
        "SELECT id, status, assignee, title FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
except Exception:
    print("ERROR"); sys.exit(0)
if card is None:
    print("NO_CARD"); sys.exit(0)
status = str(card["status"] or "")
assignee = str(card["assignee"] or "").strip()
if status != "done" or assignee:
    print("NOT_APPROVED"); sys.exit(0)
# The canonical title, and only the title, binds this exact slug and hash.
title = str(card["title"] or "").strip()
m = re.fullmatch(
    r"AGENT-MINT APPROVAL:\s*" + re.escape(slug)
    + r"\s*@\s*sha256:([0-9a-f]{64})\s+" + re.escape(policy_binding),
    title,
)
if not m:
    print("SLUG_HASH_MISMATCH"); sys.exit(0)
# If we are a worker, the approval must be our DIRECT parent.
if worker_task:
    try:
        parents = {
            str(row[0])
            for row in conn.execute(
                "SELECT parent_id FROM task_links WHERE child_id = ?", (worker_task,)
            ).fetchall()
        }
    except Exception:
        parents = set()
    if task_id not in parents:
        print("NOT_DIRECT_PARENT"); sys.exit(0)
print("sha256:" + m.group(1))
PY
)"

case "$APPROVED_HASH" in
  sha256:*) echo "agent_install.sh: approval verified (done + unassigned + names $SLUG + hash)." ;;
  ERROR)  echo "agent_install.sh: REFUSE — could not read the kanban board to verify approval." >&2; exit 77 ;;
  *)      echo "agent_install.sh: REFUSE — approval card $APPROVAL_TASK is not a valid human approval for $SLUG ($APPROVED_HASH)." >&2; exit 77 ;;
esac

# --- HASH MATCH (exit 78) — the membrane on disk must be the approved bytes -------
if [ "$ACTION" != "revoke" ]; then
  if [ -z "$PROFILE_DIR" ] || [ ! -d "$PROFILE_DIR" ]; then
    echo "agent_install.sh: --profile-dir required for $ACTION" >&2; exit 64
  fi
  if [ "$SANDBOX" -eq 1 ] || [ "$(id -u)" != "0" ]; then
    STAGE_PARENT="$HOME_DIR/.agent-install-staging"
  else
    STAGE_PARENT="/var/lib/opencomputer-agent-install"
  fi
  if [ -L "$STAGE_PARENT" ]; then
    echo "agent_install.sh: REFUSE — staging parent is a symlink." >&2; exit 78
  fi
  mkdir -p "$STAGE_PARENT"
  chmod 700 "$STAGE_PARENT"
  stage_metadata="$(stat -c '%u %a %F' "$STAGE_PARENT" 2>/dev/null || stat -f '%u %Lp %HT' "$STAGE_PARENT" 2>/dev/null || true)"
  read -r stage_owner stage_mode stage_kind <<EOF
$stage_metadata
EOF
  if [ "$stage_owner" != "$(id -u)" ] || [ "$stage_mode" != "700" ] || [ -L "$STAGE_PARENT" ] || [ ! -d "$STAGE_PARENT" ]; then
    echo "agent_install.sh: REFUSE — staging parent must be an ops-owned mode-700 directory." >&2
    exit 78
  fi
  STAGE_ROOT="$(mktemp -d "$STAGE_PARENT/install.XXXXXXXX")"
  STAGED_PROFILE="$STAGE_ROOT/$SLUG"
  mkdir -m 700 "$STAGED_PROFILE"
  cleanup_staging() { rm -rf -- "$STAGE_ROOT"; }
  trap cleanup_staging EXIT HUP INT TERM
  cp -R -- "$PROFILE_DIR/." "$STAGED_PROFILE/"
  PROFILE_DIR="$STAGED_PROFILE"
  ACTUAL_HASH="$(bash "$VERIFY" --hash --profile-dir "$PROFILE_DIR")"
  if [ "$ACTUAL_HASH" != "$APPROVED_HASH" ]; then
    echo "agent_install.sh: REFUSE — membrane hash $ACTUAL_HASH != approved $APPROVED_HASH (swapped content)." >&2
    exit 78
  fi
  echo "agent_install.sh: content hash matches the approved hash."
fi

# --- OS-ISOLATION PREFLIGHT (exit 79) — Gate 1 -----------------------------------
# A production install must run under an ops uid the gateway uid cannot impersonate, and
# the ops .env must be unreadable by the gateway uid. On a shared-uid host this cannot be
# satisfied, so a prod install is structurally refused. --sandbox (a non-default test
# HERMES_HOME, no prod creds) skips this with a loud log — that is the E2E path.
DEFAULT_HOME="$HOME/.hermes"
if [ "$SANDBOX" -eq 1 ]; then
  if [ "$(cd "$HOME_DIR" && pwd)" = "$(cd "$DEFAULT_HOME" 2>/dev/null && pwd || echo /nonexistent)" ]; then
    echo "agent_install.sh: REFUSE — --sandbox may not target the default home ($DEFAULT_HOME)." >&2
    exit 79
  fi
  echo "agent_install.sh: SANDBOX MODE — OS-isolation preflight SKIPPED, NO prod creds injected, home=$HOME_DIR (NOT production)."
else
  ops_profile="${HERMES_ENGINEERING_OPS_PROFILE:-engineering-ops}"
  ops_sentinel="$DEFAULT_HOME/profiles/$ops_profile/.ops-sentinel"
  ops_env="$DEFAULT_HOME/profiles/$ops_profile/.env"
  gw_uid="${HERMES_GATEWAY_UID:-}"
  me="$(id -u)"
  isolation_ok=1
  if [ ! -f "$ops_sentinel" ]; then echo "  isolation: missing ops sentinel $ops_sentinel" >&2; isolation_ok=0; fi
  if [ -f "$ops_env" ]; then
    perm="$(stat -c '%a' "$ops_env" 2>/dev/null || stat -f '%Lp' "$ops_env" 2>/dev/null || echo '')"
    case "$perm" in 600|400) : ;; *) echo "  isolation: ops .env perms '$perm' not 600/400" >&2; isolation_ok=0 ;; esac
  fi
  if [ -z "$gw_uid" ] || [ "$gw_uid" = "$me" ]; then
    echo "  isolation: gateway uid not declared distinct from ops uid (set HERMES_GATEWAY_UID to a different uid)" >&2
    isolation_ok=0
  fi
  # The mechanism must be REAL, not a bare HERMES_GATEWAY_UID assertion: the base config
  # must map the untrusted stage profile(s) to a low-priv uid via kanban.worker_uid_map,
  # and that uid must be the declared gateway-worker uid. Without this, workers still run
  # as root and the "isolation" is cosmetic (the recon finding this preflight now closes).
  base_cfg="$DEFAULT_HOME/config.yaml"
  stage_profiles="${HERMES_ENGINEERING_STAGE_PROFILES:-engineering,swe-oc}"
  mapped_user="$(awk -v profiles="$stage_profiles" '
    BEGIN { split(profiles, wanted, ","); in_kanban=0; in_map=0 }
    /^[^[:space:]]/ { in_kanban = ($0 ~ /^kanban:[[:space:]]*$/); in_map=0 }
    in_kanban && /^  worker_uid_map:[[:space:]]*$/ { in_map=1; next }
    in_map && /^  [^[:space:]]/ { in_map=0 }
    in_map && /^    [A-Za-z0-9_-]+:[[:space:]]*/ {
      line=$0; sub(/^    /, "", line); key=line; sub(/:.*/, "", key)
      value=line; sub(/^[^:]+:[[:space:]]*/, "", value); gsub(/^["'\'' ]+|["'\'' ]+$/, "", value)
      for (i in wanted) if (key == wanted[i]) { print value; exit }
    }
  ' "$base_cfg" 2>/dev/null || true)"
  mapped_uid="$(id -u "$mapped_user" 2>/dev/null || echo ERR)"
  case "$mapped_uid" in
    "$gw_uid") ;;
    *)
    echo "  isolation: base config kanban.worker_uid_map does not map any stage profile (${stage_profiles}) to the gateway-worker uid ($gw_uid); the drop is not active (got: ${mapped_uid})" >&2
    isolation_ok=0
    ;;
  esac
  if [ "$isolation_ok" -ne 1 ]; then
    if [ "$ACCEPT_SHARED_UID" -eq 1 ]; then
      echo "agent_install.sh: WARNING — OS-isolation preflight NOT satisfied, but --accept-shared-uid-risk" >&2
      echo "  was given. Installing into the production home on a SINGLE-UID host. The human-approval gate," >&2
      echo "  hash binding, and lint are still enforced; the RESIDUAL is that a fully hostile process sharing" >&2
      echo "  this uid could bypass software gates (true of every profile on this box). NOT for multi-tenant hosts." >&2
    else
      echo "agent_install.sh: REFUSE — OS-isolation preflight failed (Gate 1). A production install requires a" >&2
      echo "  separate ops uid the gateway cannot read. Provision it, run --sandbox for testing, or (single-uid" >&2
      echo "  host only) pass --accept-shared-uid-risk to install into the production home anyway." >&2
      exit 79
    fi
  else
    echo "agent_install.sh: OS-isolation preflight passed."
  fi
fi

# --- LINT RE-CHECK (fail-closed) --------------------------------------------------
if [ "$ACTION" != "revoke" ]; then
  if ! bash "$VERIFY" --lint --profile-dir "$PROFILE_DIR"; then
    echo "agent_install.sh: REFUSE — membrane failed the lint gate." >&2
    exit 1
  fi
fi

PROFILES_DIR="$HOME_DIR/profiles"
AGENT_PROFILES_DIR="$HOME_DIR/agent-profiles"
AGENTS_DIR="$HOME_DIR/agents"
MANIFEST="$AGENTS_DIR/.factory-manifest.json"
mkdir -p "$PROFILES_DIR" "$AGENT_PROFILES_DIR" "$AGENTS_DIR"

stamp() { date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || echo unknown; }

# --- REVOKE -----------------------------------------------------------------------
if [ "$ACTION" = "revoke" ]; then
  # Unpublish the global-pool skill categories this agent published at install (LOW gap:
  # an orphaned seed skill left in the global pool after revoke). The categories are the
  # membrane's own skill dirs; only remove a global category that matches (so we never
  # delete a category another agent shares — the default category == slug is exclusive).
  if [ -d "$PROFILES_DIR/$SLUG/skills" ]; then
    for cat_dir in "$PROFILES_DIR/$SLUG"/skills/*/; do
      [ -d "$cat_dir" ] || continue
      cat_name="$(basename "$cat_dir")"
      # Only unpublish if the global category is exactly this agent's (name == slug or a
      # slug-prefixed category), never a shared vertical category.
      case "$cat_name" in
        "$SLUG"|"$SLUG"-*) rm -rf "$HOME_DIR/skills/$cat_name" 2>/dev/null; echo "agent_install.sh: unpublished global skill category '$cat_name'" ;;
      esac
    done
  fi
  rm -rf "$PROFILES_DIR/$SLUG" "$AGENT_PROFILES_DIR/$SLUG" "$AGENTS_DIR/$SLUG.md"
  "$PYTHON_BIN" -I - "$MANIFEST" "$SLUG" <<'PY' 2>/dev/null || true
import json, os, shutil, sys
mf, slug = sys.argv[1], sys.argv[2]
if not os.path.isfile(mf):
    raise SystemExit(0)
try:
    loaded = json.load(open(mf))
    data = loaded if isinstance(loaded, dict) else {}
    if not isinstance(loaded, dict):
        raise ValueError("manifest is not a JSON object")
except Exception:
    # Do NOT wipe every other agent's record on a corrupt manifest — back it up and stop.
    shutil.copy2(mf, mf + ".corrupt")
    raise SystemExit(0)
data.pop(slug, None)
tmp = mf + ".tmp"
json.dump(data, open(tmp, "w"), indent=2)
os.replace(tmp, mf)  # atomic
PY
  echo "agent_install.sh: REVOKED '$SLUG' (both trees + manifest entry removed)."
  echo "INSTALL: REVOKED slug=$SLUG ts=$(stamp)"
  exit 0
fi

# --- INSTALL / UPDATE — prepare complete trees, then atomically exchange ------------
CLI_PUBLISH="$(mktemp -d "$PROFILES_DIR/.${SLUG}.publish.XXXXXXXX")"
GATEWAY_PUBLISH="$(mktemp -d "$AGENT_PROFILES_DIR/.${SLUG}.publish.XXXXXXXX")"
GLOBAL_SKILL_PUBLISH=""
AGENT_CARD_PUBLISH=""
MANIFEST_PUBLISH=""
cleanup_publish() {
  local path
  for path in "$CLI_PUBLISH" "$GATEWAY_PUBLISH" "$GLOBAL_SKILL_PUBLISH"; do
    [ -n "$path" ] && rm -rf -- "$path"
  done
  for path in "$AGENT_CARD_PUBLISH" "$MANIFEST_PUBLISH"; do
    [ -n "$path" ] && rm -f -- "$path"
  done
}
trap 'cleanup_publish; cleanup_staging' EXIT HUP INT TERM
cp -R "$PROFILE_DIR/." "$CLI_PUBLISH/"
cp -f "$PROFILE_DIR/SOUL.md" "$GATEWAY_PUBLISH/SOUL.md"

# Substitute <REPO> while the new tree is private. No reader can observe a partially
# rewritten config or a profile whose credentials have not yet been prepared.
if grep -q '<REPO>' "$CLI_PUBLISH/config.yaml" 2>/dev/null; then
  sed "s#<REPO>#${REPO}#g" "$CLI_PUBLISH/config.yaml" > "$CLI_PUBLISH/config.yaml.tmp"
  mv "$CLI_PUBLISH/config.yaml.tmp" "$CLI_PUBLISH/config.yaml"
fi

# --- CREDENTIAL INJECTION (production only, filtered by immutable policy) ---------
# Sandbox injects NOTHING. Production copies only names allowed by the exact
# factory-keys policy digest bound into the human approval above.
if [ "$SANDBOX" -eq 0 ]; then
  ops_profile="${HERMES_ENGINEERING_OPS_PROFILE:-engineering-ops}"
  ops_env="$DEFAULT_HOME/profiles/$ops_profile/.env"
  creds_md="$CLI_PUBLISH/CREDENTIALS.md"
  cfg_yaml="$CLI_PUBLISH/config.yaml"
  if [ -f "$creds_md" ] && [ -f "$ops_env" ]; then
    "$PYTHON_BIN" -I - "$creds_md" "$ops_env" "$FACTORY_KEYS" "$CLI_PUBLISH/.env" "$cfg_yaml" <<'PY'
import os, re, sys
creds_md, ops_env, keys_yaml, dest_env, cfg_yaml = sys.argv[1:6]
requested = set(re.findall(r"\$\{([A-Z0-9_]+)\}", open(creds_md, encoding="utf-8", errors="replace").read()))
risk_class = None
allow = set()
try:
    in_factory = False
    for raw in open(cfg_yaml, encoding="utf-8", errors="strict"):
        line = raw.rstrip("\n")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.startswith((" ", "\t")):
            in_factory = line == "factory:"
            continue
        if in_factory:
            match = re.fullmatch(r"  risk_class:\s*([a-z][a-z0-9-]{0,63})\s*", line)
            if match:
                if risk_class is not None:
                    raise ValueError("duplicate factory risk_class")
                risk_class = match.group(1)

    keys = {}
    current_class = None
    for raw in open(keys_yaml, encoding="utf-8", errors="strict"):
        line = raw.rstrip("\n")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        class_match = re.fullmatch(r"([a-z][a-z0-9-]{0,63}):\s*", line)
        if class_match:
            current_class = class_match.group(1)
            if current_class in keys:
                raise ValueError("duplicate credential class")
            keys[current_class] = set()
            continue
        name_match = re.fullmatch(r"  -\s*([A-Z][A-Z0-9_]*)\s*", line)
        if not name_match or current_class is None:
            raise ValueError("unsupported factory-keys syntax")
        keys[current_class].add(name_match.group(1))
    if risk_class in keys:
        allow = keys[risk_class]
except Exception:
    allow = set()
ops_vals = {}
for line in open(ops_env, encoding="utf-8", errors="replace"):
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        key, value = line.split("=", 1)
        ops_vals[key.strip()] = value.strip()
inject = [key for key in requested if key in allow and key in ops_vals]
denied = [key for key in requested if key not in allow]
with open(dest_env, "w", encoding="utf-8") as destination:
    for key in inject:
        destination.write(f"{key}={ops_vals[key]}\n")
os.chmod(dest_env, 0o600)
print(f"agent_install.sh: risk_class={risk_class!r}; injected {len(inject)} in-class cred name(s); denied {len(denied)} out-of-class request(s).")
PY
  fi
fi

# Stage every gateway-visible artifact before publishing any of them. The global
# factory category is exclusive to the slug, so an update replaces it exactly and
# removed skill files cannot survive from an older release.
GLOBAL_SKILLS="$HOME_DIR/skills"
mkdir -p "$GLOBAL_SKILLS"
if [ ! -d "$PROFILE_DIR/skills/$SLUG" ]; then
  echo "agent_install.sh: REFUSE — factory profile must own the exclusive skill category '$SLUG'." >&2
  exit 78
fi
for cat_dir in "$PROFILE_DIR"/skills/*/; do
  [ -d "$cat_dir" ] || continue
  [ "$(basename "$cat_dir")" = "$SLUG" ] || {
    echo "agent_install.sh: REFUSE — shared or additional global skill categories are not transaction-safe." >&2
    exit 78
  }
done
GLOBAL_SKILL_PUBLISH="$(mktemp -d "$GLOBAL_SKILLS/.${SLUG}.publish.XXXXXXXX")"
cp -R "$PROFILE_DIR/skills/$SLUG/." "$GLOBAL_SKILL_PUBLISH/"

AGENT_CARD_PUBLISH="$(mktemp "$AGENTS_DIR/.${SLUG}.card.XXXXXXXX")"
{
  echo "---"
  echo "name: $SLUG"
  echo "source: agent-factory"
  echo "content_hash: $APPROVED_HASH"
  echo "approval_task: $APPROVAL_TASK"
  echo "installed_at: $(stamp)"
  echo "sandbox: $([ "$SANDBOX" -eq 1 ] && echo true || echo false)"
  echo "---"
  echo
  echo "Manufactured by the engineering agent factory. See profiles/$SLUG/SOUL.md."
} > "$AGENT_CARD_PUBLISH"

MANIFEST_PUBLISH="$(mktemp "$AGENTS_DIR/.factory-manifest.publish.XXXXXXXX")"
"$PYTHON_BIN" -I - "$MANIFEST" "$MANIFEST_PUBLISH" "$SLUG" "$APPROVED_HASH" "$APPROVAL_TASK" "$SANDBOX" "$(stamp)" <<'PY'
import json
import os
import shutil
import sys

current, destination, slug, content_hash, approval, sandbox, installed_at = sys.argv[1:8]
data = {}
if os.path.isfile(current):
    try:
        with open(current, encoding="utf-8") as handle:
            loaded = json.load(handle)
        if not isinstance(loaded, dict):
            raise ValueError("manifest is not a JSON object")
        data = loaded
    except Exception as error:
        shutil.copy2(current, current + ".corrupt")
        raise SystemExit(f"factory manifest is corrupt; preserved copy: {error}")
data[slug] = {
    "content_hash": content_hash,
    "approval_task": approval,
    "sandbox": sandbox == "1",
    "installed_at": installed_at,
}
with open(destination, "w", encoding="utf-8") as handle:
    json.dump(data, handle, indent=2, sort_keys=True)
    handle.write("\n")
    handle.flush()
    os.fsync(handle.fileno())
PY
chmod 600 "$AGENT_CARD_PUBLISH" "$MANIFEST_PUBLISH"

cleanup_publish() {
  local path
  for path in "$CLI_PUBLISH" "$GATEWAY_PUBLISH" "$GLOBAL_SKILL_PUBLISH"; do
    [ -n "$path" ] && rm -rf -- "$path"
  done
  for path in "$AGENT_CARD_PUBLISH" "$MANIFEST_PUBLISH"; do
    [ -n "$path" ] && rm -f -- "$path"
  done
}
trap 'cleanup_publish; cleanup_staging' EXIT HUP INT TERM

# Linux production uses renameat2(RENAME_EXCHANGE); Darwin supports renamex_np for
# regression tests. All fallible copying and manifest generation finished above.
# Profiles are activated last, after the exact skill category and metadata are visible.
"$PYTHON_BIN" -I - \
  "$GLOBAL_SKILL_PUBLISH" "$GLOBAL_SKILLS/$SLUG" \
  "$AGENT_CARD_PUBLISH" "$AGENTS_DIR/$SLUG.md" \
  "$MANIFEST_PUBLISH" "$MANIFEST" \
  "$GATEWAY_PUBLISH" "$AGENT_PROFILES_DIR/$SLUG" \
  "$CLI_PUBLISH" "$PROFILES_DIR/$SLUG" <<'PY'
import ctypes
import os
import platform
import shutil
import stat
import sys

arguments = sys.argv[1:]
if len(arguments) % 2:
    raise SystemExit("publication transaction requires source/destination pairs")
pairs = list(zip(arguments[::2], arguments[1::2]))

def exchange(source, destination):
    had_destination = os.path.lexists(destination)
    if had_destination:
        source_metadata = os.lstat(source)
        destination_metadata = os.lstat(destination)
        source_is_dir = stat.S_ISDIR(source_metadata.st_mode)
        destination_is_dir = stat.S_ISDIR(destination_metadata.st_mode)
        if (
            stat.S_ISLNK(destination_metadata.st_mode)
            or source_is_dir != destination_is_dir
            or (not source_is_dir and not stat.S_ISREG(destination_metadata.st_mode))
        ):
            raise RuntimeError(f"existing publication path is unsafe: {destination}")
        libc = ctypes.CDLL(None, use_errno=True)
        source_b = os.fsencode(source)
        destination_b = os.fsencode(destination)
        if platform.system() == "Linux" and hasattr(libc, "renameat2"):
            result = libc.renameat2(-100, source_b, -100, destination_b, 2)
        elif platform.system() == "Darwin" and hasattr(libc, "renamex_np"):
            result = libc.renamex_np(source_b, destination_b, 2)
        else:
            raise RuntimeError("atomic directory exchange is unavailable")
        if result != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
    else:
        os.replace(source, destination)
    parent_fd = os.open(os.path.dirname(destination), os.O_RDONLY)
    try:
        os.fsync(parent_fd)
    finally:
        os.close(parent_fd)
    return had_destination

published = []
try:
    for source, destination in pairs:
        had_destination = exchange(source, destination)
        published.append((source, destination, had_destination))
except BaseException:
    # Best-effort rollback uses the same atomic exchange. Even if power is lost, every
    # visible path remains a complete old or new directory, never missing or partial.
    for source, destination, had_destination in reversed(published):
        if had_destination:
            exchange(source, destination)
            shutil.rmtree(source, ignore_errors=True)
        elif os.path.exists(destination):
            os.replace(destination, source)
    raise
else:
    for source, _destination, had_destination in published:
        if had_destination:
            if os.path.isdir(source):
                shutil.rmtree(source)
            else:
                os.unlink(source)
PY
echo "agent_install.sh: published exact global skill category -> $GLOBAL_SKILLS/$SLUG"
echo "agent_install.sh: published metadata -> $AGENTS_DIR/$SLUG.md + .factory-manifest.json"
echo "agent_install.sh: activated gateway tree -> $AGENT_PROFILES_DIR/$SLUG"
echo "agent_install.sh: activated CLI tree -> $PROFILES_DIR/$SLUG"

echo "INSTALL: OK slug=$SLUG hash=$APPROVED_HASH home=$HOME_DIR sandbox=$SANDBOX ts=$(stamp)"
exit 0
