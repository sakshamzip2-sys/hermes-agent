# tests-ci performance findings

Area: test suite wall-clock (~337 min serial, per-file subprocess isolation).
Runner: `scripts/run_tests.sh` → `scripts/run_tests_parallel.py` (one fresh
`python -m pytest <file>` process per test file; import cost paid ~1667x).

Top-30 slowest files (from `test_durations.json`):

```
245.2s  tests/run_agent/test_run_agent.py            (405 tests)
180.6s  tests/tools/test_file_tools_live.py          (51 tests, REAL bash)
 90.8s  tests/test_oc_orchestrator_cli.py            (4 tests)
 85.3s  tests/gateway/test_matrix.py                 (233 tests)
 83.0s  tests/hermes_cli/test_model_switch_custom_providers.py (28)
 73.6s  tests/hermes_cli/test_user_providers_model_switch.py   (28)
 68.9s  tests/tools/test_search_error_guard.py       (18 tests, subprocess)
 64.4s  tests/hermes_cli/test_cmd_update.py          (26 git subprocess)
 55.4s  tests/hermes_cli/test_update_autostash.py
 54.3s  tests/hermes_cli/test_web_server.py
 51.6s  tests/hermes_cli/test_bedrock_model_picker.py
 47.0s  tests/tools/test_file_write_safety.py
 45.4s  tests/run_agent/test_run_agent_codex_responses.py
 41.0s  tests/tools/test_local_env_blocklist.py
 39.3s  tests/agent/lsp/test_shell_linter_lsp_skip.py
 ...
```

---

## F1 [HIGH] Hermetic conftest does not block network → every AIAgent construction fires a real HTTP probe

**file:line:** `tests/conftest.py:342` (autouse `_hermetic_environment`) — no socket
guard; root cause reached via `agent/context_compressor.py:31,923` →
`agent/model_metadata.py:1339` (`_query_ollama_api_show`).

**Evidence (measured on this machine, HERMES_HOME sandboxed):**

Constructing a fully-mocked `AIAgent` (tool defs, `check_toolset_requirements`,
and `OpenAI` all patched) still takes **458 ms each, warm**. cProfile of 10
builds:

```
4.769s total for 10 builds
 run_agent.py:382 __init__
  agent/agent_init.py:166 init_agent
   agent/context_compressor.py:883 __init__
    agent/model_metadata.py:1762 get_model_context_length
     agent/model_metadata.py:1339 _query_ollama_api_show
      httpx _client.py:1123 post            → 4.107s
       _ssl._SSLSocket.read                 → 3.775s   (real network I/O)
```

Blocking `socket.socket.connect` (what a hermetic env SHOULD do) collapses the
same construction to **49 ms each** — a **9.3x speedup, ~410 ms saved per
construction**:

```
AIAgent build, sockets BLOCKED x20: 49.1ms each (was 458ms w/ net)
```

**Mechanism:** `get_model_context_length` resolution step 5e ("Ollama native
/api/show probe — **any base_url, provider-agnostic**", `model_metadata.py`
~1787) unconditionally does `httpx.Client(timeout=5.0).post({base_url}/api/show)`.
The test fixture's `base_url='https://openrouter.ai/api/v1'`, so every agent
build in the suite issues a real HTTPS POST to `openrouter.ai/api/show`
(returns 404, but SSL handshake + round-trip already cost ~400 ms; worst case
= the 5 s httpx timeout when DNS/route is dead, e.g. an offline CI runner).
`context_compressor.py:31` imports `get_model_context_length` into its own
namespace, so a naive `patch('agent.model_metadata.get_model_context_length')`
in a fixture MISSES it (verified: patch left runtime at 497 ms). The correct
lever is a socket-level block or patching the name in `context_compressor`.

**Breadth:** `grep -rl 'AIAgent(|init_agent(' tests/` = **76 files** construct an
agent; each pays this per construction.

**Expected impact:** HIGH. `test_run_agent.py` alone: the function-scoped
`agent` fixture (see F2) rebuilds AIAgent for most of 405 tests; at ~410 ms
saved/build that is **~80 s off a 245 s file**. Across all 76 files
conservatively **2–5 minutes** of steady-state wall-clock, and it removes the
CI failure/timeout risk on network-restricted runners (worst case 5 s/probe).

