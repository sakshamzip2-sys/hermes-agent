#!/usr/bin/env bash
# agent_factory_emit.sh — the AGENT FACTORY's deterministic membrane assembler.
#
# This is the eng-build stage's canonical command when the pipeline is manufacturing an
# agent. It is DETERMINISTIC template+splice: every byte is either copied from the golden
# pack (config fragments, verbatim SOUL boilerplate, memory/credentials templates) or is
# the ONE LLM-authored input, the persona file. Quarantining the model-authored bytes to
# a single named file is what makes the security review tractable — the reviewer reads
# persona.md, not a machine-assembled config. There is no LLM in this script.
#
# Usage:
#   agent_factory_emit.sh --slug <slug> --risk-class <class> --persona-file <path>
#       [--category <cat>] [--domain <one-line>] [--out <profile_templates_root>]
#       [--golden <dir>]
# Risk class: readonly | readonly-connectors | side-effecting | messaging
# Emits: <out>/<slug>/ (config.yaml, SOUL.md, memories/MEMORY.md, CREDENTIALS.md,
#        skills/<category>/<slug>-intro/SKILL.md, ATTRIBUTION.md)
set -euo pipefail

SLUG=""
RISK="readonly"
PERSONA=""
CATEGORY=""
DOMAIN=""
OUT=""
GOLDEN=""

while [ $# -gt 0 ]; do
  case "$1" in
    --slug) SLUG="${2:-}"; shift 2 ;;
    --risk-class) RISK="${2:-}"; shift 2 ;;
    --persona-file) PERSONA="${2:-}"; shift 2 ;;
    --category) CATEGORY="${2:-}"; shift 2 ;;
    --domain) DOMAIN="${2:-}"; shift 2 ;;
    --out) OUT="${2:-}"; shift 2 ;;
    --golden) GOLDEN="${2:-}"; shift 2 ;;
    -h|--help) grep '^#' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "agent_factory_emit.sh: unknown arg: $1" >&2; exit 64 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
[ -z "$GOLDEN" ] && GOLDEN="$SCRIPT_DIR/agent_factory_golden"
[ -z "$OUT" ] && OUT="$(cd "$SCRIPT_DIR/.." && pwd)/profile_templates"
[ -z "$CATEGORY" ] && CATEGORY="$SLUG"
[ -z "$DOMAIN" ] && DOMAIN="the $SLUG agent's primary workflow"

if [ -z "$SLUG" ] || [ -z "$PERSONA" ]; then
  echo "agent_factory_emit.sh: --slug and --persona-file are required" >&2; exit 64
fi
# Validate slug + category BEFORE any filesystem write or sed substitution — a slug with
# a slash, '..', or a shell metacharacter would otherwise write outside the target or
# corrupt the sed. Same grammar the lint enforces (^[a-z0-9][a-z0-9-]{0,63}$).
for name_kind in "slug:$SLUG" "category:$CATEGORY"; do
  kind="${name_kind%%:*}"; val="${name_kind#*:}"
  case "$val" in
    *[!a-z0-9-]*|"") echo "agent_factory_emit.sh: invalid $kind '$val' (lowercase alnum + hyphen only)" >&2; exit 64 ;;
    -*)              echo "agent_factory_emit.sh: $kind '$val' may not start with a hyphen" >&2; exit 64 ;;
  esac
  if [ "${#val}" -gt 64 ]; then echo "agent_factory_emit.sh: $kind too long (>64)" >&2; exit 64; fi
done
if [ ! -f "$PERSONA" ]; then
  echo "agent_factory_emit.sh: persona file not found: $PERSONA" >&2; exit 64
fi
case "$RISK" in
  readonly|readonly-connectors|side-effecting|messaging) : ;;
  *) echo "agent_factory_emit.sh: unknown --risk-class '$RISK'" >&2; exit 64 ;;
esac

