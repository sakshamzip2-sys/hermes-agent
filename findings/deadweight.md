# Deadweight Inventory — OpenComputerV2 backend

READ-ONLY report. **Every finding is `gated=true`**: deletion/removal requires human approval. Nothing implemented here.

Scope note: build/, vendor/, node_modules/, web/, website/, docs/, locales/, assets/ excluded. `build/lib` is a stale tree copy and was never cited. Verified `git ls-files | grep -E "^build/|egg-info|\.pyc$"` returns **0** — no compiled/build artifacts are tracked, and `hermes_agent.egg-info/` (272K on disk) is untracked. Those questions come back clean.

---

## DW-1 — Tracked root session artifacts (PROGRESS/ROADMAP/verify/finish scripts)
**Files:** repo root — `PROGRESS.md`, `CYBERSEC_SKILLS_INTEGRATION_PROGRESS.md`, `OC_DEFAULTS_AND_BRANDING_PROGRESS.md`, `SKILL_TO_CALL_SKILLS_PROGRESS.md`, `SPECIALIZED_AGENTS_ON_CHANNELS_PROGRESS.md`, `WEBUI_DASHBOARD_PROGRESS.md`, `CLAUDE_TAG_ADOPTION_ROADMAP.md`, `SLACK_DEEP_INVESTIGATION.md`, `AUDIT_LOG.md`, `hermes-already-has-routines.md`, `verify-delegation-loop.sh`, `verify-skill-to-call-skills.sh`, `verify-slack-routing.sh`, `finish-slack-live.sh`, `deploy-coding-profile-to-vm.sh`, `setup-hermes.sh`

**Evidence** (`git ls-files` — all tracked):
```
CYBERSEC_SKILLS_INTEGRATION_PROGRESS.md
PROGRESS.md
SLACK_DEEP_INVESTIGATION.md
verify-delegation-loop.sh
finish-slack-live.sh
deploy-coding-profile-to-vm.sh
...
--- total size of tracked root one-offs --- 96K total
```
The workspace root CLAUDE.md explicitly classifies "loose `*.png`, `PROGRESS*.md`, and one-off `*.md`/`*.sh` files at this root" as "session artifacts, not projects."

**Mechanism:** ~96 KB of one-off session logs and ad-hoc shell scripts tracked in git. No import/runtime cost, but they inflate clone size, pollute the repo root, and (the `verify-*.sh`/`deploy-*.sh`/`setup-hermes.sh`) present stale, potentially misleading operational scripts to anyone landing in the tree.
**Impact:** low (metric: ~96 KB repo, 16 files removed; cleaner root). **Risk:** low (docs/scripts, no code imports them). **Effort:** trivial.
**Fix sketch:** `git rm` the 16 listed root artifacts; if any (e.g. `setup-hermes.sh`) is still operationally referenced, move it under `scripts/`. Verify nothing in CI/Makefile references them first.
**gated:** true

---

## DW-2 — Tracked `.skills-archive/` (explicit archive dir)
**Files:** `.skills-archive/` — 18 tracked files, 224 KB (e.g. `.skills-archive/security/godmode/scripts/{auto_jailbreak,godmode_race,load_godmode,parseltongue}.py`, `.skills-archive/mlops/obliteratus/...`).

**Evidence:**
```
$ git ls-files | grep -c "^\.skills-archive/"   -> 18
$ du -sh .skills-archive                          -> 224K
.skills-archive/README.md
.skills-archive/security/godmode/scripts/auto_jailbreak.py
.skills-archive/mlops/obliteratus/SKILL.md
...
```
The leading-dot name + `README.md` indicate a deliberately parked archive, not a live skill dir (live skills live under `skills/`, which the loader scans).

**Mechanism:** 224 KB of archived/retired skill content (jailbreak/abliteration scripts) tracked in the repo. Not loaded at runtime (not under `skills/`, not in a bundle), so pure repo weight; also a questionable-content surface (jailbreak templates) shipping in clones.
**Impact:** low (metric: 224 KB, 18 files). **Risk:** low (confirm no bundle/manifest references `.skills-archive` before removal). **Effort:** trivial.
**Fix sketch:** grep bundles/manifests for `skills-archive`; if none, `git rm -r .skills-archive/`. It stays in history if ever needed.
**gated:** true

