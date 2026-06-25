"""``hermes spend`` / ``oc spend`` command implementation.

Renders per-channel and org-wide monthly token spend produced by
``gateway.spend_tracker``.  Output formats:

- ``table`` (default): tabular view, sorted by total tokens descending.
- ``json``: raw JSONL, one record per line.

Enable data collection by adding to ``~/.hermes/config.yaml``::

    spend_limits:
      enabled: true
"""

from __future__ import annotations

import json
import sys
from typing import Any, Dict, List, Optional

_ORG_SENTINEL = "__org__"


def _fmt_tokens(n: int) -> str:
    """Format token count with comma separators."""
    return f"{n:,}"


def _fmt_cost(usd: float) -> str:
    """Format USD cost."""
    if usd == 0.0:
        return "—"
    if usd < 0.01:
        return f"${usd:.5f}"
    return f"${usd:.4f}"


def _is_org_row(row: Dict[str, Any]) -> bool:
    return row.get("channel_id") == _ORG_SENTINEL and row.get("platform") == _ORG_SENTINEL


def _print_table(
    rows: List[Dict[str, Any]],
    month_key: str,
    config: Any,
    enabled: bool,
) -> None:
    """Print spend data as a fixed-width ASCII table."""
    # Separate org summary from per-channel rows
    org_row = next((r for r in rows if _is_org_row(r)), None)
    channel_rows = [r for r in rows if not _is_org_row(r)]

    print(f"\nMonthly spend — {month_key}\n")

    if org_row:
        print(
            f"  Org total:  {_fmt_tokens(org_row['prompt_tokens'] + org_row['completion_tokens'])} tokens  "
            f"({_fmt_tokens(org_row['prompt_tokens'])} in / {_fmt_tokens(org_row['completion_tokens'])} out)  "
            f"{org_row['turn_count']} turns  est. {_fmt_cost(org_row['est_cost_usd'])}"
        )

        # Show org cap if configured
        if config:
            try:
                from hermes_cli.config import cfg_get
                org_cap = int(cfg_get(config, "spend_limits", "org_monthly_tokens", default=0) or 0)
                if org_cap > 0:
                    used = org_row["prompt_tokens"] + org_row["completion_tokens"]
                    pct = used * 100 / org_cap if org_cap else 0
                    print(f"  Org cap:    {_fmt_tokens(org_cap)} tokens ({pct:.1f}% used)")
            except Exception:
                pass
        print()

    if not channel_rows:
        if not org_row:
            _show_empty_hint(config, enabled)
        return

    # Table header
    headers = ["Platform", "Channel", "Total Tok", "Prompt", "Completion", "Turns", "Est Cost", "Cap%"]
    col_widths = [12, 26, 12, 10, 12, 6, 10, 8]

    def _row_str(cols: List[str]) -> str:
        return "  ".join(f"{c:<{w}}" for c, w in zip(cols, col_widths))

    print(_row_str(headers))
    print("  ".join("-" * w for w in col_widths))

    for row in channel_rows:
        total_tok = row["prompt_tokens"] + row["completion_tokens"]
        cap_pct = _get_cap_pct(row, config)
        print(
            _row_str([
                str(row.get("platform", ""))[:12],
                str(row.get("channel_id", ""))[:26],
                _fmt_tokens(total_tok),
                _fmt_tokens(row["prompt_tokens"]),
                _fmt_tokens(row["completion_tokens"]),
                str(row["turn_count"]),
                _fmt_cost(row["est_cost_usd"]),
                cap_pct,
            ])
        )

    print(f"\n{len(channel_rows)} channel(s) shown.")
    if not enabled:
        print("\n[Note] spend_limits.enabled is false — data above is from previous enabled period(s).")


def _get_cap_pct(row: Dict[str, Any], config: Any) -> str:
    """Return cap usage percentage string for a channel row, or '' if no cap."""
    if not config:
        return ""
    try:
        from hermes_cli.config import cfg_get
        platform = row.get("platform", "")
        channel_id = row.get("channel_id", "")
        per_channel_map = cfg_get(config, "spend_limits", "per_channel_tokens", default={}) or {}
        cap_key = f"{platform}/{channel_id}"
        cap = int(per_channel_map.get(cap_key, 0) or 0)
        if cap <= 0:
            return ""
        total = row["prompt_tokens"] + row["completion_tokens"]
        pct = total * 100 / cap
        return f"{pct:.0f}%"
    except Exception:
        return ""


def _show_empty_hint(config: Any, enabled: bool) -> None:
    if not enabled:
        print(
            "No spend data found.\n\n"
            "Spend tracking is currently DISABLED. Enable it by adding to\n"
            "~/.hermes/config.yaml:\n\n"
            "    spend_limits:\n"
            "      enabled: true\n\n"
            "Then restart the gateway and run `hermes spend` after some interactions."
        )
    else:
        print("No spend data found for this month yet.")


def run_spend_command(args) -> None:
    """Entry point called by ``cmd_spend`` in ``main.py``."""
    try:
        from gateway.spend_tracker import monthly_totals
        from hermes_cli.config import read_raw_config, cfg_get
    except ImportError as exc:
        print(f"[spend] Import error: {exc}", file=sys.stderr)
        sys.exit(1)

    config: Optional[Any] = None
    try:
        config = read_raw_config()
    except Exception:
        pass

    enabled = False
    if config:
        try:
            enabled = bool(cfg_get(config, "spend_limits", "enabled", default=False))
        except Exception:
            pass

    month_key = getattr(args, "month", None) or None
    fmt = getattr(args, "format", "table") or "table"

    # Validate month format
    if month_key:
        import re
        if not re.match(r"^\d{4}-\d{2}$", month_key):
            print(f"[spend] Invalid --month format: {month_key!r}. Use YYYY-MM.", file=sys.stderr)
            sys.exit(1)

    rows = monthly_totals(config=config, month_key=month_key)

    # Determine display month
    if month_key:
        display_month = month_key
    else:
        from datetime import datetime, timezone
        display_month = datetime.now(timezone.utc).strftime("%Y-%m")

    if fmt == "json":
        for row in rows:
            print(json.dumps(row, ensure_ascii=False))
        return

    _print_table(rows, display_month, config, enabled)
