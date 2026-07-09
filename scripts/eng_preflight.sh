#!/usr/bin/env bash
# eng_preflight.sh — refuse to build an engineering pipeline when the human deploy gate
# could silently evaporate.
#
# The gate rests on the deploy-approval card being UNASSIGNED: the dispatcher's spawn
# query only spawns ready tasks that HAVE an assignee, so an unassigned card parks in
# skipped_unassigned and waits for a human. But if `kanban.default_assignee` is set in
# the dispatching home's config, the dispatcher auto-assigns AND spawns the previously
# unassigned card in one tick (#27145) — the human gate would vanish with no code change
# and no alert. This script is hardening patch (a) from ADR 0001, made a REAL, tested
# guard rather than a prompt instruction: the eng-pipeline skill runs it before writing
# any board and STOPS if it exits non-zero.
#
# Exit: 0 = safe to build the pipeline. 3 = kanban.default_assignee is set (REFUSE).
#       Worker-CLI availability is checked as a WARNING only (a test/CI host often lacks
#       authed CLIs); it never blocks board creation.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

resolve_repo_python() {
  local path_py candidate cwd_root
  path_py="$(command -v python3 2>/dev/null || true)"
  case "$path_py" in
    /usr/bin/python3|/Library/Developer/CommandLineTools/usr/bin/python3|"") ;;
    *) printf '%s\n' "$path_py"; return 0 ;;
  esac
  cwd_root="$(git -C "${PWD:-.}" rev-parse --show-toplevel 2>/dev/null || true)"
  for candidate in "$cwd_root/.venv/bin/python3" "$cwd_root/.venv/bin/python" \
                   "$cwd_root/venv/bin/python3" "$cwd_root/venv/bin/python" \
                   "$REPO_ROOT/.venv/bin/python3" "$REPO_ROOT/.venv/bin/python" \
                   "$REPO_ROOT/venv/bin/python3" "$REPO_ROOT/venv/bin/python"; do
    [ -n "$candidate" ] && [ -x "$candidate" ] && { printf '%s\n' "$candidate"; return 0; }
  done
  if [ -n "${VIRTUAL_ENV:-}" ]; then
    for candidate in "$VIRTUAL_ENV/bin/python3" "$VIRTUAL_ENV/bin/python"; do
      [ -x "$candidate" ] && { printf '%s\n' "$candidate"; return 0; }
    done
  fi
  [ -n "$path_py" ] && printf '%s\n' "$path_py" || printf '%s\n' python3
}
PYTHON_BIN="$(resolve_repo_python)"

# Resolve kanban.default_assignee from the effective config (preferred: the real config
# loader, which honours HERMES_HOME; fallback: read the home's config.yaml directly).
# FAIL CLOSED: if NEITHER path can read the config, we cannot prove the gate is safe, so
# we refuse rather than silently reporting "OK". The probe prints "<status>\t<value>"
# where status is OK (config was actually read) or UNKNOWN (could not determine).
probe="$("$PYTHON_BIN" - <<'PY'
import os
loaded = False
val = ""
try:
    from hermes_cli.config import load_config
    cfg = load_config() or {}
    val = ((cfg.get("kanban") or {}).get("default_assignee") or "")
    loaded = True
except Exception:
    try:
        import yaml, pathlib
        home = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
        p = pathlib.Path(home) / "config.yaml"
        if p.exists():
            d = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            val = ((d.get("kanban") or {}).get("default_assignee") or "")
        loaded = True   # a missing config file is a valid "unset" reading
    except Exception:
        loaded = False
print(("OK" if loaded else "UNKNOWN") + "\t" + str(val).strip())
PY
)"
status="${probe%%$'\t'*}"
default_assignee="${probe#*$'\t'}"

if [ "$status" != "OK" ]; then
  echo "eng_preflight: REFUSE — could not read the config to check kanban.default_assignee" >&2
  echo "  (neither hermes_cli.config nor a PyYAML fallback was available). Failing CLOSED:" >&2
  echo "  the human deploy gate cannot be proven safe, so board creation is blocked." >&2
  exit 4
fi

if [ -n "$default_assignee" ]; then
  echo "eng_preflight: REFUSE — kanban.default_assignee is set to '${default_assignee}'." >&2
  echo "  The dispatcher would auto-assign and spawn a worker onto the unassigned" >&2
  echo "  deploy-approval card (#27145), destroying the human deploy gate." >&2
  echo "  Unset it before building an engineering pipeline:" >&2
  echo "    oc config set kanban.default_assignee ''" >&2
  exit 3
fi

# Non-blocking worker-CLI availability check (a warning, not a gate).
for cli in claude codex; do
  if ! command -v "$cli" >/dev/null 2>&1; then
    echo "eng_preflight: WARN — '$cli' not on PATH; the pipeline needs it to spawn that worker." >&2
  fi
done

echo "eng_preflight: OK — human deploy gate is safe (kanban.default_assignee unset)."
exit 0
