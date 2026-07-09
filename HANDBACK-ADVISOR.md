# Advisor Layer v2 Handback

## Status

Implementation and local loop verification are complete on branch
`feat/advisor-v2-integration`.

Runtime code through `75c2020f8` has been pushed to `oc-org/main`, copied to
Maya at `/root/eng-work`, built into a wheel with bundled `hermes_cli/web_dist`
assets, installed into the system Python package location, and verified through
restarted `hermes-gateway.service` and `hermes-serve.service`.

This handback also includes a docs-only correction after deployment so the
handoff no longer claims Maya was untouched.

## What Changed

- Added advisor v2 config schema and defaults in `hermes_cli/moa_config.py` and
  `hermes_cli/config.py`.
- Added `fanout: on_demand` runtime behavior in `agent/moa_loop.py`.
- Added internal `consult_advisor` virtual-tool validation and dispatch through
  `agent/conversation_loop.py` and `agent/tool_executor.py`.
- Added native Anthropic advisor-tool helpers in `agent/advisor_native.py`.
- Added a default-off native advisor request seam through the Anthropic
  Messages adapter and MoA aggregator call path.
- Added offline tests for config, on-demand consults, native advisor payloads,
  and existing Anthropic/MoA regressions.
- Added `scripts/moa_ab.py`, `evals/advisor/cases.json`, and
  `docs/advisor-layer.md`.
- Added `advisor_completion_loop/` plus a deterministic real-agent-loop smoke
  proving `consult_advisor` can be called, returned as a tool result, and used
  by the aggregator to continue to a final answer.

## Verification

Executed on the integration branch with Python 3.11 through the workspace `uv`
shim. Before the broad verifier, the local venv was unblocked with the
project-declared optional test dependencies `agent-client-protocol==0.9.0`,
`mcp==1.26.0`, `starlette==1.0.1`, and `setuptools==81.0.0`.

```bash
PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 pytest tests/hermes_cli/test_moa_config.py -q
# 26 passed in 0.80s
PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 pytest tests/agent/test_moa_on_demand.py -q
# 9 passed in 1.16s
PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 pytest tests/agent/test_advisor_native.py -q
# 13 passed in 0.18s
PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 pytest tests/run_agent/test_moa_loop_mode.py -q
# 27 passed in 2.71s
PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 pytest tests/tui_gateway/test_moa_reference_emit.py -q
# 3 passed in 0.21s
PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 pytest tests/agent -q -k "anthropic and not live"
# 433 passed, 5108 deselected in 7.56s
PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 python scripts/moa_ab.py --out /tmp/moa-advisor-matrix.json
# {"case_count": 3, "run_count": 12, "out": "/tmp/moa-advisor-matrix.json"}
```

Broad local conversation verifier:

```bash
PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 pytest tests/ -q -k "conversation"
# 167 passed, 5 skipped, 42074 deselected, 17 warnings in 45.19s
```

Completion loop:

```bash
PATH=/Users/saksham/.hermes/bin:$PATH uv run --python 3.11 python scripts/advisor_completion_loop.py --once
# exit 0; committed advisor_completion_loop/STATE.md at fcb4a8e04
```

Loop state after iteration 1:

- `targeted_pass`: true
- `conversation_pass`: true
- `e2e_smoke_pass`: true
- `blocked_reason`: none

Maya deployment and VM verification:

```text
oc-org/main push: 54a7170a6..75c2020f8
/root/eng-work: ## main...oc-org/main, HEAD 75c2020f8
installed imports: /usr/local/lib/python3.12/dist-packages/{agent,hermes_cli}
gateway health: 8642 -> 200
serve health: 9119 -> 200
frontend: 3000/app -> 200 locally on Maya and over Tailscale
service-api: 3001/health -> 200 locally on Maya and over Tailscale
desktop route: 3000/api/oc/instance/desktop -> 200 with wsUrl on 6080
typed touched advisor modules: ty passed
linted touched Python/test files: ruff passed
advisor targeted tests: 78 passed
broad conversation verifier: 167 passed, 3 skipped
offline A/B matrix: 3 cases, 12 runs
live gateway chat smoke: 200 with ADVISOR_VM_SMOKE_OK
```

The deployment verifier found and fixed one packaging issue before this
handback was corrected: the first locally built wheel missed
`hermes_cli/web_dist/index.html`, which broke `hermes-serve` on port 9119. A
complete wheel containing 22 `web_dist` files was rebuilt, installed, and
verified before services were considered healthy.

## Known Scope Limits

- Full repository test suite was attempted on Maya but did not produce a clean
  all-repo green. A 15 minute run timed out with `pytest_full_rc=124`; a
  separate first-failure run showed
  `tests/agent/test_credential_pool.py::test_persist_preserves_concurrent_disk_only_entry`
  failing because an extra disk credential id was present. This is not proven
  advisor-related, but under an all-repo-green release bar it is still
  FIX-FIRST.
- The A/B harness builds an offline matrix only; it does not run paid live model
  calls.
- Native server-side advisor use is gated to native Anthropic Messages routes.
  OpenRouter and third-party Anthropic-compatible endpoints are intentionally
  untouched.
- One-shot `/moa` synthesis does not enable native advisor in this pass.