DEST="$OUT/$SLUG"
if [ -e "$DEST" ]; then
  echo "agent_factory_emit.sh: $DEST already exists — refusing to overwrite (use --revoke first)" >&2
  exit 65
fi
mkdir -p "$DEST/memories" "$DEST/skills/$CATEGORY/$SLUG-intro"

# --- config.yaml = base + risk fragment(s), __CATEGORY__ substituted --------------
{
  sed "s/__CATEGORY__/$CATEGORY/g" "$GOLDEN/config-fragments/base.yaml"
  case "$RISK" in
    readonly)            cat "$GOLDEN/config-fragments/readonly.yaml" ;;
    readonly-connectors) cat "$GOLDEN/config-fragments/readonly.yaml" ;;
    side-effecting)      cat "$GOLDEN/config-fragments/side-effecting.yaml" ;;
    messaging)           cat "$GOLDEN/config-fragments/side-effecting.yaml"
                         cat "$GOLDEN/config-fragments/messaging.yaml" ;;
  esac
  # Factory provenance: record the risk class MACHINE-READABLY so agent_install.sh
  # filters injectable credentials to exactly THIS class's factory-keys.yaml allow-set
  # (never the union). The lint gate verifies this field is present + valid.
  printf '\n# Factory provenance (read by agent_install.sh for per-class credential filtering).\n'
  printf 'factory:\n  risk_class: %s\n' "$RISK"
} > "$DEST/config.yaml"

# --- SOUL.md = persona (LLM) + verbatim golden boilerplate ------------------------
{
  cat "$PERSONA"
  printf '\n\n'
  cat "$GOLDEN/using-your-skills.md"
  printf '\n'
  cat "$GOLDEN/self-evolution-loop.md"
} > "$DEST/SOUL.md"

# --- memories/MEMORY.md -----------------------------------------------------------
sed "s/__SLUG__/$SLUG/g" "$GOLDEN/memory-template.md" > "$DEST/memories/MEMORY.md"

# --- CREDENTIALS.md ---------------------------------------------------------------
sed -e "s/__SLUG__/$SLUG/g" -e "s/__RISK_CLASS__/$RISK/g" \
    "$GOLDEN/credentials-template.md" > "$DEST/CREDENTIALS.md"

# --- starter domain skill (makes allow:[category] resolve >=1 skill) --------------
cat > "$DEST/skills/$CATEGORY/$SLUG-intro/SKILL.md" <<SKILL
---
name: $SLUG-intro
description: "Primary workflow entry for the $SLUG agent: $DOMAIN. Use when a request matches this agent's core domain and no more specific bundled skill applies."
version: 1.0.0
author: OpenComputer Agent Factory
license: MIT
platforms: [linux, macos, windows]
metadata:
  opencomputer:
    tags: [$CATEGORY, Factory]
---

# $SLUG-intro — primary domain workflow

This is the seed skill the agent factory installs so the '$CATEGORY' skill category
resolves at least one skill. Replace/extend it with the agent's real domain workflows as
they are added (the Self-Evolution Loop in SOUL.md governs how). It documents: $DOMAIN.

## Steps
1. Confirm the request is in this agent's domain; if not, defer to a better-matched skill
   via compose-skills, or answer directly.
2. Do the domain work to a careful-practitioner standard, surfacing assumptions.
3. Stage any state-changing or outbound action behind the agent's approval gate.
SKILL

# --- ATTRIBUTION.md (we created a skills dir) -------------------------------------
cat > "$DEST/ATTRIBUTION.md" <<ATTR
# Attribution — $SLUG

| Skill | Origin | License |
|-------|--------|---------|
| $SLUG-intro | Original (OpenComputer Agent Factory) | MIT |

Add a row for every ported skill with its upstream source and license before install.
ATTR

echo "agent_factory_emit.sh: emitted membrane -> $DEST (risk=$RISK category=$CATEGORY)"
echo "EMIT: OK slug=$SLUG dir=$DEST"
