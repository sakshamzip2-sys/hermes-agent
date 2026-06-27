"""``oc peers`` — manage remote OpenComputer peers for delegation.

Subcommands:
    oc peers add <name> --base-url URL --token-env ENV [--capabilities a,b,c]
        Register (or replace) a peer. ``--token-env`` is the NAME of an env var
        holding the peer's bearer token, never the token itself.
    oc peers list
        Show configured peers (name, base_url, token_env, capabilities) and
        whether each peer's token env var is currently set.
    oc peers ping <name>
        Send a tiny prompt to the peer's existing api_server to check reach.
    oc peers remove <name>
        Delete a peer.

Peers persist to ``config.yaml`` under ``federation.peers``. With no peers
configured the ``federation`` key is absent and the delegate_remote tool never
appears, so behavior is identical to a stock install.
"""

from __future__ import annotations

import os
from typing import List, Optional


def setup(subparser) -> None:
    sub = subparser.add_subparsers(dest="peers_command", metavar="<command>")

    p_add = sub.add_parser("add", help="Register (or replace) a remote peer")
    p_add.add_argument("name", help="Short peer name (e.g. worker-a)")
    p_add.add_argument("--base-url", required=True,
                       help="Remote api_server base URL (e.g. http://10.0.0.5:8642)")
    p_add.add_argument("--token-env", required=True,
                       help="NAME of the env var holding the peer's bearer token")
    p_add.add_argument("--capabilities", default=None,
                       help="Comma-separated advisory capability tags")

    sub.add_parser("list", help="List configured peers")

    p_ping = sub.add_parser("ping", help="Check that a peer is reachable")
    p_ping.add_argument("name", help="Peer name to ping")
    p_ping.add_argument("--timeout", type=int, default=20, help="Seconds (default 20)")

    p_rm = sub.add_parser("remove", help="Remove a peer")
    p_rm.add_argument("name", help="Peer name to remove")


def _capabilities(args) -> List[str]:
    raw = getattr(args, "capabilities", None)
    if not raw:
        return []
    return [c.strip() for c in raw.split(",") if c.strip()]


def _cmd_add(args) -> int:
    from . import store

    try:
        peer = store.add_peer(
            name=args.name,
            base_url=args.base_url,
            token_env=args.token_env,
            capabilities=_capabilities(args),
        )
    except ValueError as exc:
        print(f"error: {exc}")
        return 2
    caps = ", ".join(peer["capabilities"]) or "(none)"
    print(f"added peer '{peer['name']}' -> {peer['base_url']}")
    print(f"  token_env: {peer['token_env']}   capabilities: {caps}")
    if not os.environ.get(peer["token_env"]):
        print(f"  note: env var {peer['token_env']} is not set yet; "
              f"export it before delegating.")
    return 0


def _cmd_list(args) -> int:
    from . import store

    peers = store.list_peers()
    if not peers:
        print("no peers configured. Add one with: oc peers add <name> "
              "--base-url URL --token-env ENV")
        return 0
    print(f"=== peers ({len(peers)}) ===")
    for p in peers:
        caps = ", ".join(p.get("capabilities") or []) or "(none)"
        token_env = p.get("token_env", "")
        token_state = "set" if os.environ.get(token_env) else "UNSET"
        print(f"  {p.get('name')}: {p.get('base_url')}")
        print(f"     token_env: {token_env} [{token_state}]   capabilities: {caps}")
    return 0


def _cmd_ping(args) -> int:
    from . import delegate, store

    peer = store.get_peer(args.name)
    if not peer:
        print(f"error: unknown peer '{args.name}'")
        return 2
    result = delegate.delegate_remote(
        peer, task="ping", timeout=getattr(args, "timeout", 20))
    if result.get("ok"):
        print(f"ok: {args.name} reachable")
        return 0
    print(f"unreachable: {args.name}: {result.get('error')}")
    return 1


def _cmd_remove(args) -> int:
    from . import store

    if store.remove_peer(args.name):
        print(f"removed peer '{args.name}'")
        return 0
    print(f"error: no peer named '{args.name}'")
    return 2


def handle(args) -> int:
    cmd = getattr(args, "peers_command", None)
    if cmd == "add":
        return _cmd_add(args)
    if cmd == "list":
        return _cmd_list(args)
    if cmd == "ping":
        return _cmd_ping(args)
    if cmd == "remove":
        return _cmd_remove(args)
    print("usage: oc peers <add|list|ping|remove> ...")
    return 2
