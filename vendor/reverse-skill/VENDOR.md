# Vendored: reverse-skill

Self-contained, version-pinned copy of a third-party reverse-engineering / CTF
skill suite, surfaced through OpenComputerV2's skill loader via `skills.external_dirs`.
Treated as part of the cybersecurity skill set.

## Provenance (pinned)
- Upstream:   https://github.com/zhaoxuya520/reverse-skill
- Pinned ref: tag **v2.0.0**
- Commit:     `8039fe42c59fe41a9c391a9c4135b3b53b1a89ef`
- License:    see ./LICENSE
- Vendored:   2026-06-24
- Skills:     54 discoverable SKILL.md (13 reverse-engineering + 41 CTF-sandbox)

## Layout (and the transforms applied)
Upstream mixes skills with non-skill assets (an MCP server `burp-mcp-full/`, a
`kali/` toolchain, `scripts/`, `docs/`, `reports/`). Only the SKILL.md-bearing
module folders are vendored, flattened under a single `reverse-engineering/`
category so v2 derives one clean category token:

```
reverse-engineering/<module>/SKILL.md   -> category: reverse-engineering   (54 skills)
   from upstream skills/*                 (apk-reverse, ida-reverse, js-reverse, radare2,
                                           pentest-tools[/src-hunter], attack-chain, ...)
   from upstream CTF-Sandbox-Orchestrator/*  (ctf-sandbox-orchestrator + 40 competition-* skills)
ROUTING.upstream.md, ARCHITECTURE.upstream.md, README.upstream.md, LICENSE  -> provenance
```

Transforms (all documented, none alter a skill's semantic body):
1. **Flatten**: the upstream `skills/` and `CTF-Sandbox-Orchestrator/` module
   dirs are copied into one `reverse-engineering/` dir. Parent-dir names are
   globally unique, so nothing collides. Cross-skill references use `$name`
   tokens (e.g. `$ctf-sandbox-orchestrator`), which v2 resolves by name — the
   flatten preserves them.
2. **Dropped** the bare `skills/SKILL.md` (a human-facing Chinese table-of-contents
   with no YAML frontmatter, not an agent skill). Kept verbatim as
   `ROUTING.upstream.md` for reference.
3. **Injected** minimal frontmatter (`name` + `description`) into
   `reverse-engineering/attack-chain/SKILL.md`, which upstream shipped with no
   frontmatter. The original body is unchanged.

Three skills (`browser-automation`, `js-reverse`, `docs-generator`) ship with a
UTF-8 BOM before `---`; they load correctly because `agent.skill_utils.parse_frontmatter`
strips a leading BOM (hardened as part of this integration; see
`tests/test_skill_frontmatter_bom.py`). Many skills default to replying in
Simplified Chinese unless English is requested.

## How it is wired (ISOLATED to the `security` profile, NOT global)
Same mechanism as the Anthropic pack — mounted ONLY in the `security` profile's
config, not the global one, so the default agent stays lean:
```yaml
# ~/.hermes/profiles/security/config.yaml
skills:
  external_dirs:
    - /ABS/PATH/TO/OpenComputerV2/vendor/reverse-skill
  bundles: [cybersecurity, core]
  allow:   [cybersecurity, reverse-engineering]
```
The GLOBAL `~/.hermes/config.yaml` keeps `external_dirs: []`. Repo template:
`profile_templates/security/`. Restart the gateway after editing a profile config.

## Update to a newer release
```bash
git clone https://github.com/zhaoxuya520/reverse-skill.git /tmp/rs
cd /tmp/rs && git checkout <new-tag>
# re-run the vendoring transform (flatten skills/ + CTF-Sandbox-Orchestrator/ into
# reverse-engineering/, drop the bare skills/SKILL.md TOC, inject frontmatter into
# any frontmatter-less SKILL.md), then:
python -m pytest tests/test_vendored_cybersecurity_skills.py -q
```
