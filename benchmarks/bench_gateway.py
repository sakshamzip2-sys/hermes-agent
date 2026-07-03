#!/usr/bin/env python3
"""Gateway boot + latency benchmark, fully sandboxed.

Boots `hermes_cli.main gateway run` with HERMES_HOME pointed at a throwaway
sandbox (no credentials, no adapters configured, no outbound LLM calls),
measures boot-to-ready, /health latency percentiles, an authorized
model_availability latency, throughput at concurrency 8, and process RSS.

Usage: .venv/bin/python benchmarks/bench_gateway.py <outdir> [port]
"""
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PY = str(REPO / ".venv" / "bin" / "python")


def get(url: str, headers: dict | None = None, timeout: float = 5.0):
    req = urllib.request.Request(url, headers=headers or {})
    t = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            return time.perf_counter() - t, r.status, body
    except urllib.error.HTTPError as e:
        return time.perf_counter() - t, e.code, e.read()
    except Exception as e:  # noqa: BLE001 - benchmark probe, not prod path
        return time.perf_counter() - t, None, str(e).encode()


def pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    i = max(0, min(len(xs) - 1, int(round(p / 100 * len(xs) + 0.5)) - 1))
    return xs[i]


def main() -> None:
    outdir = Path(sys.argv[1])
    outdir.mkdir(parents=True, exist_ok=True)
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 8653
    # Sandboxes live OUTSIDE the repo (first boot provisions skill packs into
    # HERMES_HOME; that must never land in the worktree). Reusing the same
    # sandbox across runs measures a warm boot; delete it for first-boot.
    bench_root = Path(sys.argv[3]) if len(sys.argv) > 3 else (
        Path(tempfile.gettempdir()) / "hermes-bench"
    )
    sandbox = bench_root / "gw-home"
    fakehome = bench_root / "gw-fakehome"
    for d in ("sessions", "cron", "memories", "skills"):
        (sandbox / d).mkdir(parents=True, exist_ok=True)
    fakehome.mkdir(parents=True, exist_ok=True)

    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(fakehome),
        "HERMES_HOME": str(sandbox),
        "API_SERVER_KEY": "bench-key",
        "API_SERVER_HOST": "127.0.0.1",
        "API_SERVER_PORT": str(port),
        "TZ": "UTC",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "NO_COLOR": "1",
        "TERM": "dumb",
    }

    logf = open(outdir / "gateway_boot.log", "wb")
    t0 = time.perf_counter()
    # Run from the sandbox, NOT the repo: the gateway/CLI can write a default
    # cli-config.yaml into its cwd, which would pollute the worktree (and leak
    # into tests that read the repo-root cli-config.yaml). The editable install
    # resolves hermes modules regardless of cwd.
    proc = subprocess.Popen(
        [PY, "-m", "hermes_cli.main", "gateway", "run"],
        env=env, stdout=logf, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL, cwd=str(bench_root),
    )
    base = f"http://127.0.0.1:{port}"
    ready = None
    while time.perf_counter() - t0 < 180:
        if proc.poll() is not None:
            break
        _, code, _ = get(base + "/health", timeout=1)
        if code == 200:
            ready = time.perf_counter() - t0
            break
        time.sleep(0.05)

    result: dict = {
        "boot_to_ready_s": round(ready, 3) if ready else None,
        "proc_exited_early": proc.poll(),
    }

    p = None
    if ready:
        try:
            import psutil

            p = psutil.Process(proc.pid)
            rss = p.memory_info().rss
            for child in p.children(recursive=True):
                rss += child.memory_info().rss
            result["rss_after_ready_mb"] = round(rss / 1e6, 1)
        except Exception as e:  # noqa: BLE001
            result["rss_error"] = str(e)

        lats = [get(base + "/health")[0] for _ in range(200)]
        result["health_ms"] = {
            "p50": round(pct(lats, 50) * 1000, 2),
            "p95": round(pct(lats, 95) * 1000, 2),
            "p99": round(pct(lats, 99) * 1000, 2),
        }

        for hdr in (
            {"Authorization": "Bearer bench-key"},
            {"X-API-Key": "bench-key"},
        ):
            _, code, body = get(base + "/v1/oc/model_availability", headers=hdr)
            if code == 200:
                result["model_availability_auth_header"] = next(iter(hdr))
                lats2 = [
                    get(base + "/v1/oc/model_availability", headers=hdr)[0]
                    for _ in range(50)
                ]
                result["model_availability_ms"] = {
                    "p50": round(pct(lats2, 50) * 1000, 2),
                    "p95": round(pct(lats2, 95) * 1000, 2),
                }
                (outdir / "model_availability_body.json").write_bytes(body)
                break
        else:
            result["model_availability_auth_header"] = f"failed:{code}"

        allts: list[float] = []
        lock = threading.Lock()

        def worker() -> None:
            ts = [get(base + "/health")[0] for _ in range(50)]
            with lock:
                allts.extend(ts)

        t1 = time.perf_counter()
        threads = [threading.Thread(target=worker) for _ in range(8)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        wall = time.perf_counter() - t1
        result["health_conc8"] = {
            "reqs": 400,
            "wall_s": round(wall, 2),
            "rps": round(400 / wall, 1),
            "p95_ms": round(pct(allts, 95) * 1000, 2),
        }
        try:
            if p is not None:
                rss = p.memory_info().rss
                for child in p.children(recursive=True):
                    rss += child.memory_info().rss
                result["rss_after_load_mb"] = round(rss / 1e6, 1)
        except Exception:  # noqa: BLE001
            pass

    proc.send_signal(signal.SIGTERM)
    try:
        proc.wait(timeout=20)
    except subprocess.TimeoutExpired:
        proc.kill()
    logf.close()

    (outdir / "gateway_bench.json").write_text(
        json.dumps(result, indent=2), encoding="utf-8"
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
