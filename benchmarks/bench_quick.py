#!/usr/bin/env python3
"""Quick startup benchmarks for the hermes backend.

Measures cold import time of the main entry modules (each in a fresh
subprocess), captures -X importtime logs, and times the CLI help path.
Everything runs against a sandboxed HERMES_HOME and a fake HOME so no
real user state is read or written.

Usage: .venv/bin/python benchmarks/bench_quick.py <outdir>
"""
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PY = str(REPO / ".venv" / "bin" / "python")

MODULES = [
    "hermes_cli.main",
    "gateway.run",
    "run_agent",
    "gateway.platforms.api_server",
    "hermes_state",
]


def bench_env(sandbox: Path, fakehome: Path) -> dict:
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(fakehome),
        "HERMES_HOME": str(sandbox),
        "TZ": "UTC",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONHASHSEED": "0",
        "NO_COLOR": "1",
        "TERM": "dumb",
        "COLUMNS": "120",
    }


def run_import_timing(module: str, env: dict, n: int = 5) -> dict:
    times = []
    for _ in range(n):
        code = (
            "import time; t=time.perf_counter(); "
            f"import {module}; print(time.perf_counter()-t)"
        )
        out = subprocess.run(
            [PY, "-c", code], capture_output=True, text=True, env=env,
            timeout=300, stdin=subprocess.DEVNULL, cwd=str(REPO),
        )
        if out.returncode != 0:
            return {"module": module, "error": out.stderr[-2000:]}
        times.append(float(out.stdout.strip().splitlines()[-1]))
    return {
        "module": module,
        "min_s": round(min(times), 4),
        "median_s": round(statistics.median(times), 4),
        "all_s": [round(t, 4) for t in times],
    }


def importtime_log(module: str, env: dict, outfile: Path) -> int:
    out = subprocess.run(
        [PY, "-X", "importtime", "-c", f"import {module}"],
        capture_output=True, text=True, env=env, timeout=300,
        stdin=subprocess.DEVNULL, cwd=str(REPO),
    )
    outfile.write_text(out.stderr, encoding="utf-8")
    return out.returncode


def cli_help_timing(env: dict, outdir: Path, n: int = 5) -> dict:
    times = []
    out = subprocess.CompletedProcess(args=[], returncode=-1, stdout="", stderr="")
    for _ in range(max(1, n)):
        t = time.perf_counter()
        out = subprocess.run(
            [PY, "-m", "hermes_cli.main", "--help"],
            capture_output=True, text=True, env=env, timeout=180,
            stdin=subprocess.DEVNULL, cwd=str(REPO),
        )
        times.append(time.perf_counter() - t)
    (outdir / "cli_help_output.txt").write_text(
        out.stdout + "\n=== STDERR ===\n" + out.stderr, encoding="utf-8"
    )
    return {
        "cmd": "python -m hermes_cli.main --help",
        "returncode": out.returncode,
        "min_s": round(min(times), 4),
        "median_s": round(statistics.median(times), 4),
        "all_s": [round(t, 4) for t in times],
        "stdout_bytes": len(out.stdout),
    }


def main() -> None:
    outdir = Path(sys.argv[1])
    outdir.mkdir(parents=True, exist_ok=True)
    # Sandboxes live OUTSIDE the repo so runtime artifacts never pollute it.
    bench_root = Path(tempfile.gettempdir()) / "hermes-bench"
    sandbox = bench_root / "quick-home"
    fakehome = bench_root / "quick-fakehome"
    for d in ("sessions", "cron", "memories", "skills"):
        (sandbox / d).mkdir(parents=True, exist_ok=True)
    fakehome.mkdir(parents=True, exist_ok=True)
    env = bench_env(sandbox, fakehome)

    results = {"python": PY, "modules": [], "cli": None}
    for mod in MODULES:
        results["modules"].append(run_import_timing(mod, env))
        importtime_log(mod, env, outdir / f"importtime_{mod.replace('.', '_')}.log")
    results["cli"] = cli_help_timing(env, outdir)

    (outdir / "quick_bench.json").write_text(
        json.dumps(results, indent=2), encoding="utf-8"
    )
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
