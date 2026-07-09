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

ACTION="install"
PROFILE_DIR=""
APPROVAL_TASK=""
HOME_DIR="${HERMES_HOME:-$HOME/.hermes}"
REPO=""
SANDBOX=0
ACCEPT_SHARED_UID=0
SLUG=""

while [ $# -gt 0 ]; do
  case "$1" in
    --profile-dir) PROFILE_DIR="${2:-}"; shift 2 ;;
    --approval-task) APPROVAL_TASK="${2:-}"; shift 2 ;;
    --home) HOME_DIR="${2:-}"; shift 2 ;;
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
[ -z "$REPO" ] && REPO="$(cd "$SCRIPT_DIR/.." && pwd)"
VERIFY="$SCRIPT_DIR/agent_factory_verify.sh"

resolve_repo_python() {
  local path_py candidate cwd_root
  cwd_root="$(git -C "${PWD:-.}" rev-parse --show-toplevel 2>/dev/null || true)"
  for candidate in "$cwd_root/.venv/bin/python3" "$cwd_root/.venv/bin/python" \
                   "$cwd_root/venv/bin/python3" "$cwd_root/venv/bin/python" \
                   "$REPO/.venv/bin/python3" "$REPO/.venv/bin/python" \
                   "$REPO/venv/bin/python3" "$REPO/venv/bin/python"; do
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

APPROVED_HASH="$("$PYTHON_BIN" - "$APPROVAL_TASK" "$SLUG" "${HERMES_KANBAN_TASK:-}" <<'PY' 2>/dev/null || echo "ERROR"
import os, re, sys
task_id, slug, worker_task = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    from hermes_cli import kanban_db as kb
except Exception:
    print("ERROR"); sys.exit(0)
board = os.environ.get("HERMES_KANBAN_BOARD") or None
try:
    conn = kb.connect(board=board)
    card = kb.get_task(conn, task_id)
except Exception:
    print("ERROR"); sys.exit(0)
if card is None:
    print("NO_CARD"); sys.exit(0)
status = (getattr(card, "status", "") or "")
assignee = (getattr(card, "assignee", "") or "").strip()
if status != "done" or assignee:
    print("NOT_APPROVED"); sys.exit(0)
# The approval must be the canonical AGENT-MINT title binding THIS slug (exact, not a
# substring) to a sha256 hash: "AGENT-MINT APPROVAL: <slug> @ sha256:<64hex>". An exact
# match stops an approval for slug 'support' from authorizing an install of 'sup'.
text = " ".join(str(getattr(card, f, "") or "") for f in ("title", "body", "summary"))
m = re.search(r"AGENT-MINT APPROVAL:\s*" + re.escape(slug) + r"\s*@\s*sha256:([0-9a-f]{64})\b", text)
if not m:
    print("SLUG_HASH_MISMATCH"); sys.exit(0)
# If we are a worker, the approval must be our DIRECT parent.
if worker_task:
    try:
        parents = set(kb.parent_ids(conn, worker_task))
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
  mapped_uid="$("$PYTHON_BIN" - "$base_cfg" "$gw_uid" "$stage_profiles" <<'PY' 2>/dev/null || echo ERR
import sys
try:
    import yaml, pwd
    cfg = yaml.safe_load(open(sys.argv[1])) or {}
    profiles = [p.strip() for p in (sys.argv[3] if len(sys.argv) > 3 else "engineering").split(",") if p.strip()]
    m = ((cfg.get("kanban") or {}).get("worker_uid_map") or {})
    if not isinstance(m, dict):
        print("UNMAPPED"); raise SystemExit
    for profile in profiles:
        if profile not in m:
            continue
        u = str(m[profile]).strip()
        print(f"{profile}:{pwd.getpwnam(u).pw_uid}")
        raise SystemExit
    print("UNMAPPED")
except SystemExit:
    pass
except Exception:
    print("ERR")
PY
)"
  case "$mapped_uid" in
    *":$gw_uid") ;;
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
  "$PYTHON_BIN" - "$MANIFEST" "$SLUG" <<'PY' 2>/dev/null || true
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

# --- INSTALL / UPDATE — both trees ------------------------------------------------
# CLI tree: delete-then-copy defeats install_profiles.sh's skip-if-SOUL write-once.
rm -rf "$PROFILES_DIR/$SLUG"
cp -R "$PROFILE_DIR" "$PROFILES_DIR/$SLUG"
# Substitute <REPO> in the installed config so absolute paths resolve on this host.
if grep -q '<REPO>' "$PROFILES_DIR/$SLUG/config.yaml" 2>/dev/null; then
  sed "s#<REPO>#${REPO}#g" "$PROFILES_DIR/$SLUG/config.yaml" > "$PROFILES_DIR/$SLUG/config.yaml.tmp" \
    && mv "$PROFILES_DIR/$SLUG/config.yaml.tmp" "$PROFILES_DIR/$SLUG/config.yaml"
fi
echo "agent_install.sh: installed CLI tree -> $PROFILES_DIR/$SLUG"

# Gateway tree: place SOUL.md, and pre-write config.yaml BEFORE any first request so the
# lazy seeder (which prefers profiles/<slug>/config.yaml) picks up the real config. On
# --update, delete the stale seeded copy so it re-seeds.
mkdir -p "$AGENT_PROFILES_DIR/$SLUG"
cp -f "$PROFILE_DIR/SOUL.md" "$AGENT_PROFILES_DIR/$SLUG/SOUL.md"
if [ "$ACTION" = "update" ]; then
  rm -f "$AGENT_PROFILES_DIR/$SLUG/config.yaml"
