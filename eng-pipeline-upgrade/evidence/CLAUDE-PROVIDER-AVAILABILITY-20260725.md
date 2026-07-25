# Engineering Dispatch Blocker — Root Cause and Fix

**Date:** 2026-07-25 · **Branch:** `claude/provider-availability-20260725` → merged `oc-org/main` `502ec7cb5c`
**Status of the fix:** landed in source, **not yet in any release**.

---

## What was reported

Codex's recovery report closed with one open item:

> engineering-stage dispatch correctly fails closed until the intended OC Router
> Claude/Codex aliases are verified and added to `kanban.runner_policy`. […] the policy
> defaults refer to Claude aliases, while the current engineering profile declares
> `gpt-5.4`, and the configured OC Router catalog request returned HTTP 403.

That framed the blocker as *"which aliases should be approved?"* — an operator decision.
It is actually two separate faults, and the alias question is the smaller one.

---

## Finding 1 — the OC Router 403 was not an auth failure

The catalog request returned `HTTP 403` with body `error code: 1010`. Cloudflare 1010 is a
**user-agent fingerprint block**, not a credentials rejection. The same request with an
ordinary `User-Agent` header returns `HTTP 200`:

```
gpt-5.5, gpt-5.4, gpt-5.4-mini, gpt-5.3-codex, gpt-5.3-codex-spark,
codex-auto-review, gpt-5.2, gpt-image-1, gpt-image-1.5, gpt-image-2
```

The catalog is reachable. It serves **only OpenAI models** — no Claude aliases on the
`openai-api` route the root config uses (`model.provider: openai-api`,
`base_url: https://router.tryopencomputer.com/v1`).

That matters for a second reason: a diagnostic that reports "403" without distinguishing
*blocked* from *unauthorized* will send the next person after the wrong credential.

## Finding 2 — the real blocker: no release can start the `claude` provider

`runner_policy.ENABLED_PROVIDERS` authorizes `claude`. `providers.py` maps
`claude → anthropic`, which requires the `anthropic` distribution.

The sealed release venv is built by `scripts/eng_deploy_release.py` with:

```
uv sync --frozen --offline --no-dev --extra mcp --no-install-project
```

**`mcp` is the only extra.** `anthropic` is therefore absent from every release ever built.
Verified on Maya against the live release `abf45aa611`:

```
release venv site-packages/anthropic  → ABSENT
system python3 import anthropic       → ModuleNotFoundError
```

Reproduced end-to-end on the host:

```
$ oc -p engineering --cli -m claude-opus-4-8 --provider claude chat -q "..."
Failed to initialize agent: The 'anthropic' package is required for the
Anthropic provider. Install it with: pip install 'anthropic>=0.39.0'
```

So even with `approved_aliases` configured, an engineering dispatch would pass every policy
gate, spawn a worker, and have that worker die at agent start-up. The operator's
2026-07-25 decision — *the executor is Claude, not Codex* — is **not executable by any
release that exists today**.

### Why nobody caught it

A developer checkout resolves the full extras set: `anthropic` is present locally and in CI,
absent in production. `import anthropic` succeeds in every test. Nothing in the suite
compared the **build recipe** to the **policy**, so the two drifted with no signal.

---

## What was verified and did *not* need fixing

Checked because each would have been serious; each held up:

| Hypothesis | Result |
|---|---|
| Gateway spawns workers from the dirty `/root/eng-work` checkout, bypassing the signed release | **False.** `/usr/local/bin` is not on the gateway's `PATH` (`/usr/sbin:/usr/bin:/sbin:/bin`), so `shutil.which("hermes")` misses and `_resolve_hermes_argv` falls through to `sys.executable -m hermes_cli.main` — the sealed release venv. Integrity chain holds. |
| A worker that fails to init exits 0 and is sealed as `succeeded` | **False.** `rc=0` with the task still `running` is classified a **protocol violation** (`kanban_db.py` ~7926), not success. `control_plane_dispatch.finish` is driven by the terminal *task* event, not process exit. Fails closed as designed. |
| The two 751-line `claude-code/SKILL.md` copies are drift | **No.** The 12-line delta is deliberate profile scoping (`engineering` vs `engineering-ops` defaults). Not a defect. |

---

## The fix (merged, `502ec7cb5c`)

1. **`scripts/eng_deploy_release.py`** — extras extracted to `RELEASE_VENV_EXTRAS =
   ("mcp", "anthropic")` and wired into the `uv sync` argv. `anthropic==0.87.0` is already
   in `uv.lock` behind its extra marker, so the `--frozen --offline` build still resolves.
2. **`hermes_cli/runner_policy.py`** — `PROVIDER_REQUIRED_DISTRIBUTION` records what each
   provider needs; `provider_runtime_available()` probes importability via `find_spec`
   without importing. An unknown provider, or a probe that raises, reads as **unavailable**.
3. **`hermes_cli/control_plane_dispatch.prepare()`** — refuses a dispatch whose provider
   runtime is missing, **before** creating an attempt row or taking a worktree lease, so a
   packaging fault cannot consume a healthy task's retry budget. Placed at the dispatch
   seam because what is importable in the gateway is what is importable in the worker.
4. **Tests** — the build recipe must cover `ENABLED_PROVIDERS`; every release extra must be
   declared in `pyproject`; the constant must actually reach the argv.

### Verification

- 744 passed, 0 failed (control plane + ledger + lease + policy + assurance + fault
  injection + dispatch adapter + kanban + release + project metadata + worker isolation).
- `ruff check` on all six changed files: clean.
- **Mutation-tested, both guards, restoration checksum-verified, zero residual markers:**
  - reverting `RELEASE_VENV_EXTRAS` to `("mcp",)` → `assert not {'claude': 'anthropic'}`
    — the test reproduces the production defect exactly.
  - disabling the dispatch gate → the dispatch test fails.
