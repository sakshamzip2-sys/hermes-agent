#!/usr/bin/env python3
"""Run one bounded advisor-completion verification loop iteration."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
LOOP_DIR = ROOT / "advisor_completion_loop"
STATE = LOOP_DIR / "STATE.md"
BLOCKED = LOOP_DIR / "BLOCKED.md"
MAX_WALL_SECONDS = 45 * 60
STALL_LIMIT = 3


COMMANDS = [
    ["python", "-m", "compileall", "agent/moa_loop.py", "agent/conversation_loop.py", "agent/tool_executor.py", "agent/advisor_native.py", "agent/anthropic_adapter.py", "agent/auxiliary_client.py", "agent/transports/anthropic.py", "scripts/moa_ab.py"],
    ["pytest", "tests/hermes_cli/test_moa_config.py", "-q"],
    ["pytest", "tests/agent/test_moa_on_demand.py", "-q"],
    ["pytest", "tests/agent/test_advisor_native.py", "-q"],
    ["pytest", "tests/run_agent/test_moa_loop_mode.py", "-q"],
    ["pytest", "tests/tui_gateway/test_moa_reference_emit.py", "-q"],
    ["pytest", "tests/agent", "-q", "-k", "anthropic and not live"],
    ["python", "scripts/moa_ab.py", "--out", "/tmp/moa-advisor-matrix.json"],
    ["pytest", "tests/", "-q", "-k", "conversation"],
]


def run(cmd: list[str], timeout: int) -> dict:
    env = os.environ.copy()
    env["PATH"] = "/Users/saksham/.hermes/bin:" + env.get("PATH", "")
    start = time.time()
    proc = subprocess.run(
        ["uv", "run", "--python", "3.11", *cmd],
        cwd=ROOT,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout,
    )
    return {
        "cmd": " ".join(cmd),
        "rc": proc.returncode,
        "seconds": round(time.time() - start, 2),
        "output_tail": proc.stdout[-4000:],
    }


def current_iteration() -> int:
    text = STATE.read_text(encoding="utf-8")
    for line in text.splitlines():
        if line.startswith("- `iteration`:"):
            try:
                return int(line.split(":", 1)[1].strip())
            except ValueError:
                return 0
    return 0


def write_state(iteration: int, results: list[dict], elapsed: float) -> None:
    targeted = all(r["rc"] == 0 for r in results[:8])
    e2e_smoke = False
    for r in results:
        if r["cmd"] == "pytest tests/agent/test_moa_on_demand.py -q":
            e2e_smoke = r["rc"] == 0
    conversation = results[-1]["rc"] == 0 if results else False
    blocked_reason = "none"
    if not conversation:
        tail = results[-1]["output_tail"] if results else ""
        if "ModuleNotFoundError: No module named 'acp'" in tail:
            blocked_reason = "conversation verifier missing acp dependency"
        elif "ModuleNotFoundError: No module named 'mcp'" in tail:
            blocked_reason = "conversation verifier missing mcp dependency"
        elif "ImportError: cannot import name 'CreateMessageResultWithTools'" in tail:
            blocked_reason = "conversation verifier mcp_tool import mismatch"
        else:
            blocked_reason = "conversation verifier failed"

    stall_key = json.dumps(
        {
            "targeted": targeted,
            "conversation": conversation,
            "e2e": e2e_smoke,
            "blocked": blocked_reason,
            "failed": [r["cmd"] for r in results if r["rc"] != 0],
        },
        sort_keys=True,
    )

    prev_text = STATE.read_text(encoding="utf-8")
    prev_key = ""
    prev_unchanged = 0
    for line in prev_text.splitlines():
        if line.startswith("- `stall_key`:"):
            prev_key = line.split(":", 1)[1].strip()
        if line.startswith("- `unchanged_iterations`:"):
            try:
                prev_unchanged = int(line.split(":", 1)[1].strip())
            except ValueError:
                prev_unchanged = 0
    unchanged = prev_unchanged + 1 if prev_key == stall_key else 0

    summary = {
        "targeted_pass": targeted,
        "conversation_pass": conversation,
        "e2e_smoke_pass": e2e_smoke,
        "blocked_reason": blocked_reason,
        "elapsed_seconds": round(elapsed, 2),
        "results": results,
    }

    STATE.write_text(
        f"""# Advisor Completion Loop State

## Objective
Close the remaining honesty gaps for Advisor Layer v2 until the local
integration branch is truly release-ready, excluding production-impacting
actions.

## End State
- Targeted advisor/MoA tests pass.
- Broad local conversation verifier either passes or is blocked only by a
  documented, unrelated pre-existing issue with exact evidence.
- A deterministic end-to-end on-demand consult smoke proves the real agent loop
  can call `consult_advisor`, receive advisor guidance as a tool result, and
  continue to a final answer.
- Docs and handback record exact commands, results, and remaining gates.

## Scope
In bounds:
- `/Users/saksham/OpenComputerV2/wt-adv-integration`.
- Advisor-layer code, tests, docs, harness, and low-risk local test-environment
  fixes needed to verify the branch.

Out of bounds:
- Pushes, deploys, Maya, service restarts, schema migrations, VM provisioning,
  production changes, or edits to `/Users/saksham/OpenComputerV2/OpenComputerV2`
  pre-existing dirty files.

## Metrics
- `targeted_pass`: {str(targeted).lower()}
- `conversation_pass`: {str(conversation).lower()}
- `e2e_smoke_pass`: {str(e2e_smoke).lower()}
- `blocked_reason`: {blocked_reason}
- `stall_key`: {stall_key}
- `unchanged_iterations`: {unchanged}
- `iteration`: {iteration}

## Last Iteration
```json
{json.dumps(summary, indent=2)}
```
""",
        encoding="utf-8",
    )

    if unchanged >= STALL_LIMIT:
        BLOCKED.write_text(
            "# Advisor Completion Loop Blocked\n\n"
            f"Stall key unchanged for {unchanged} iterations.\n\n"
            f"Current blocker: {blocked_reason}\n",
            encoding="utf-8",
        )


def git_commit(message: str) -> None:
    subprocess.run(["git", "add", "advisor_completion_loop"], cwd=ROOT, check=True)
    diff = subprocess.run(
        ["git", "diff", "--cached", "--quiet"],
        cwd=ROOT,
    )
    if diff.returncode == 0:
        return
    subprocess.run(["git", "commit", "-m", message], cwd=ROOT, check=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Run exactly one iteration.")
    args = parser.parse_args(argv)

    start = time.time()
    iteration = current_iteration() + 1
    results: list[dict] = []
    for cmd in COMMANDS:
        if time.time() - start > MAX_WALL_SECONDS:
            break
        results.append(run(cmd, timeout=900))
        if results[-1]["rc"] != 0 and cmd[:2] == ["pytest", "tests/"]:
            break
    write_state(iteration, results, time.time() - start)
    git_commit(f"chore(moa): record advisor completion loop iteration {iteration}")
    if args.once:
        return 0 if results and all(r["rc"] == 0 for r in results) else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