---

## DW-3 — RL/eval batch tooling shipped in every wheel (off the prod agent path)
**Files:** `batch_runner.py` (1321 LOC), `trajectory_compressor.py` (1574 LOC), `toolset_distributions.py` (358 LOC) — all listed in `pyproject.toml:323` `py-modules` (⇒ ship in the wheel on every install). Plus `mini_swe_runner.py` (732 LOC, root, tracked, sdist/repo only).

**Evidence:**
```
pyproject.toml:323 py-modules = [... "batch_runner", "trajectory_compressor", "toolset_distributions", ...]
# import cross-reference (prod tree, excl tests/vendor/archive):
batch_runner   -> imported by 0 files   (invoked only as `python batch_runner.py ...`)
toolset_distributions -> imported by 1   trajectory_compressor -> imported by 1
$ wc -l batch_runner.py trajectory_compressor.py toolset_distributions.py -> 3253 total
```
`batch_runner.py` is a standalone RL dataset CLI (`python batch_runner.py --dataset_file=...`); `mini_swe_runner.py` header: "compatible with batch_runner.py and trajectory_compressor.py." None are on the gateway/agent request path. The only runtime touch is `tools/delegate_tool.py:3092` defining a local `_batch_runner` closure (unrelated to the module).

**Mechanism:** ~3.25 K LOC of RL/eval tooling ships in the customer wheel. It is *not imported at boot* (so no steady-state RSS on the 1 GB VMs), but it inflates wheel/install disk footprint and is dead maintenance surface for a product-agent deployment. Cost is install size + confusion, not hot-path latency.
**Impact:** low-med (metric: ~3.25 K LOC / wheel disk; 0 boot-import cost confirmed). **Risk:** med — these ARE used for offline RL/eval workflows; removing from the *product wheel* must not break the RL repo's own use. **Effort:** low (drop from `py-modules`) to med (relocate to an `rl/` extra).
**Fix sketch:** move the three RL modules out of `[tool.setuptools] py-modules` into an optional `[project.optional-dependencies] rl` install target (or a separate package), so the default customer wheel omits them. Keep them importable for RL users via the extra. `test_packaging_metadata.py` may assert py-modules contents — check before editing.
**gated:** true

---

## DW-4 — Three HTTP client stacks as hard core dependencies
**Files:** `pyproject.toml` core `dependencies`: `httpx[socks]==0.28.1`, `aiohttp==3.13.4`, `requests==2.33.0`.

**Evidence** (prod tree import counts, excl tests/vendor/archive):
```
httpx    -> 76 files
aiohttp  -> 32 files
requests -> 27 files    (sync; e.g. agent/model_metadata.py, agent/models_dev.py, hermes_cli/dingtalk_auth.py)
# measured import cost (.venv/bin/python -X importtime):
requests cumulative_us=98466   httpx cumulative_us=134580   aiohttp cumulative_us=202085
```
`httpx` already provides both sync and async clients, so `requests` is the redundant stack — a third HTTP library whose entire surface (sync GET/POST) `httpx` covers.

