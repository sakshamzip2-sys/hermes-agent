"""``oc bundles`` / ``hermes bundles`` subcommand parser.

Read-only view of the channel access bundles (per-channel compartments) resolved
from ``channel_access_bundles`` in config.yaml by ``gateway.bundle_resolver``.
"""

from __future__ import annotations

import argparse
from typing import Callable


def build_bundles_parser(subparsers: argparse._SubParsersAction, *, cmd_bundles: Callable) -> None:
    """Attach the ``bundles`` subcommand to ``subparsers``."""
    parser = subparsers.add_parser(
        "channel-bundles",
        aliases=["cab"],
        help="List channel access bundles (per-channel compartments)",
        description=(
            "Show configured channel_access_bundles: the per-channel system "
            "prompt, skills, toolsets, and profile that govern each channel. "
            "Read-only."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
Examples:
    hermes channel-bundles                     List all configured bundles (table)
    hermes channel-bundles --channel C0ENG01   Show the resolved bundle for a channel
    hermes channel-bundles --format json       Raw JSON output  (alias: cab)

Configure in ~/.hermes/config.yaml:
    channel_access_bundles:
      - name: engineering
        channel_ids: [C0ENG01, C0ENG02]
        system_prompt: "You are the engineering assistant."
        allowed_skills: [git-basics]
        allowed_toolsets: [web, vision]
        profile_slug: coding
""",
    )
    parser.add_argument(
        "--channel",
        metavar="ID",
        default=None,
        help="Show the single resolved bundle for this channel_id.",
    )
    parser.add_argument(
        "--format",
        choices=["table", "json"],
        default="table",
        metavar="FMT",
        help="Output format: 'table' (default) or 'json'.",
    )
    parser.set_defaults(func=cmd_bundles)
