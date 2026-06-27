"""oc_peers — minimal, opt-in peer delegation for OpenComputer v2.

Lets one OpenComputer hand a subtask to a named *remote* OpenComputer over that
peer's EXISTING api_server (``POST /v1/chat/completions``). It is deliberately
NOT a federated mesh: there is no new protocol, no registry server, and no new
core tool. Peers are declared in ``config.yaml`` under ``federation.peers`` and
the single ``delegate_remote`` tool is service-gated — it is ABSENT from the
model's schema until at least one peer is configured, so the core narrow-waist
is untouched on a stock install (default = exact current behavior).

  * ``oc peers add|list|ping|remove`` — manage peers (see ``cli.py``).
  * ``delegate_remote(peer, task)`` — POST the subtask to the peer (see
    ``delegate.py``); only registered when ``store.peers_configured()`` is True.

Secrets never live in config: a peer stores ``token_env`` (the NAME of an env
var), and the bearer token is read from that env var at call time.
"""

from __future__ import annotations

import json
import logging

logger = logging.getLogger("hermes.plugins.oc_peers")

DELEGATE_REMOTE_SCHEMA = {
    "name": "delegate_remote",
    "description": (
        "Delegate a self-contained subtask to a named REMOTE OpenComputer peer "
        "over its existing api_server, and return the remote result. Use this "
        "only for work that benefits from a different machine or a peer with a "
        "capability this host lacks (e.g. a GPU box, a differently-provisioned "
        "agent); for ordinary in-process subtasks prefer a local subagent. The "
        "peer must already be configured via `oc peers add`; call `peers` "
        "tooling or ask the user if you do not know the peer name."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "peer": {
                "type": "string",
                "description": "Name of a configured peer (see `oc peers list`).",
            },
            "task": {
                "type": "string",
                "description": "The subtask prompt to run on the remote peer.",
            },
            "model": {
                "type": "string",
                "description": "Optional model id to request on the peer (the peer "
                               "may use its own default if omitted).",
            },
        },
        "required": ["peer", "task"],
    },
}


def _peers_configured() -> bool:
    """Service gate: the tool only appears when >=1 peer is configured."""
    from . import store

    return store.peers_configured()


def _delegate_remote_handler(args, **_kwargs) -> str:
    from . import delegate

    result = delegate.delegate_remote(
        peer=args.get("peer", ""),
        task=args.get("task", ""),
        model=args.get("model"),
    )
    return json.dumps(result)


def _cli_setup(subparser) -> None:
    from . import cli

    cli.setup(subparser)


def _cli_handle(args) -> int:
    from . import cli

    return cli.handle(args)


def register(ctx) -> None:
    """Plugin entry point: register the ``peers`` CLI and ``delegate_remote``.

    The tool carries ``check_fn=_peers_configured`` so it is filtered out of the
    model's tool definitions whenever no peers are configured — zero footprint
    on the narrow waist when the feature is unused.
    """
    try:
        ctx.register_cli_command(
            "peers",
            help="Manage remote OpenComputer peers for delegation",
            setup_fn=_cli_setup,
            handler_fn=_cli_handle,
            description="Add/list/ping/remove remote peers (config.yaml federation.peers)",
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("oc_peers: could not register CLI command: %s", exc)

    try:
        ctx.register_tool(
            name="delegate_remote",
            toolset="remote_delegation",
            schema=DELEGATE_REMOTE_SCHEMA,
            handler=_delegate_remote_handler,
            check_fn=_peers_configured,
            description="Delegate a subtask to a configured remote OpenComputer peer.",
            emoji="\U0001f517",  # 🔗
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("oc_peers: could not register delegate_remote tool: %s", exc)

    logger.debug("oc_peers plugin registered")