**Fix sketch:** add an autouse hermetic guard that blocks outbound
(non-loopback) `socket.connect` and raises fast, so any test that reaches for
the network fails loudly instead of silently paying latency. Tests that
genuinely need a live endpoint (already isolated under `e2e/`,`integration/`,
`docker/`) opt out via a marker. Lower-blast-radius alternative: default-stub
`_query_ollama_api_show`/`get_model_context_length` to return a constant in
`conftest`, opt-out for the handful of `model_metadata` probe tests.

**Risk:** MED — ~40 files reference `get_model_context_length`/`_query_ollama`;
some assert probe behavior and would need the opt-out. **gated=true** for the
blanket socket block (changes the effective environment ~40 files run under);
the targeted per-fixture patch (F2) is non-gated.

---

## F2 [HIGH] `test_run_agent.py` `agent` fixture rebuilds a full AIAgent per test (405x)

**file:line:** `tests/run_agent/test_run_agent.py:58` (`@pytest.fixture() def agent`)
and `:106` (`agent_with_memory_tool`).

**Evidence:**

```python
@pytest.fixture()
def agent():
    with (patch("run_agent.get_tool_definitions", ...),
          patch("run_agent.check_toolset_requirements", ...),
          patch("run_agent.OpenAI")):
        a = AIAgent(api_key=..., base_url="https://openrouter.ai/api/v1",
                    quiet_mode=True, skip_context_files=True, skip_memory=True)
        a.client = MagicMock()
        return a
```

Function-scoped, so a new AIAgent is built for each of the ~405 `def test_` in
the file. Measured build cost 458 ms (with the F1 network probe), 49 ms without.
Most tests in this file exercise a single pure method (`_apply_persist_user_
message_override`, redaction, `_save_session_log`, etc.) and never need a live
context-length probe.

**Mechanism:** the dominant per-test cost is F1's network probe inside the
fixture, multiplied by test count.

**Expected impact:** HIGH — ~80 s off a 245 s file (largest single file in the
suite) purely from killing the fixture's network probe; more if the fixture is
additionally narrowed for read-only tests.

**Fix sketch:** in these two fixtures, also patch the context-length probe at
its real call site, e.g. `patch('agent.context_compressor.get_model_context_
length', return_value=200000)` (note: NOT `agent.model_metadata...`, which the
`from ... import` in `context_compressor.py:31` shadows). No assertion in this
file depends on a real ctx-length value.

**Risk:** LOW. **gated=false.**

---

## F3 [MED] `/model` switch tests re-probe the network per switch

**file:line:** `hermes_cli/model_switch.py:653` (`ctx = get_model_context_length(...)`),
exercised by `tests/hermes_cli/test_model_switch_custom_providers.py` (83 s / 28
tests) and `tests/hermes_cli/test_user_providers_model_switch.py` (73.6 s / 28
tests).

**Evidence:** neither test file patches `get_model_context_length` or any
httpx/respx layer (`grep` for `get_model_context_length|httpx|respx|context_
length` in both files returns only unrelated `codex_responses` config strings).
Each simulated `/model` switch therefore flows through `model_switch.py:652-653`
→ the same F1 Ollama probe against the configured `base_url`.

**Mechanism:** same root cause as F1, triggered on the switch path rather than
construction. 56 switches × ~0.4–1 probe each.

**Expected impact:** MED — ~20–40 s across the two files once F1's guard lands
(they benefit automatically from the conftest socket block; no per-file change
needed).

**Fix sketch:** covered by F1's network guard. No separate edit required.

**Risk:** LOW. **gated=false** (rides on F1).

---

## F4 [MED] `test_file_tools_live.py`: fresh bash subprocess per command, function-scoped env

**file:line:** `tests/tools/test_file_tools_live.py:66` (`env` fixture,
function-scoped) → `tools/environments/local.py:791` `_run_bash` /
`local.py:837` `subprocess.Popen(...)` with `local.py:886 time.sleep(0.05)`
poll loop.

**Evidence:**

```python
@pytest.fixture
def env(tmp_path):
    return LocalEnvironment(cwd=str(tmp_path), timeout=15)   # per test
```

51 tests × real `bash -c` Popen per command (many tests run several commands) =
180.6 s (~3.5 s/test). These are deliberately "REAL commands … no mocks" (file
docstring) — they validate shell-noise filtering, so mocking would gut the
assertion.

**Mechanism:** each command pays bash process spawn + a 0.05 s poll granularity.
Inherent to a live-shell suite; not a hidden inefficiency.

