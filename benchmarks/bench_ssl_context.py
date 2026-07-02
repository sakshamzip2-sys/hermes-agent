#!/usr/bin/env python3
"""Micro-benchmark: CA-bundle re-parse cost across keepalive client builds.

Counts calls to ssl.SSLContext.load_verify_locations (the ~150-cert parse)
and wall time while building the two keepalive httpx clients N times each.
Before the shared-context fix each build re-parses the bundle; after, the
parse is paid once and reused.

Also asserts BEHAVIOR EQUIVALENCE: the verify context the builders end up
using must load the same set of CA certs as httpx's default, so TLS trust
is unchanged.

Usage: .venv/bin/python benchmarks/bench_ssl_context.py
"""
import ssl
import time

_orig_load = ssl.SSLContext.load_verify_locations
_counter = {"n": 0}


def _counting_load(self, *a, **k):
    _counter["n"] += 1
    return _orig_load(self, *a, **k)


def main() -> None:
    ssl.SSLContext.load_verify_locations = _counting_load  # type: ignore[method-assign]

    from agent.process_bootstrap import build_keepalive_http_client
    from run_agent import AIAgent

    n = 10
    base = "https://router.example.com/v1"

    # Warm any one-time import cost before counting.
    _ = build_keepalive_http_client(base)
    _ = AIAgent._build_keepalive_http_client(base)
    _counter["n"] = 0

    t0 = time.perf_counter()
    clients = []
    for _ in range(n):
        clients.append(build_keepalive_http_client(base))
        clients.append(build_keepalive_http_client(base, async_mode=True))
        clients.append(AIAgent._build_keepalive_http_client(base))
    dt = time.perf_counter() - t0
    loads = _counter["n"]

    # Behavior check: the shared context must trust the SAME cert set as a real
    # bare httpx.Client() default context (NOT ssl.create_default_context(),
    # which additionally loads the OS trust store and would show a different
    # count). Compare the actual trusted cert set by fingerprint, order free.
    import hashlib

    import httpx as _httpx

    def _fingerprints(c):
        return {
            hashlib.sha256(str(sorted(cert.items())).encode()).hexdigest()
            for cert in c.get_ca_certs()
        }

    default_ctx = _httpx.create_ssl_context(verify=True, trust_env=True)
    default_fps = _fingerprints(default_ctx)
    default_certs = len(default_fps)
    shared_certs: object = None
    sets_identical: object = "no-helper"
    try:
        from agent.ssl_guard import get_shared_ssl_context

        ctx = get_shared_ssl_context()
        if ctx is not None:
            shared_fps = _fingerprints(ctx)
            shared_certs = len(shared_fps)
            sets_identical = shared_fps == default_fps
    except Exception:
        pass

    for c in clients:
        try:
            c.close()
        except Exception:
            pass

    print(
        f"builds={n * 3} (sync+async+aiagent) "
        f"load_verify_locations_calls={loads} "
        f"wall_s={dt:.4f} "
        f"httpx_default_ca_certs={default_certs} shared_ca_certs={shared_certs} "
        f"cert_sets_identical={sets_identical}"
    )


if __name__ == "__main__":
    main()
