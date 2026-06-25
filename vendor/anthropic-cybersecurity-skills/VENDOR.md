# Vendored: Anthropic-Cybersecurity-Skills

Self-contained, version-pinned copy of a third-party agentskills.io skill pack,
surfaced through OpenComputerV2's existing skill loader via `skills.external_dirs`.

## Provenance (pinned — do not track a moving main)
- Upstream:   https://github.com/mukul975/Anthropic-Cybersecurity-Skills
- Pinned ref: tag **v1.3.0**
- Commit:     `101ca0bd887a295e39cc20a100efa571937ca969`
- License:    Apache-2.0 (see ./LICENSE)
- Vendored:   2026-06-24
- Skills:     817 SKILL.md (1:1 with skill folders)

## Layout (and the one transform applied)
Upstream ships its skills flat under `skills/<skill>/SKILL.md`. v2 derives a
skill's category from folder depth (`<root>/<category>/<skill>/SKILL.md`), so the
**only** change from upstream is that the upstream `skills/` directory is vendored
here as `cybersecurity/` — every `SKILL.md` and its `references/`, `scripts/`,
`assets/`, `LICENSE` are byte-identical to the pinned ref.

```
cybersecurity/<skill>/SKILL.md   -> category: cybersecurity   (817 skills)
index.upstream.json              -> upstream prebuilt index (reference only; v2 walks live)
mappings/                        -> upstream framework maps (MITRE ATT&CK / NIST CSF / D3FEND ...)
LICENSE, README.upstream.md      -> provenance
```

Frontmatter carries the agentskills.io core (`name`, `description`, `tags`,
`domain`) plus extras (`subdomain`, `version`, `author`, `license`, `nist_csf`,
`mitre_attack`, ...). v2's `parse_frontmatter` (YAML CSafeLoader) reads `name` +
`description` (+ `tags`/platform gates) and ignores the rest — no per-file rewrite
needed. Skills whose upstream `description` is an empty `>-` scalar self-heal at
load time (v2 falls back to the first body line).

## How it is wired (ISOLATED to the `security` profile, NOT global)
This pack is mounted ONLY in the dedicated `security` profile so the default agent
stays lean and 150+ executable offensive skills are not advertised in-context to a
general agent. The mount is one entry in the PROFILE's config, not the global one:
```yaml
# ~/.hermes/profiles/security/config.yaml
skills:
  external_dirs:
    - /ABS/PATH/TO/OpenComputerV2/vendor/anthropic-cybersecurity-skills
  bundles: [cybersecurity, core]
  allow:   [cybersecurity, reverse-engineering]
```
- ON for the security profile = entry present; the GLOBAL `~/.hermes/config.yaml`
  keeps `external_dirs: []` so the default agent never sees these skills.
- Use it: `oc profile create security` (once), then `security chat` / delegate to it.
  Repo template: `profile_templates/security/`.
- After editing a profile config, restart the gateway
  (`launchctl kickstart -k gui/$(id -u)/ai.opencomputer.gateway`) or a fresh
  `HERMES_HOME=~/.hermes/profiles/security hermes` process sees it immediately
  (live filesystem walk; no sync/index step).
- Per-profile scoping: `skill_bundles/cybersecurity.yml` (`categories: [cybersecurity, reverse-engineering]`).
- Surgical disable of one skill: add its name to `skills.disabled`.
- To instead expose globally (NOT recommended): put the path in the global
  `skills.external_dirs` — every agent then carries the full index.

## Update to a newer release
```bash
git clone https://github.com/mukul975/Anthropic-Cybersecurity-Skills.git /tmp/acs
cd /tmp/acs && git checkout <new-tag>          # e.g. v1.4.0
DEST=<repo>/vendor/anthropic-cybersecurity-skills
rm -rf "$DEST/cybersecurity"
cp -R skills "$DEST/cybersecurity"
# Refresh provenance, renaming to the vendored ``.upstream`` filenames:
cp LICENSE "$DEST/LICENSE"
cp README.md "$DEST/README.upstream.md"
cp index.json "$DEST/index.upstream.json"          # its total_skills/generated_at change on a bump
# update this file's pinned tag + commit + skill count, then:
python -m pytest tests/test_vendored_cybersecurity_skills.py tests/test_vendor_provenance.py -q
```
Run `python skills/skill-security-scan/scan.py vendor/anthropic-cybersecurity-skills/cybersecurity`
(install NVIDIA SkillSpector first) before enabling a new release.
