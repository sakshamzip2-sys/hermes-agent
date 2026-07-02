# Production VM observations (read-only), 2026-07-02 15:32 IST

Collected via SSH over Tailscale, observation only. No mutations performed.

## Maya (100.124.164.84), flagship
- uptime 5 days 6:29, load avg 0.62 / 0.85 / 0.86
- RAM 15613 MB total, 4833 used, 10780 available; swap 81 MB used of 7167
- disk / 150G, 39G used (27%)
- gateway process: /usr/bin/python3 -m hermes_cli.main gateway run --replace, RSS 217448 KB (~217 MB), 4.7% CPU, process age ~16.5 min (recently restarted)
- co-located Honcho stack: fastapi run src/main.py RSS ~345 MB + src.deriver RSS ~332 MB (largest consumers on box)
- MCP sidecars: unipile (~59 MB), bolna (~58 MB)
- running units of interest: cloudflared.service, hermes-gateway.service, oc-open-design.service
- Python 3.12.3, system dist-packages install (no venv)
- skills: 117 top-level entries in /root/.hermes/skills, 130 MB total
- agent profiles: deep-research, finance, knowledge-work, legal, marketing, security (plus main)
- localhost latency, GET /health: 4.6, 3.7, 2.9, 2.8, 2.7 ms (all 200)
- localhost latency, GET /v1/oc/model_availability without auth: 5.7, 4.2, 5.7 ms (all 401, auth rejection is cheap)

## LMI (100.119.37.107), spot check
- uptime 6 days 4:16, load 0.53 / 0.40 / 0.41
- RAM 3819 MB total, 2563 used, only 1256 available
- skills: 117

## Sameeksha (100.87.192.67), spot check
- uptime 25 days, load 0.61 / 0.24 / 0.18
- RAM 3819 MB total, 2851 used, only 968 available
- skills: 115

Note: the two smaller VMs run 3.8 GB RAM with roughly 1 GB headroom. Gateway RSS (~217 MB on Maya) is a material fraction of capacity there; memory-footprint findings have direct capacity value.

## Interpretation for the mission
- Box is not CPU or RAM saturated at idle; trivial endpoints are single-digit ms locally. The optimization targets are therefore: process startup cost, per-request hot-path work under real agent load, token/cost waste on the LLM path, RSS footprint, and CI/test wall-clock. Not raw endpoint latency at idle.
- Gateway process restarted recently; long-horizon RSS growth could not be observed in this snapshot (flagged for the resilience investigation area as a code-level question: unbounded caches, listener leaks).