fi
echo "agent_install.sh: placed gateway SOUL -> $AGENT_PROFILES_DIR/$SLUG/SOUL.md"

# Global skills pool: the gateway (/agent) path resolves skills.allow:[category] from the
# GLOBAL skills dir, not the profile tree (that is how the shipped verticals' skills become
# gateway-visible). Copy each of this membrane's profile-local skill categories into the
# global pool so the domain seed skill resolves on BOTH the CLI and gateway paths. Scoped
# by category, so no other agent's skill set is touched.
GLOBAL_SKILLS="$HOME_DIR/skills"
if [ -d "$PROFILE_DIR/skills" ]; then
  for cat_dir in "$PROFILE_DIR"/skills/*/; do
    [ -d "$cat_dir" ] || continue
    cat_name="$(basename "$cat_dir")"
    mkdir -p "$GLOBAL_SKILLS/$cat_name"
    cp -R "$cat_dir." "$GLOBAL_SKILLS/$cat_name/"
    echo "agent_install.sh: published skill category '$cat_name' -> $GLOBAL_SKILLS/$cat_name (gateway-visible)"
  done
fi

# Manifest: agents/<slug>.md (gallery card + hash frontmatter) + .factory-manifest.json.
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
} > "$AGENTS_DIR/$SLUG.md"
"$PYTHON_BIN" - "$MANIFEST" "$SLUG" "$APPROVED_HASH" "$APPROVAL_TASK" "$SANDBOX" "$(stamp)" <<'PY'
import json, os, shutil, sys
mf, slug, h, appr, sandbox, ts = sys.argv[1:7]
data, existed = {}, os.path.isfile(mf)
if existed:
    try:
        loaded = json.load(open(mf))
        data = loaded if isinstance(loaded, dict) else {}
        if not isinstance(loaded, dict):
            raise ValueError("manifest is not a JSON object")
    except Exception as e:
        # A corrupt/partial manifest must NOT silently wipe every other agent's record.
        # Preserve it as a .corrupt backup and refuse to overwrite blindly.
        shutil.copy2(mf, mf + ".corrupt")
        print(f"agent_install.sh: WARN — manifest was corrupt ({e}); backed up to {mf}.corrupt", file=sys.stderr)
        data = {}
data[slug] = {"content_hash": h, "approval_task": appr, "sandbox": sandbox == "1", "installed_at": ts}
tmp = mf + ".tmp"
json.dump(data, open(tmp, "w"), indent=2)
os.replace(tmp, mf)  # atomic write so a crash mid-write cannot truncate the manifest
PY
echo "agent_install.sh: wrote manifest -> $AGENTS_DIR/$SLUG.md + .factory-manifest.json"

# --- CREDENTIAL INJECTION (production only, filtered by factory-keys.yaml) ---------
# Sandbox injects NOTHING (the staging agent uses the shared model auth). Production
# copies ONLY the env-var names this risk class is allowed, from ops .env, into the
# installed profile .env (0600). Names come from CREDENTIALS.md; the allow-set from
# factory-keys.yaml. Values are never printed.
if [ "$SANDBOX" -eq 0 ]; then
  ops_profile="${HERMES_ENGINEERING_OPS_PROFILE:-engineering-ops}"
  ops_env="$DEFAULT_HOME/profiles/$ops_profile/.env"
  keys_yaml="$REPO/profile_templates/engineering-ops/factory-keys.yaml"
  creds_md="$PROFILES_DIR/$SLUG/CREDENTIALS.md"
  cfg_yaml="$PROFILES_DIR/$SLUG/config.yaml"
  if [ -f "$creds_md" ] && [ -f "$ops_env" ] && [ -f "$keys_yaml" ]; then
    "$PYTHON_BIN" - "$creds_md" "$ops_env" "$keys_yaml" "$PROFILES_DIR/$SLUG/.env" "$cfg_yaml" <<'PY'
import os, re, sys
creds_md, ops_env, keys_yaml, dest_env, cfg_yaml = sys.argv[1:6]
requested = set(re.findall(r"\$\{([A-Z0-9_]+)\}", open(creds_md, encoding="utf-8", errors="replace").read()))
# The membrane's OWN risk class decides the allow-set — NOT the union of all classes.
# A missing/invalid class injects NOTHING (fail-closed): a support agent can never be
# handed a messaging or infra credential it did not earn by its class.
risk_class = None
allow = set()
try:
    import yaml
    cfg = yaml.safe_load(open(cfg_yaml, encoding="utf-8")) or {}
    risk_class = ((cfg.get("factory") or {}).get("risk_class"))
    keys = yaml.safe_load(open(keys_yaml)) or {}
    if risk_class in keys and isinstance(keys[risk_class], list):
        allow = set(keys[risk_class])
except Exception:
    allow = set()
ops_vals = {}
for line in open(ops_env, encoding="utf-8", errors="replace"):
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        k, val = line.split("=", 1); ops_vals[k.strip()] = val.strip()
inject = [k for k in requested if k in allow and k in ops_vals]
denied = [k for k in requested if k not in allow]
with open(dest_env, "a", encoding="utf-8") as f:
    for k in inject:
        f.write(f"{k}={ops_vals[k]}\n")
os.chmod(dest_env, 0o600)
print(f"agent_install.sh: risk_class={risk_class!r}; injected {len(inject)} in-class cred name(s); denied {len(denied)} out-of-class request(s).")
PY
  fi
fi

echo "INSTALL: OK slug=$SLUG hash=$APPROVED_HASH home=$HOME_DIR sandbox=$SANDBOX ts=$(stamp)"
exit 0