**Mechanism:** every install carries three independent HTTP stacks (httpx + aiohttp + requests, plus their transitive certs/urllib3/etc). `requests` alone is ~98 ms to import and adds RSS wherever it loads (27 files, several module-level). On the RAM-constrained prod VMs (~1 GB free) this is avoidable resident weight and a redundant dependency to patch/audit.
**Impact:** med (metric: 1 fewer HTTP dependency; ~98 ms import + RSS where `requests` loads). **Risk:** high — 27 call sites, blocking-vs-async semantics differ; a wrong swap could break sync callers or event-loop behavior (overlaps blocking-async sibling's concern). **Effort:** high.
**Fix sketch:** migrate the 27 `requests` call sites to `httpx.Client` (sync) / existing async clients, then drop `requests` from core deps. Do it incrementally, module by module, behind tests. (Consolidating aiohttp→httpx is a larger, separate effort.)
**gated:** true

---

## DW-5 — Model catalog hardcoded/duplicated across 3+ backend files (drift liability)
**Files:** `gateway/platforms/api_server.py:7233` `_DEFAULT_AVAIL_MODELS`, `hermes_cli/models.py:175` `_PROVIDER_MODELS`, `hermes_cli/setup.py:73` `_DEFAULT_PROVIDER_MODELS` (and a 4th copy in the frontend `useOcModelStore.ts OC_MODELS`, out of scope here).

**Evidence:**
```
api_server.py:7233  _DEFAULT_AVAIL_MODELS = ( "claude-fable-5","claude-opus-4-8",... "gpt-5.5","gpt-5.4",... )
models.py:175       _PROVIDER_MODELS = { "nous": ["anthropic/claude-opus-4.8", "openai/gpt-5.5", "google/gemini-3-pro-preview", ...], ... }
setup.py:73         _DEFAULT_PROVIDER_MODELS = { "copilot": ["gpt-5.4","claude-opus-4.6",...], "gemini": [...], ... }
```
The same model universe (Anthropic + OpenAI + Google + xAI …) is hand-maintained as separate literals, in *different id formats* (`claude-opus-4-8` vs `anthropic/claude-opus-4.8` vs `claude-opus-4.6`), which already shows drift (opus-4-8 in the picker vs opus-4.6 in copilot/setup).

**Mechanism:** duplicated source-of-truth. Adding/retiring a model requires editing N literals in N formats; they drift, producing picker-vs-setup mismatches (the exact class of bug the MEMORY notes chase across `_DEFAULT_AVAIL_MODELS` / `_PROVIDER_MODELS` / `OC_MODELS`). This is a maintenance/correctness liability distinct from the api-hotpath sibling's per-request recompute angle.
**Impact:** low-med (metric: 3+ literals collapse to 1; eliminates drift). **Risk:** med — each list feeds a different consumer (live-probe picker vs provider setup vs copilot); a naive merge changes what each surface offers (public-facing behavior). **Effort:** med.
**Fix sketch:** define one canonical catalog module (id + provider + which surfaces it belongs to) and derive each of the three literals from it via a small projection/format helper. Guard with the existing `test_packaging_metadata`/model tests. Because it can alter what the picker/setup expose, treat as an API-surface change.
**gated:** true

---

## DW-6 — Root translation docs (repo-only bloat)
**Files:** `README.es.md`, `README.ur-pk.md`, `README.zh-CN.md`, `CONTRIBUTING.es.md`, `SECURITY.es.md` — 108 KB total, tracked at root.

**Evidence:**
```
$ git ls-files | grep -E "\.(es|ur-pk|zh-CN)\.md$"
CONTRIBUTING.es.md  README.es.md  README.ur-pk.md  README.zh-CN.md  SECURITY.es.md
$ du -ch <those> | tail -1  -> 108K total
```
**Mechanism:** 108 KB of upstream-inherited translated docs at the repo root. No runtime/import cost; pure clone weight and root clutter. (Listed for completeness; lowest priority — and arguably wanted upstream for community reach, so removal is a product call.)
**Impact:** low (metric: ~108 KB). **Risk:** low. **Effort:** trivial.
**Fix sketch:** if the product fork does not maintain translations, `git rm` them or relocate under `docs/i18n/`. Purely a curation decision.
**gated:** true

---

## Checked and cleared (not deadweight)
- **`ruamel.yaml`** (vs `pyyaml`, both core deps): looked like a redundant YAML lib, but it is **lazily imported inside functions** (`utils.py:274`, `hermes_cli/xai_retirement.py:190` — "local import — avoid hard dep at module load") and used specifically for comment/indent-preserving atomic config writes that pyyaml cannot do. Not boot-path weight; keep.
- **`Markdown`, `croniter`, `PyJWT`, `pathspec`, `fire`, `psutil`, `prompt_toolkit`**: each imported on real prod paths (verified by grep); genuine core deps.
- **build artifacts / egg-info / *.pyc**: none tracked (verified).
