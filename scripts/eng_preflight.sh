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

# Resolve kanban.default_assignee from the effective config (preferred: the real config
# loader, which honours HERMES_HOME; fallback: read the home's config.yaml directly).
default_assignee="$(python3 - <<'PY'
import os, sys
val = ""
try:
    from hermes_cli.config import load_config
    cfg = load_config() or {}
    val = ((cfg.get("kanban") or {}).get("default_assignee") or "")
except Exception:
    try:
        import yaml, pathlib
        home = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
        p = pathlib.Path(home) / "config.yaml"
        if p.exists():
            d = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            val = ((d.get("kanban") or {}).get("default_assignee") or "")
    except Exception:
        val = ""
sys.stdout.write(str(val).strip())
PY
)"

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
