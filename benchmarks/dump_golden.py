#!/usr/bin/env python3
"""Dump behavior-freeze golden artifacts (no network, sandboxed home).

Captures the resolved toolset composition (which tools ship per toolset,
the 'narrow waist' contract) as sorted JSON. Byte-identical output across
a change means the tool surface did not move.

Usage: .venv/bin/python benchmarks/dump_golden.py <outdir>
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PY = str(REPO / ".venv" / "bin" / "python")

SNIPPET = r"""
import json
import toolsets

out = {}
for name in sorted(toolsets.get_all_toolsets()):
    try:
        out[name] = sorted(toolsets.resolve_toolset(name))
    except Exception as e:  # noqa: BLE001 - golden must capture, not crash
        out[name] = [f"<resolve-error: {e}>"]
print(json.dumps(out, indent=1, sort_keys=True))
"""


def main() -> None:
    outdir = Path(sys.argv[1])
    outdir.mkdir(parents=True, exist_ok=True)
    bench_root = Path(tempfile.gettempdir()) / "hermes-bench"
    sandbox = bench_root / "golden-home"
    fakehome = bench_root / "golden-fakehome"
    for d in ("sessions", "cron", "memories", "skills"):
        (sandbox / d).mkdir(parents=True, exist_ok=True)
    fakehome.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(fakehome),
        "HERMES_HOME": str(sandbox),
        "TZ": "UTC",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONHASHSEED": "0",
        "NO_COLOR": "1",
        "TERM": "dumb",
    }
    out = subprocess.run(
        [PY, "-c", SNIPPET], capture_output=True, text=True, env=env,
        timeout=300, stdin=subprocess.DEVNULL, cwd=str(REPO),
    )
    if out.returncode != 0:
        print("GOLDEN DUMP FAILED:\n" + out.stderr[-3000:])
        sys.exit(1)
    (outdir / "toolsets_golden.json").write_text(out.stdout, encoding="utf-8")
    data = json.loads(out.stdout)
    total = sum(len(v) for v in data.values())
    print(
        f"toolsets_golden.json written: {len(data)} toolsets, "
        f"{total} resolved tool entries"
    )


if __name__ == "__main__":
    main()
