"""Peer persistence for oc_peers — a thin reader/writer over ``config.yaml``.

Peers live under the ``federation.peers`` key as a list of dicts::

    federation:
      peers:
        - name: worker-a
          base_url: http://10.0.0.5:8642      # a remote OpenComputer api_server
          token_env: WORKER_A_TOKEN           # NAME of the env var holding the bearer token
          capabilities: [coding, research]    # advisory tags, optional

The token itself is NEVER stored here — only the *name* of the env var that
holds it, so config.yaml stays free of secrets. ``federation`` is absent by
default, so an unconfigured install behaves exactly as before.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional


def _raw_config() -> Dict[str, Any]:
    from hermes_cli import config as _cfg

    return _cfg.read_raw_config()


def list_peers() -> List[Dict[str, Any]]:
    """Return the configured peers (possibly empty). Only well-formed dicts."""
    raw = _raw_config()
    fed = raw.get("federation")
    if not isinstance(fed, dict):
        return []
    peers = fed.get("peers")
    if not isinstance(peers, list):
        return []
    return [p for p in peers if isinstance(p, dict) and p.get("name")]


def peers_configured() -> bool:
    """True iff at least one peer is configured. Drives the tool's service gate.

    Kept dependency-free and exception-safe: any failure to read config means
    "no peers", so the delegate_remote tool stays ABSENT rather than crashing
    the tool-definition pass.
    """
    try:
        return len(list_peers()) > 0
    except Exception:
        return False


def get_peer(name: str) -> Optional[Dict[str, Any]]:
    """Return the peer with *name*, or None."""
    name = (name or "").strip()
    for p in list_peers():
        if p.get("name") == name:
            return p
    return None


def save_peers(peers: List[Dict[str, Any]]) -> None:
    """Persist *peers* to ``federation.peers`` in config.yaml.

    Reads the current raw config, replaces only ``federation.peers``, and
    writes it back through the canonical ``save_config`` pipeline so every
    other setting is preserved untouched.
    """
    from hermes_cli import config as _cfg

    raw = _cfg.read_raw_config()
    fed = raw.get("federation")
    if not isinstance(fed, dict):
        fed = {}
    fed["peers"] = list(peers)
    raw["federation"] = fed
    _cfg.save_config(raw)


def add_peer(
    name: str,
    base_url: str,
    token_env: str,
    capabilities: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Add or replace a peer by name. Returns the stored peer dict.

    Raises ValueError on missing required fields.
    """
    name = (name or "").strip()
    base_url = (base_url or "").strip()
    token_env = (token_env or "").strip()
    if not name:
        raise ValueError("peer name is required")
    if not base_url:
        raise ValueError("base_url is required")
    if not token_env:
        raise ValueError("token_env (the NAME of the env var) is required")

    entry: Dict[str, Any] = {
        "name": name,
        "base_url": base_url,
        "token_env": token_env,
        "capabilities": list(capabilities or []),
    }
    peers = [p for p in list_peers() if p.get("name") != name]
    peers.append(entry)
    save_peers(peers)
    return entry


def remove_peer(name: str) -> bool:
    """Remove the peer with *name*. Returns True if one was removed."""
    name = (name or "").strip()
    peers = list_peers()
    kept = [p for p in peers if p.get("name") != name]
    if len(kept) == len(peers):
        return False
    save_peers(kept)
    return True
