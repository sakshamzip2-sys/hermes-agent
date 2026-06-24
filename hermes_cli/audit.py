"""``hermes audit`` / ``oc audit`` command implementation.

Renders the append-only AI action audit log produced by
``gateway.audit_logger``.  Output formats:

- ``table`` (default): tabular view with truncated columns, newest-first.
- ``json``: raw JSONL, one record per line, newest-first.

Enable audit collection by adding to ``~/.hermes/config.yaml``::

    audit:
      enabled: true
"""

from __future__ import annotations

import json
import sys
from typing import Any, Dict, List


def _truncate(value: Any, max_len: int = 30) -> str:
    """Return a string representation, truncated to ``max_len`` chars."""
    s = str(value) if value is not None else ""
    if len(s) > max_len:
        return s[: max_len - 1] + "…"
    return s


def _format_tools(tool_calls: List[Dict[str, Any]]) -> str:
    """Return a compact summary of tool calls, e.g. ``terminal, web_search``."""
    names = [tc.get("name") or "?" for tc in tool_calls]
    if not names:
        return ""
    summary = ", ".join(names)
    if len(summary) > 35:
        summary = summary[:34] + "…"
    return summary


def _print_table(records: List[Dict[str, Any]]) -> None:
    """Print records as a fixed-width ASCII table."""
    headers = ["Timestamp", "Platform", "User", "Session", "Profile", "Model", "In", "Out", "ms", "Tools", "OK"]
    col_widths = [24, 10, 14, 14, 12, 22, 6, 6, 6, 36, 3]

    def _row_str(cols: List[str]) -> str:
        return "  ".join(f"{c:<{w}}" for c, w in zip(cols, col_widths))

    sep = "  ".join("-" * w for w in col_widths)
    print(_row_str(headers))
    print(sep)

    for rec in records:
        ts = _truncate(rec.get("ts_iso", ""), 24)
        platform = _truncate(rec.get("platform", ""), 10)
        user = _truncate(rec.get("user_name") or rec.get("user_id") or "", 14)
        sess = _truncate(rec.get("session_id", ""), 14)
        profile = _truncate(rec.get("profile_slug", ""), 12)
        model = _truncate(rec.get("model", ""), 22)
        p_tok = str(rec.get("prompt_tokens") or 0)
        c_tok = str(rec.get("completion_tokens") or 0)
        dur = str(rec.get("duration_ms") or 0)
        tools = _truncate(_format_tools(rec.get("tool_calls") or []), 36)
        ok_flag = "✓" if rec.get("ok", True) else "✗"
        print(_row_str([ts, platform, user, sess, profile, model, p_tok, c_tok, dur, tools, ok_flag]))


def run_audit_command(args) -> None:
    """Entry point called by ``cmd_audit`` in ``main.py``."""
    try:
        from gateway.audit_logger import read_audit
        from hermes_cli.config import read_raw_config
    except ImportError as exc:
        print(f"[audit] Import error: {exc}", file=sys.stderr)
        sys.exit(1)

    config = None
    try:
        config = read_raw_config()
    except Exception:
        pass

    since = getattr(args, "since", None)
    platform = getattr(args, "platform", None)
    channel = getattr(args, "channel", None)
    user = getattr(args, "user", None)
    limit = getattr(args, "limit", 50) or 50
    fmt = getattr(args, "format", "table") or "table"

    records = read_audit(
        since=since,
        platform=platform,
        channel=channel,
        user=user,
        limit=limit,
        config=config,
    )

    if not records:
        if fmt == "json":
            pass  # empty — print nothing
        else:
            _show_empty_hint(config)
        return

    if fmt == "json":
        for rec in records:
            print(json.dumps(rec, ensure_ascii=False))
    else:
        _print_table(records)
        print(f"\n{len(records)} record(s) shown (newest-first).")


def _show_empty_hint(config: Any) -> None:
    """Print a helpful message when no records are found."""
    enabled = False
    try:
        from hermes_cli.config import cfg_get
        enabled = bool(cfg_get(config, "audit", "enabled", default=False))
    except Exception:
        pass

    if not enabled:
        print(
            "No audit records found.\n\n"
            "Audit logging is currently DISABLED. Enable it by adding to\n"
            "~/.hermes/config.yaml:\n\n"
            "    audit:\n"
            "      enabled: true\n\n"
            "Then restart the gateway and run `hermes audit` after some interactions."
        )
    else:
        from gateway.audit_logger import _default_log_path
        log_path = _default_log_path()
        print(f"No audit records found (log: {log_path}).")
