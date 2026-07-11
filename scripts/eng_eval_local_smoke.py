#!/usr/bin/env python3
"""Sandbox-compatible operator smoke checks for local engineering eval.

The parent process is trusted operator code mounted from /operator. Candidate
code only runs in child interpreters, so a malicious candidate can crash or
hard-exit only its own probe, not the operator process that decides the gate.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path


WORKSPACE = Path("/workspace")
TIMEOUT_SECONDS = 30


def _child_env() -> dict[str, str]:
    return {
        "HOME": "/home/eval",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PATH": "/workspace/.venv/bin:/usr/local/bin:/usr/bin:/bin",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONHASHSEED": "0",
        "PYTHONNOUSERSITE": "1",
        "TZ": "UTC",
    }


def _run_probe(name: str, body: str) -> dict[str, object]:
    code = (
        "import json, sys\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {WORKSPACE.as_posix()!r})\n"
        + textwrap.dedent(body).strip()
        + "\n"
    )
    completed = subprocess.run(
        (sys.executable, "-I", "-c", code),
        cwd=WORKSPACE,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
        env=_child_env(),
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"{name} failed rc={completed.returncode}\n"
            f"stdout={completed.stdout[-2000:]}\n"
            f"stderr={completed.stderr[-2000:]}"
        )
    lines = [line for line in completed.stdout.splitlines() if line.strip()]
    if not lines:
        raise RuntimeError(f"{name} produced no probe result")
    try:
        payload = json.loads(lines[-1])
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{name} produced non-json result: {lines[-1]!r}") from exc
    if payload.get("probe") != name or payload.get("ok") is not True:
        raise RuntimeError(f"{name} returned an invalid result: {payload!r}")
    return payload


def main() -> int:
    if not WORKSPACE.is_dir():
        print("workspace is missing", file=sys.stderr)
        return 90

    probes = {
        "evaluation_core_contract": """
            from plugins.oc_orchestrator.evaluation import (
                CandidateIdentity,
                EvaluationPolicy,
                ReviewContext,
                candidate_code_digest,
            )
            candidate = CandidateIdentity(
                repository="Open-Computer-AI/OpenComputerV2",
                base_sha="1" * 40,
                commit_sha="2" * 40,
                tree_sha="3" * 40,
                bundle_sha256="4" * 64,
                artifact_sha256="5" * 64,
            )
            policy = EvaluationPolicy(
                environment="local_sandbox",
                ttl_seconds=900,
                max_cost_micros=250000,
            )
            context = ReviewContext(
                repository="Open-Computer-AI/OpenComputerV2",
                spec_path="SPEC.md",
                spec_sha256="6" * 64,
                candidate_manifest_sha256="7" * 64,
                workflow_sha256="8" * 64,
                model="claude-opus-4-8",
                evaluation_suite="opencomputer.evaluator",
            )
            candidate.validate()
            policy.validate()
            context.validate()
            digest = candidate_code_digest(
                candidate.repository,
                candidate.base_sha,
                candidate.commit_sha,
                candidate.tree_sha,
            )
            assert len(digest) == 64
            print(json.dumps({"probe": "evaluation_core_contract", "ok": True}))
        """,
        "eng_eval_cli_contract": """
            from scripts.eng_eval import build_parser
            help_text = build_parser().format_help()
            forbidden = ("--request", "--bundle", "--artifact", "--evidence-root")
            assert not any(flag in help_text for flag in forbidden)
            assert "--expected-spec-sha256" in help_text
            print(json.dumps({"probe": "eng_eval_cli_contract", "ok": True}))
        """,
        "local_host_suite_contract": """
            from plugins.oc_orchestrator.evaluation.local_host import _SUITES
            expected = {
                "opencomputer.release",
                "opencomputer.engineering",
                "opencomputer.evaluator",
            }
            assert expected <= set(_SUITES)
            for commands in _SUITES.values():
                assert commands
                for command in commands:
                    assert command[0] in {"@python", "@ruff"}
                    assert "/workspace/tests" not in command
                    assert "pytest" not in " ".join(command)
            print(json.dumps({"probe": "local_host_suite_contract", "ok": True}))
        """,
    }

    results = [_run_probe(name, body) for name, body in probes.items()]
    print("OC_EVAL_LOCAL_SMOKE " + json.dumps(results, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
