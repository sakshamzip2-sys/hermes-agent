#!/usr/bin/env bash
# agent_monitor.sh — the AGENT FACTORY's monitor + incident-loopback mechanism.
#
# The factory's monitor card advertises post-approval tamper detection ("re-hash <slug>
# vs .factory-manifest.json"). This is the SCRIPT that makes it real, not prose: it
# re-computes the canonical hash of the source membrane and compares it to the hash a
# human approved (recorded in the install manifest). On DRIFT — the bytes changed after
# the human approved them — it opens an INCIDENT. Because installing an agent is privilege
# minting, a drift must ESCALATE TO A HUMAN (an unassigned incident card), never
# auto-remediate: only a human decides to re-approve the new bytes, revert, or revoke.
#
# It also confirms the agent is actually installed (both trees + manifest) and, with
# --smoke, that it still loads as a real agent.
#
# Usage:
#   agent_monitor.sh --slug <slug> --profile-dir <path/to/profile_templates/slug>
#       --home <HERMES_HOME> [--board <board>] [--open-incident] [--smoke]
# Exit: 0 = healthy. 90 = DRIFT (tamper). 91 = missing install. 92 = smoke regressed.
set -uo pipefail

SLUG=""
PROFILE_DIR=""
HOME_DIR="${HERMES_HOME:-$HOME/.hermes}"
BOARD="${HERMES_KANBAN_BOARD:-}"
OPEN_INCIDENT=0
SMOKE=0

while [ $# -gt 0 ]; do
  case "$1" in
    --slug) SLUG="${2:-}"; shift 2 ;;
    --profile-dir) PROFILE_DIR="${2:-}"; shift 2 ;;
    --home) HOME_DIR="${2:-}"; shift 2 ;;
    --board) BOARD="${2:-}"; shift 2 ;;
    --open-incident) OPEN_INCIDENT=1; shift ;;
    --smoke) SMOKE=1; shift ;;
    -h|--help) grep '^#' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "agent_monitor.sh: unknown arg: $1" >&2; exit 64 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
VERIFY="$SCRIPT_DIR/agent_factory_verify.sh"
[ -z "$SLUG" ] && { echo "agent_monitor.sh: --slug is required" >&2; exit 64; }

MANIFEST="$HOME_DIR/agents/.factory-manifest.json"

# --- 1. installed? ----------------------------------------------------------------
missing=""
[ -f "$HOME_DIR/profiles/$SLUG/SOUL.md" ] || missing="$missing profiles/$SLUG"
[ -f "$HOME_DIR/agent-profiles/$SLUG/SOUL.md" ] || missing="$missing agent-profiles/$SLUG"
[ -f "$HOME_DIR/agents/$SLUG.md" ] || missing="$missing agents/$SLUG.md"
if [ -n "$missing" ]; then
  echo "agent_monitor.sh: MISSING install artifacts for '$SLUG':$missing" >&2
  exit 91
fi

# --- 2. recorded (approved) hash --------------------------------------------------
APPROVED="$(python3 - "$MANIFEST" "$SLUG" <<'PY' 2>/dev/null || echo ""
import json, os, sys
mf, slug = sys.argv[1], sys.argv[2]
try:
    d = json.load(open(mf)) if os.path.isfile(mf) else {}
    print((d.get(slug) or {}).get("content_hash", "") if isinstance(d, dict) else "")
except Exception:
    print("")
PY
)"
if [ -z "$APPROVED" ]; then
  echo "agent_monitor.sh: no recorded hash for '$SLUG' in the manifest — cannot verify integrity" >&2
  exit 91
fi

# --- 3. re-hash the SOURCE membrane + compare -------------------------------------
if [ -z "$PROFILE_DIR" ] || [ ! -d "$PROFILE_DIR" ]; then
  echo "agent_monitor.sh: --profile-dir (the source membrane) is required to check drift" >&2
  exit 64
fi
CURRENT="$(bash "$VERIFY" --hash --profile-dir "$PROFILE_DIR" 2>/dev/null)"

if [ "$CURRENT" != "$APPROVED" ]; then
  echo "agent_monitor.sh: DRIFT DETECTED for '$SLUG'" >&2
  echo "  approved(human): $APPROVED" >&2
  echo "  current(source): $CURRENT" >&2
  echo "  The membrane bytes changed AFTER the human approved them (tamper or unreviewed edit)." >&2
  if [ "$OPEN_INCIDENT" -eq 1 ] && [ -n "$BOARD" ]; then
    # Escalate to a human: an UNASSIGNED incident card (the dispatcher cannot spawn onto
    # it; a human triages). A privilege-minting drift must never auto-remediate.
    INC=$(oc kanban --board "$BOARD" create "INCIDENT (agent-mint drift): $SLUG hash changed post-approval" \
      --body "Unassigned on purpose — a HUMAN triages. Agent '$SLUG' source membrane no longer hashes to the approved hash. approved=$APPROVED current=$CURRENT. Decide: re-review + FRESH AGENT-MINT approval for the new bytes (agent_install.sh --update), revert the source, or agent_install.sh --revoke. Do NOT auto-install." \
      --json 2>/dev/null | python3 -c "import sys,json;print(json.load(sys.stdin).get('id',''))" 2>/dev/null)
    echo "agent_monitor.sh: opened incident card $INC (unassigned, human-triage)" >&2
    echo "INCIDENT: OPENED slug=$SLUG card=$INC" >&2
  fi
  exit 90
fi
echo "agent_monitor.sh: integrity OK — '$SLUG' source hashes to the approved hash ($APPROVED)."

# --- 4. optional smoke: does it still load as a real agent? -----------------------
if [ "$SMOKE" -eq 1 ]; then
  if bash "$VERIFY" --smoke --profile-dir "$PROFILE_DIR" >/dev/null 2>&1; then
    echo "agent_monitor.sh: smoke OK — '$SLUG' still loads as a real agent."
  else
    echo "agent_monitor.sh: SMOKE REGRESSED for '$SLUG' — installed but no longer loads cleanly." >&2
    exit 92
  fi
fi

echo "MONITOR: OK slug=$SLUG hash=$APPROVED"
exit 0
