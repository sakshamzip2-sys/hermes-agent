# Cybersecurity Skills Integration — PROGRESS (max-effort spine)

## Verbatim request (never edit)
Integrate the Anthropic-Cybersecurity-Skills library
(https://github.com/mukul975/Anthropic-Cybersecurity-Skills) into THIS forked +
modified Hermes agent (OpenComputerV2) so the agent can discover and load all ~754
skills through its existing skill/tool-loading mechanism — without breaking my
modifications. Vendor the library self-contained, pin to a tagged release/commit.
Never delete or rewrite existing changes. Additive + toggleable. Use dynamic
workflows + the max-effort loop.

## Done when (verbatim done-criteria, never edit)
1. All skills are discoverable through my existing mechanism, zero load errors.
2. At least one realistic query selects a correct, relevant skill (e.g. "analyze a
   memory dump for credential theft" -> performing-memory-forensics-with-volatility3).
3. My prior modifications and the test/build still pass.
4. Output: files changed (with diffs), the pinned ref used, how to toggle the skill
   set on/off, and how to add/update skills later.

## Rubric (score each 0-5; pass = every applicable dim >=4, zero open Correctness/Security)
- Correctness — skills enumerate + load through the real v2 mechanism, proven by a check
- Completeness — all ~754 vendored, indexed, discoverable; toggle works both ways
- Robustness — malformed/duplicate frontmatter handled; no crash on bad SKILL.md
- Security — vendored content scanned (skill-security-scan); no exec of untrusted code at load
- Performance — progressive disclosure preserved (descriptions cheap, body on match)
- Simplicity — mirrors existing v2 pattern; thin adapter only if schema differs; no core bloat
- Tests — v2 existing suite still green + a new test proving discovery/routing

## Constraints from my fork (do not break)
- Branch: feat/compose-skills-profile-scoping-tooldisplay
- Uncommitted mods to preserve: agent/prompt_builder.py, gateway/session_context.py,
  tests/gateway/test_agent_profile_routing.py, plugins/swe_engine/, agent/swe_engine_provider.py,
  skills/software-development/{browser-testing-with-devtools,changelog-generator,
  code-review-and-quality,swe-full-cycle}/, several *_PROGRESS.md
- v2 idiom: capability at the edges (skills), NOT new core tools.

## Iteration log

### Iteration 1 — DISCOVER -> INTEGRATE -> VERIFY (in progress)
DISCOVER (5-agent workflow wzswq22z1 + direct ground-truth reads):
- Runtime read root = ~/.hermes/skills + skills.external_dirs (read LIVE on every
  _find_all_skills call; no sync/index needed). Repo skills/ is only a bundled seed.
- parse_frontmatter (CSafeLoader) tolerates all extra frontmatter keys; empty
  description self-heals from first body line. ADAPT = no-op for parsing.
- category derived from folder depth (>=3 parts -> parts[0]).
- Zero name collisions: 817 cyber + 54 reverse vs 657 live + 539 repo names.
- Hazards: .gitignore silent-drop (mitigated w/ negation), name shadowing (none),
  no catalog-parse test (added one), BOM in frontmatter (found 3, hardened parser).

DECISIONS:
- Vendor at top-level vendor/ (outside packaged skills/ -> no wheel bloat/docs-CI).
- Anthropic pack pinned v1.3.0 (101ca0bd) -> vendor/anthropic-cybersecurity-skills/cybersecurity/ (817).
- reverse-skill pinned v2.0.0 (8039fe42) -> vendor/reverse-skill/reverse-engineering/ (54).
- Toggle: skills.external_dirs (live config) + skill_bundles/cybersecurity.yml scope.
- Core hardening: parse_frontmatter strips leading BOM (one line + regression test).

VERIFY evidence so far (all PASS):
- Enumeration: _find_all_skills -> 1526 total; 817 cybersecurity + 54 reverse-engineering;
  0 duplicate names; 0 empty descriptions; volatility3 present; zero parse warnings.
- Routing: "analyze a memory dump for credential theft" -> conducting-memory-forensics-
  with-volatility / extracting-credentials-from-memory-dump (top-3). APK/JWT/AD queries
  all route to correct vendored skills.
- Tests: 10 new pass; 35 existing skill suites (profile-scope/compose/packaging) pass.
  (acp/* + tools/test_mcp_* collection errors are PRE-EXISTING, unrelated.)
- Prior mods preserved (only added BOM line to skill_utils.py). finance profile_templates
  changes at 18:08 are an UNRELATED concurrent process — NOT touched/claimed by this work.
- Security: discovery executes no code (scripts/ excluded; only SKILL.md read). Scanner
  HIGH findings are offensive-sec subject matter in .md docs, not host-targeting payloads.
- Live gateway kickstarted (PID 89695) to pick up external_dirs.

INTEGRATION VERDICT (independent 3-lens evaluator wffz4yxkk): ALL PASS. Every rubric
dimension >=4; correctness/completeness/tests independently re-verified (1526 total,
817+54, 0 dups, 0 parse errors, routing works, toggle both ways); security all-5
(discovery executes no code; findings are offensive-sec docs not host payloads); the 9
stray test failures PROVEN pre-existing (fail with external_dirs off). Out-of-band
"does it solve the problem" = yes. => max-effort DONE for the integration.
Anthropic scan complete (exit 2: 185 CRITICAL/2061 HIGH — offensive-sec subject matter
in .md docs + hacktool scripts/*.py; dormant at discovery; gate to a cyber profile).

### Iteration 2 — ARCHITECTURE COUNCIL (13 personas + arbiter, wkc40utzd)
Question (user): evaluate the "query a registry, don't carry a payload" skill-scaling thesis.
MEASURED: unscoped default system-prompt skill index = ~40,841 tokens (roughly doubled by
the 871 new skills). VERDICT: thesis is directionally right (~70%) but wrong on urgency+fix.
- v2 ALREADY HAS L1 (progressive disclosure), L3 (per-profile scope + bundles), L4 (delegate).
- The ONLY real gap is L2 (retrieval-gating). The 40K is a DEFAULT-OFF CONFIG choice, not an
  architecture gap (default profile declares no scope -> surfaces all). Caching already
  discounts it to ~0.30/MTok reads.
- DROP/defer: embedding rerank (premature, model-agnostic-rule violation, no labeled data);
  a new multi-label classifier (SOUL.md profile IS the label); splicing L2 into the system
  prompt (busts cache, core bloat). L4-for-cost is a net loss; keep L4 only for SECURITY isolation.
- Consensus #1 action: scope/isolate the cyber packs out of the DEFAULT agent (fixes ~98% of
  bloat + closes the prompt-injection blast-radius of advertising 153+ offensive executable
  skills to an agent with subagent_unrestricted_tools:true). Pure config/edge, no core code.
- compact_categories exists but is sourced ONLY from coding_context (no config knob yet).
GATED on user posture decision (lean-default vs generalist vs sub-agent isolation).

### Iteration 3 — ISOLATION (user chose "isolate behind a cyber profile") — DONE + verified
- Pulled both vendor packs OUT of GLOBAL ~/.hermes/config.yaml (external_dirs: []).
- Created `security` profile (oc profile create security); gave it its own config.yaml
  (clone of global + skills.external_dirs=[both packs], bundles=[cybersecurity, core],
  allow=[cybersecurity, reverse-engineering]) + a DFIR/pentest SOUL.md.
- Repo template profile_templates/security/ (SOUL.md + config.yaml) for reproducibility.
- VERIFIED isolation both ways:
  * DEFAULT home (~/.hermes): cybersecurity 0, reverse-engineering 0; total 1526->655.
    System-prompt skill index ~40,841 -> ~17,164 tokens; 0 offensive skill names in prompt.
  * SECURITY profile home: cybersecurity 817, reverse-engineering 54; index ~25,785 tokens;
    volatility3 present.
- Council "step 5" (_build_skills_manifest external_dirs gap) INVESTIGATED -> NOT a bug:
  external dirs are intentionally live-scanned (prompt_builder.py:1466-1473), LRU-cached
  with an external-dir-aware key. No core change made.
- 28 tests pass (vendored-pack + BOM + profile-scope); gateway kickstarted healthy.

### Iteration 4 — FINISH EVERYTHING (user mandate: nothing remains)
A 14-mindset adversarial hunt (workflow) produced an 18-item punch-list with 4
blockers. ALL crushed:
- [BLOCKER 1] Delegation: wired ~/.hermes/agent-profiles/security/ (config.yaml + SOUL)
  so a delegated/auto-routed security agent loads 817+54 (was 0).
- [BLOCKER 2] Safety gate: approvals.mode=smart + a permissions.ask list covering the
  core offensive binaries (nmap/sqlmap/metasploit/frida/hashcat/mimikatz/jadx/... — 34
  rules in the repo template; live homes inherit extra host-mgmt rules from the global
  config) + subagent_unrestricted_tools=false + deny reads of this host's own secrets,
  in BOTH security homes AND the repo template. Backs the SOUL promise.
- [BLOCKER 3] scripts/install_profiles.sh now substitutes the <REPO> placeholder ->
  fresh install loads 2/2 packs (was 0/2). Test: tests/test_security_profile_install.py.
- [BLOCKER 4] (commit) — see Iteration 5.
- [build] L2 skill-search: skills/skill-search/ (FTS5 bm25 over the real catalog incl.
  external_dirs; top-K; LIKE fallback; category filter). Verified the spec query returns
  memory-forensics/credential skills. In cybersecurity.yml scope.
- [build] requires_binaries readiness: skill_view now populates required_commands /
  missing_required_commands (was hardcoded []) via requires_binaries + legacy
  prerequisites.commands -> setup_needed. tools/skills_tool.py.
- [build] Offensive-verb router gate: skill-router requires_confirmation now trips for an
  offensive intent on an offensive-capable skill (_OFFENSIVE_VERBS + offensive flag/category).
- [build] Impression logging: tools.skill_usage.record_offered (batched single write) +
  one cache-miss hook in build_skills_system_prompt; offered_count denominator for analytics.
- Curated 'security' routing domain in gateway/agent_router.py (delegatable/auto-routable).
- Data integrity: BOM hardening now also cleans BOMs INSIDE the frontmatter block while
  PRESERVING body BOMs (detecting-indirect-prompt-injection ships a legit U+FEFF code
  example); over-length description (managing-third-party-vendor-risk) trimmed 1037->940.
- Docs: VENDOR.md update command fixed (.upstream filenames); provenance CI guard
  (tests/test_vendor_provenance.py) ties counts/tag/commit to the live tree.

NEW TESTS (45): test_vendored_cybersecurity_skills(8), test_skill_frontmatter_bom(9),
test_skill_requires_binaries(6), test_skill_search(6), test_skill_impression_logging(4),
test_security_profile_install(5), test_security_profile_isolation(4), test_vendor_provenance(3),
+ 4 offensive-gate cases in tests/tools/test_skill_router.py.

CORRECTED stale notes: the >1024 truncation is RESOLVED (now 940 chars); BOM concern
RESOLVED (frontmatter BOMs cleaned, body BOMs preserved); the L2/impression/binary-gating
items are BUILT, not deferred.

### Iteration 5 — COMMIT + final verification (see git log + final adversarial panel)