- The 10 failures in `tests/test_engineering_profile.py` are **pre-existing and
  environmental** (this worktree has no `.venv`); confirmed by stashing the change and
  re-running at baseline in the same environment — identical 10 failures.

---

## What is still open

### 1. The fix is not live (needs a release + signature)

`RELEASE_VENV_EXTRAS` affects the **next** release build. Live release `abf45aa611` still
has no `anthropic`, so engineering dispatch stays fail-closed until a new release is built,
signed, and deployed. **No release private key is reachable to me** — Maya holds only
`public-key.pem` in both `release-manifest/` and `deploy-approval/`, which is correct.

### 2. `approved_aliases` — now live-verified (supersedes the earlier draft)

`ANTHROPIC_BASE_URL` is `https://router.tryopencomputer.com` — **the same OC Router**, via
its Anthropic-compatible endpoint. Every model below was probed with a real 4-token
completion on 2026-07-25.

**`/v1/models` is not a usable source of truth here.** It *lists* three models that return
400, and *omits* five Claude models that work. An allowlist derived from the catalog
endpoint would be wrong in both directions; only live probing settles it.

| Route | Verified working | Listed/expected but **400** |
|---|---|---|
| Anthropic (`/v1/messages`) | `claude-opus-5`, `claude-opus-4-8`, `claude-opus-4-7`, `claude-opus-4-6`, `claude-haiku-4-5` | `claude-sonnet-5`, `claude-sonnet-4-5`, `claude-fable-5` |
| OpenAI (`/chat/completions`) | `gpt-5.5`, `gpt-5.4`, `gpt-5.4-mini`, `codex-auto-review` | `gpt-5.3-codex`, `gpt-5.3-codex-spark`, `gpt-5.2` |

Failures come back as `The '<some-other-model>' model is not supported when using Codex with
a ChatGPT account` — the router falls unrouted aliases through to a Codex path, so the error
names a model you never asked for. Do not read it as a bug in the caller.

**`claude-sonnet-5` does not work on this router, and `DEFAULT_POLICY` uses it for `eval`
and `monitor`.** Those two stages would fail at dispatch. The config below therefore
restates the stage map with router-served models. `DEFAULT_POLICY` is left alone — it is
generic policy, and `claude-sonnet-5` is a real Anthropic model that simply is not served
*here*; pinning a router quirk into shared defaults would be the wrong fix.

> ⚠️ **A configured `runner_policy` replaces `DEFAULT_POLICY` — it does not merge.**
> Supplying only `approved_aliases` leaves `stages` empty and disables **every** stage.
> The full stage map must be restated, as below. (An earlier draft of this document
> omitted `stages` and would have broken all dispatch; `resolve()` now raises a message
> naming this cause directly instead of the misleading "policy defines no stage 'plan'".)

```yaml
kanban:
  runner_policy:
    version: "1"
    instruction_policy_version: "1"
    approved_aliases:
      claude: [claude-opus-5, claude-opus-4-8, claude-opus-4-7, claude-opus-4-6, claude-haiku-4-5]
    stages:
      plan:                {provider: claude, model_alias: claude-opus-4-8, reasoning_effort: xhigh}
      build:               {provider: claude, model_alias: claude-opus-4-8, reasoning_effort: xhigh}
      assurance_review:    {provider: claude, model_alias: claude-opus-4-7, reasoning_effort: high}
      assurance_security:  {provider: claude, model_alias: claude-opus-4-8, reasoning_effort: xhigh}
      eval:                {provider: claude, model_alias: claude-opus-4-7, reasoning_effort: xhigh}
      monitor:             {provider: claude, model_alias: claude-haiku-4-5, reasoning_effort: medium}
```

**On the OpenAI side:** `gpt-5.5`, `gpt-5.4`, `gpt-5.4-mini` and `codex-auto-review` are
verified working on the router, but the runner policy cannot dispatch them today. Its
provider vocabulary is `("claude", "codex")` and `ENABLED_PROVIDERS` contains `claude` only;
there is no OpenAI provider to name in a stage. Enabling a second provider is the gated
decision in ADR 0005 D6 (auth posture, sandbox posture, cost telemetry), so no `codex:` key
is written above — an allowlist entry under a provider whose dispatch semantics are
unproven would read as approval for something never evaluated. The models are recorded here
so that decision starts from verified facts.

`claude-opus-5` is verified working and is in the allowlist, but no stage is pinned to it —
promoting the pipeline's default tier is an operator call, not a side effect of this fix.
`assurance_review` uses `claude-opus-4-7` so review sits on a different model from the
`claude-opus-4-8` build it reviews; independence is still primarily enforced by fresh
contexts and separate sessions in `assurance.py`, not by model diversity.

### 3. `/root/.hermes/config.yaml` is manifest-bound

Both the `approved_aliases` block and the pending `model.api_key` rotation change that file,
whose digest `70f1e663…` is bound in the deployed manifest. Editing it without regenerating
and re-signing the manifest reproduces the 2026-07-24 outage exactly. Batch them into one
signed release.

### 4. Carried forward, not blocking

- `model.api_key` is still inline in the root config (`AGENTS.md`: `.env` is for secrets only).
- No dead-man alerting; the gateway was down 26+ hours with nothing alerting.
- `AGENTS.md` is 1,614 lines against a ~200 target (Phase F, deliberately deferred).
- `hermes-previous` → `078a9241` is signed by the retired trust anchor and is **not** a
  valid rollback target; `rollback_safe: false` is correctly declared. The next healthy
  release signed by the new key restores a real rollback slot.
