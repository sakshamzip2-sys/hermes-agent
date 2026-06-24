"""``oc spend`` / ``hermes spend`` subcommand parser.

Read-only view of the per-channel and org-wide monthly token spend counters
written by ``gateway.spend_tracker``.

Usage examples::

    hermes spend                         Current month table (all channels)
    hermes spend --month 2026-05         A specific past month
    hermes spend --format json           Raw JSON output (one object per line)

Enable spend tracking by adding to ~/.hermes/config.yaml::

    spend_limits:
      enabled: true
"""

from __future__ import annotations

import argparse
from typing import Callable


def build_spend_parser(subparsers: argparse._SubParsersAction, *, cmd_spend: Callable) -> None:
    """Attach the ``spend`` subcommand to ``subparsers``."""
    p = subparsers.add_parser(
        "spend",
        help="View per-channel / org monthly token spend and limits",
        description=(
            "Read the per-channel and org-wide monthly spend counters recorded by the gateway. "
            "Requires spend_limits.enabled: true in config.yaml to collect data."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
Examples:
    hermes spend                         Show current month (table view)
    hermes spend --month 2026-05         Show a specific past month
    hermes spend --format json           Raw JSON output (one object per line)

Enable spend tracking by adding to ~/.hermes/config.yaml:
    spend_limits:
      enabled: true
      org_monthly_tokens: 5000000          # optional hard cap
      enforce: false                       # warn only (default); true = block turns
""",
    )
    p.add_argument(
        "--month",
        metavar="YYYY-MM",
        default=None,
        help="Month to show (default: current month). Format: YYYY-MM.",
    )
    p.add_argument(
        "--format",
        choices=["table", "json"],
        default="table",
        metavar="FMT",
        help="Output format: 'table' (default) or 'json' (one JSON object per line).",
    )
    p.set_defaults(func=cmd_spend)
