"""``oc audit`` / ``hermes audit`` subcommand parser.

Provides read-only access to the append-only AI action audit log written by
``gateway.audit_logger``.

Usage examples::

    hermes audit                          Last 50 records (table view)
    hermes audit --since 1h               Records from the last hour
    hermes audit --since 2026-06-24       Records since that date
    hermes audit --platform telegram      Filter by platform
    hermes audit --channel -1001234       Filter by channel_id substring
    hermes audit --user alice             Filter by user_id or user_name
    hermes audit --limit 200              Override default limit
    hermes audit --format json            Raw JSONL output
"""

from __future__ import annotations

import argparse
from typing import Callable


def build_audit_parser(subparsers: argparse._SubParsersAction, *, cmd_audit: Callable) -> None:
    """Attach the ``audit`` subcommand to ``subparsers``."""
    audit_parser = subparsers.add_parser(
        "audit",
        help="View the AI action audit log",
        description=(
            "Read the append-only audit log of AI actions. "
            "Requires audit.enabled: true in config.yaml to collect records."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
Examples:
    hermes audit                          Show last 50 audit records (table)
    hermes audit --since 1h               Records from the last hour
    hermes audit --since 30m              Records from the last 30 minutes
    hermes audit --since 2026-06-24       Records since a specific date
    hermes audit --platform telegram      Filter by platform name
    hermes audit --channel -1001234       Filter by channel_id substring
    hermes audit --user alice             Filter by user_id or user_name
    hermes audit --limit 200              Show up to 200 records
    hermes audit --format json            Raw JSON output (one object per line)

Enable audit logging by adding to ~/.hermes/config.yaml:
    audit:
      enabled: true
""",
    )
    audit_parser.add_argument(
        "--since",
        metavar="TIME",
        default=None,
        help=(
            "Show records at or after TIME. "
            "Accepts relative durations (1h, 30m, 2d) or ISO-8601 timestamps."
        ),
    )
    audit_parser.add_argument(
        "--platform",
        metavar="NAME",
        default=None,
        help="Filter by platform name (substring match, case-insensitive). E.g. telegram, slack.",
    )
    audit_parser.add_argument(
        "--channel",
        metavar="ID",
        default=None,
        help="Filter by channel_id (substring match).",
    )
    audit_parser.add_argument(
        "--user",
        metavar="ID_OR_NAME",
        default=None,
        help="Filter by user_id or user_name (substring match).",
    )
    audit_parser.add_argument(
        "--limit",
        "-n",
        type=int,
        default=50,
        metavar="N",
        help="Maximum number of records to show, newest-first (default: 50).",
    )
    audit_parser.add_argument(
        "--format",
        choices=["table", "json"],
        default="table",
        metavar="FMT",
        help="Output format: 'table' (default) or 'json' (one JSON object per line).",
    )
    audit_parser.set_defaults(func=cmd_audit)
