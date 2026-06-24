#!/usr/bin/env bash
# Reproducible proof for "a skill to call other skills, for all specialized agents".
# Run from the OpenComputerV2 repo root:  bash verify-skill-to-call-skills.sh
set -u
cd "$(dirname "$0")"
green() { printf '\033[32m%s\033[0m\n' "$1"; }
red()   { printf '\033[31m%s\033[0m\n' "$1"; }

echo "=== 1. Deliverable test suites (compose-skills, persona/gateway, display, skill_run scope) ==="
uv run python -m pytest \
  tests/test_compose_skills.py \
  tests/test_persona_bindings.py tests/test_agent_command.py \
  tests/test_persona_runtime.py tests/test_persona_integration.py \
  tests/gateway/test_display_config.py tests/gateway/test_per_platform_streaming_defaults.py \
  tests/tools/test_skill_run_tool.py tests/tools/test_skills_tool.py tests/tools/test_skill_router.py \
  tests/agent/test_skill_bundles.py tests/hermes_cli/test_bundles.py \
  -q -p no:cacheprovider || { red "TESTS FAILED"; exit 1; }

echo ""
echo "=== 2. compose-skills visible in every shipped profile (real resolver) ==="
uv run python -c "
import yaml; from pathlib import Path
from agent.skill_utils import resolve_profile_skill_scope, skill_in_profile_scope
ok=True
for p in ['atlas','coder','deep-research','finance','knowledge-work','ledger','legal','sage']:
    cfg=yaml.safe_load((Path('profile_templates')/p/'config.yaml').read_text())
    s=resolve_profile_skill_scope(config=cfg)
    v=skill_in_profile_scope(s,'','compose-skills','compose-skills'); ok=ok and v
    print(f'  {p:16} visible={v}')
raise SystemExit(0 if ok else 1)
" || { red "VISIBILITY FAILED"; exit 1; }

echo ""
echo "=== 3. All 8 profiles bindable on the gateway ==="
uv run python -c "
from gateway.persona_bindings import list_known_agents, agent_exists
a=list_known_agents(); exp={'atlas','coder','deep-research','finance','knowledge-work','ledger','legal','sage'}
print('  known:', a)
raise SystemExit(0 if exp<=set(a) and all(agent_exists(x) for x in exp) else 1)
" || { red "GATEWAY BIND FAILED"; exit 1; }

echo ""
echo "=== 4. Tool-call display OFF on every messaging channel, ON for CLI + web UI ==="
uv run python -c "
import yaml
from gateway.display_config import resolve_display_setting
cfg=yaml.safe_load(open('$HOME/.hermes/config.yaml'))
msg=['telegram','whatsapp','whatsapp_cloud','discord','slack','signal','mattermost','matrix','feishu','bluebubbles','weixin','wecom','dingtalk','sms','email','webhook','homeassistant']
bad=[p for p in msg if resolve_display_setting(cfg,p,'tool_progress','all')!='off']
keep=[(p,resolve_display_setting(cfg,p,'tool_progress','all')) for p in ['cli','api_server']]
print('  messaging still showing tools:', bad or 'NONE')
print('  kept on:', keep)
raise SystemExit(0 if not bad and all(v=='all' for _,v in keep) else 1)
" || { red "DISPLAY FAILED"; exit 1; }

echo ""
echo "=== 5. Each profile is SCOPED + specialized (unique set), reads LIVE agent-profiles config ==="
uv run python -c "
import yaml; from pathlib import Path
from agent.skill_utils import resolve_profile_skill_scope
HOME=Path.home()/'.hermes'
def cfg(slug):
    if slug=='coder': return yaml.safe_load(Path('profile_templates/coder/config.yaml').read_text())
    p=HOME/'agent-profiles'/slug/'config.yaml'
    return yaml.safe_load(p.read_text()) if p.exists() else {}
ok=True
for p in ['atlas','coder','deep-research','finance','knowledge-work','ledger','legal','sage']:
    s=resolve_profile_skill_scope(config=cfg(p))
    scoped = s is not None; comp = bool(s) and 'compose-skills' in s
    print(f'  {p:15} scoped={scoped} compose-skills={comp}')
    ok = ok and scoped and comp
# uniqueness: verticals do not see each other
fs=resolve_profile_skill_scope(config=cfg('finance')); ls=resolve_profile_skill_scope(config=cfg('legal'))
uniq = ('finance' in fs and 'legal' not in fs) and ('legal' in ls and 'finance' not in ls)
print('  uniqueness (finance!=legal scopes):', uniq)
raise SystemExit(0 if ok and uniq else 1)
" || { red "PER-PROFILE SCOPING FAILED"; exit 1; }

echo ""
echo "=== 6. FUTURE-PROOF: a NEW scoped profile that never lists compose-skills still gets it ==="
uv run python -c "
from agent.skill_utils import resolve_profile_skill_scope
s=resolve_profile_skill_scope(config={'skills':{'allow':['some-new-vertical']}})
print('  new scoped profile auto-includes compose-skills:', s is not None and 'compose-skills' in s)
print('  new unscoped profile sees everything (None):', resolve_profile_skill_scope(config={}) is None)
raise SystemExit(0 if (s and 'compose-skills' in s) else 1)
" || { red "FUTURE-PROOF FAILED"; exit 1; }

echo ""
green "ALL CHECKS PASSED"
