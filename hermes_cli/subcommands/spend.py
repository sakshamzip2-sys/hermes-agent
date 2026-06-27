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


def _print_usd_caps_section(args) -> None:
    """Append a hard USD budget-cap summary to ``hermes spend`` output.

    Shows session / day / month USD spend vs the configured caps and the
    remaining headroom.  Prints nothing (zero behavior change) when no USD
    cap is configured.  NEVER raises — a reporting hiccup must not break the
    command.
    """
    try:
        from gateway.spend_tracker import read_usd_caps, usd_window_totals
        from hermes_cli.config import read_raw_config
    except Exception:
        return

    try:
        config = read_raw_config()
    except Exception:
        config = None

    caps = read_usd_caps(config)
    if not caps:
        return

    try:
        totals = usd_window_totals(config)
    except Exception:
        totals = {"day_usd": 0.0, "month_usd": 0.0}

    day_usd = float(totals.get("day_usd", 0.0) or 0.0)
    month_usd = float(totals.get("month_usd", 0.0) or 0.0)

    print("\nHard USD budget caps (loop brake):")

    def _cap_line(label: str, spent: float, cap: float) -> None:
        if cap <= 0:
            return
        remaining = cap - spent
        print(
            f"  {label:<9} ${spent:.4f} / ${cap:.2f}  "
            f"(remaining ${remaining:.2f})"
        )

    # Session spend is per-agent-run, so it is not reconstructable from the
    # persisted ledger here; show 0 with full headroom for the configured cap.
    _cap_line("session:", 0.0, float(caps.get("session_max_usd", 0.0)))
    _cap_line("day:", day_usd, float(caps.get("daily_max_usd", 0.0)))
    _cap_line("month:", month_usd, float(caps.get("monthly_max_usd", 0.0)))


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
      org_monthly_tokens: 5000000          # optional hard token cap
      enforce: false                       # warn only (default); true = block turns

Hard USD budget caps (Loop-Engineering money brake) HALT the agent loop the
moment the running session/day/month dollar spend reaches a cap:
    spend_limits:
      session_max_usd: 5.00                # halt one agent run at $5
      daily_max_usd:   20.00               # halt once today's spend hits $20
      monthly_max_usd: 200.00              # halt once this month's spend hits $200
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
    def _cmd_spend_with_usd(args, _orig=cmd_spend):
        # Render the existing token table first, then append the USD-cap brake
        # summary. The USD section is a no-op when no USD cap is configured, so
        # the default output is byte-for-byte unchanged.
        _orig(args)
        _print_usd_caps_section(args)

    p.set_defaults(func=_cmd_spend_with_usd)