**Expected impact:** LOW-MED and gated — the only safe speedups (reduce the
0.05 s poll floor, or reuse one LocalEnvironment across read-only tests) risk
changing what the noise-detection tests observe.

**Fix sketch (gated):** where a test only reads (no cwd mutation), a
module-scoped `env` would cut redundant construction; and `local.py:886`'s fixed
`time.sleep(0.05)` poll could be env-tunable for tests. Both touch live-behavior
paths.

**Risk:** MED. **gated=true.**

---

## F5 [MED] Update tests spawn real git subprocesses per test

**file:line:** `tests/hermes_cli/test_cmd_update.py` (64.4 s, 26 real git
invocations) and `tests/hermes_cli/test_update_autostash.py` (55.4 s, 5).

**Evidence:** `grep -crE 'git init|subprocess.run|Popen|git commit'` →
`test_cmd_update.py:26`, `test_update_autostash.py:5`. Each test builds a real
git repo (init + commits) in a tmpdir to exercise autostash/update logic.

**Mechanism:** real `git` process spawns (init, config, add, commit) dominate;
26 × several git calls at tens of ms each, plus interpreter/import startup.

**Expected impact:** LOW-MED — a session/module-scoped "template repo" fixture
(build one git repo once, `shutil.copytree` per test) removes repeated init/
commit cost. Realistically 10–25 s across the two files.

**Fix sketch:** module-scoped fixture that constructs a seeded git repo once,
then copies the `.git` tree per test instead of re-running git plumbing.

**Risk:** LOW-MED (must preserve per-test isolation of the working tree).
**gated=false.**

---

## F6 [LOW] Real 1.2 s wall-clock sleep in install-heartbeat test

**file:line:** `tests/hermes_cli/test_update_autostash.py:512`.

**Evidence:**

```python
def fake_run(cmd, **kwargs):
    hermes_main._time.sleep(1.2)          # real sleep to outlast a 1s heartbeat
    return SimpleNamespace(returncode=0)
...
hermes_main._run_install_with_heartbeat([...], heartbeat_interval_seconds=1)
```

**Mechanism:** the test hardcodes `heartbeat_interval_seconds=1` and sleeps 1.2 s
to force one heartbeat emission — a genuine wall-clock wait.

**Expected impact:** LOW — ~1 s. If `_run_install_with_heartbeat` accepts (or
already accepts) a sub-second interval, the test could use
`interval=0.02` + `sleep(0.05)`, saving ~1.1 s. Trivial, but a template for
other "wait for a periodic event" tests.

**Fix sketch:** drop the interval and the fake sleep to tens of ms; assert the
same heartbeat line count.

**Risk:** LOW. **gated=false.**

---

## F7 [LOW/suspected] `test_oc_orchestrator_cli.py`: 4 tests / 90.8 s — outlier per-test cost

**file:line:** `tests/test_oc_orchestrator_cli.py` (90.8 s for 4 tests ≈ 22 s
each).

**Evidence:** the "run --no-assign plans a swarm" path calls `cli.handle` with a
stubbed brain whose `gateway_llm` raises (`_no_model_brain`, lines 46-58) to
force deterministic fallback — so it is NOT waiting on an LLM. Yet 22 s/test is
far above the ~0.7 s import baseline, pointing at hidden per-test work
(suspected: agent/plan construction reaching F1's network probe, or repeated
heavy plugin imports).

**Mechanism:** suspected same network-probe root cause (planning constructs
agents/context compressors); unconfirmed — running the file to profile exceeds
the read-only time budget.

**Expected impact:** LOW-MED, suspected — if F1's guard applies, likely tens of
seconds. Verify after F1 lands.

**Fix sketch:** re-profile this file with the F1 socket block active; if still
slow, cProfile the single `run --no-assign` test.

**Risk:** LOW. **gated=false.**

---

## Note on the per-file isolation model (context, not a finding to change)

`scripts/run_tests_parallel.py` deliberately spawns one interpreter per file
(~850 files), paying package import (`run_agent` import alone = ~0.7 s) once per
file. The docstring documents why (cross-file module-state leakage was the flake
source). This is a correctness/parallelism tradeoff, not low-hanging fruit;
changing it (shared workers, xdist) is out of scope and would be gated. The
higher-leverage wins above (F1–F3) attack per-test cost that multiplies inside
each already-spawned process.
