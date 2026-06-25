"""
Append-only audit log for OpenComputer AI actions.

One JSONL record is written per completed agent turn, capturing who asked
what on which platform/channel, which tools were called, and token costs.

Schema (one JSON object per line)::

    {
      "ts_iso":           "2026-06-24T12:34:56.789Z",
      "platform":         "telegram",
      "workspace_id":     "",
      "channel_id":       "-100123456789",
      "user_id":          "987654321",
      "user_name":        "alice",
      "session_id":       "sess_abc123",
      "profile_slug":     "coding",        # "" when the default agent answered
      "model":            "claude-sonnet-4-6",
      "prompt_tokens":    1024,
      "completion_tokens": 256,
      "est_cost_usd":     null,            # null — cost info not available yet
      "tool_calls":       [{"name": "terminal", "redacted_args": {"cmd": "..."}}],
      "duration_ms":      1234,
      "ok":               true,
      "error":            null
    }

Writer contract
---------------
- ``record()`` NEVER raises; any internal error is logged at WARNING level.
- Creates the log file (and parent dirs) on first write.
- Path defaults to ``~/.hermes/audit.log.jsonl``; override via
  ``config.yaml`` key ``audit.log_path``.

Reader API
----------
``read_audit(since, platform, channel, user, limit)`` returns matching
records as a list of dicts, newest-first.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Secrets pattern — redact values whose key names look like credentials
# ---------------------------------------------------------------------------
_SECRET_KEY_RE = re.compile(
    r"(api.?key|secret|token|password|passwd|pwd|credential|auth)",
    re.IGNORECASE,
)
_SECRET_VALUE_RE = re.compile(
    r"""
      (?:sk-[A-Za-z0-9_-]{20,})    # OpenAI-style sk- key
    | (?:xoxb-[A-Za-z0-9_-]{20,})  # Slack bot token
    | (?:xoxp-[A-Za-z0-9_-]{20,})  # Slack user token
    | (?:[A-Za-z0-9]{30,})         # any long opaque string
    """,
    re.VERBOSE,
)


def _redact_value(key: str, value: Any) -> Any:
    """Return a redacted placeholder if key or value looks like a secret."""
    if isinstance(key, str) and _SECRET_KEY_RE.search(key):
        return "***"
    if isinstance(value, str) and len(value) > 20 and _SECRET_VALUE_RE.fullmatch(value.strip()):
        return "***"
    return value


def _redact_args(args: Any) -> Any:
    """Shallow-redact a tool-argument dict (or leave non-dict values as-is)."""
    if not isinstance(args, dict):
        return args
    return {k: _redact_value(k, v) for k, v in args.items()}


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _default_log_path() -> Path:
    """Return the default audit log path: ~/.hermes/audit.log.jsonl."""
    try:
        from hermes_cli.config import get_hermes_home
        return get_hermes_home() / "audit.log.jsonl"
    except Exception:
        return Path.home() / ".hermes" / "audit.log.jsonl"


def _resolve_log_path(config: Optional[Dict[str, Any]] = None) -> Path:
    """Return the configured log path, falling back to the default."""
    if config:
        try:
            from hermes_cli.config import cfg_get
            raw = cfg_get(config, "audit", "log_path", default=None)
            if raw:
                return Path(os.path.expandvars(os.path.expanduser(str(raw))))
        except Exception:
            pass
    return _default_log_path()


def _extract_tool_calls(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Extract tool calls from agent messages, redacting sensitive args.

    Scans all messages for ``role == "assistant"`` entries that contain
    ``tool_calls``, collecting ``{name, redacted_args}`` per call.
    """
    result: List[Dict[str, Any]] = []
    seen_ids: set = set()
    for msg in messages:
        if msg.get("role") != "assistant":
            continue
        for tc in msg.get("tool_calls") or []:
            call_id = tc.get("id", "")
            if call_id in seen_ids:
                continue
            seen_ids.add(call_id)
            fn = tc.get("function") or {}
            name = fn.get("name") or tc.get("name") or ""
            raw_args = fn.get("arguments") or tc.get("arguments") or {}
            # arguments may be a JSON string
            if isinstance(raw_args, str):
                try:
                    raw_args = json.loads(raw_args)
                except Exception:
                    raw_args = {"_raw": raw_args[:200]}
            result.append({"name": name, "redacted_args": _redact_args(raw_args)})
    return result


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def record(
    *,
    platform: str = "",
    workspace_id: str = "",
    channel_id: str = "",
    user_id: str = "",
    user_name: str = "",
    session_id: str = "",
    profile_slug: str = "",
    model: str = "",
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    tool_calls: Optional[List[Dict[str, Any]]] = None,
    duration_ms: int = 0,
    ok: bool = True,
    error: Optional[str] = None,
    config: Optional[Dict[str, Any]] = None,
) -> None:
    """Append one audit record to the JSONL log.

    This function NEVER raises — any internal exception is logged at WARNING
    level and swallowed so it cannot break message delivery.
    """
    try:
        entry: Dict[str, Any] = {
            "ts_iso": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
            "platform": platform,
            "workspace_id": workspace_id,
            "channel_id": channel_id,
            "user_id": user_id,
            "user_name": user_name,
            "session_id": session_id,
            "profile_slug": profile_slug,
            "model": model,
            "prompt_tokens": int(prompt_tokens or 0),
            "completion_tokens": int(completion_tokens or 0),
            "est_cost_usd": None,  # Cost data not available from current provider integration
            "tool_calls": tool_calls or [],
            "duration_ms": int(duration_ms or 0),
            "ok": bool(ok),
            "error": str(error) if error else None,
        }

        log_path = _resolve_log_path(config)
        log_path.parent.mkdir(parents=True, exist_ok=True)

        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    except Exception:
        logger.warning(
            "audit_logger.record failed (non-fatal): %s",
            traceback.format_exc(limit=3).strip(),
        )


def read_audit(
    *,
    since: Optional[str] = None,
    platform: Optional[str] = None,
    channel: Optional[str] = None,
    user: Optional[str] = None,
    limit: int = 100,
    config: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Read audit records matching the given filters.

    Args:
        since:    ISO-8601 timestamp or relative duration like "1h", "30m",
                  "2d". Matches records at or after that point.
        platform: Filter by platform name (substring match, case-insensitive).
        channel:  Filter by channel_id (substring match).
        user:     Filter by user_id or user_name (substring match).
        limit:    Maximum records to return (newest-first).
        config:   Gateway config dict for resolving log_path.

    Returns an empty list if the log file does not exist.
    """
    log_path = _resolve_log_path(config)
    if not log_path.exists():
        return []

    since_dt: Optional[datetime] = None
    if since:
        since_dt = _parse_since(since)

    records: List[Dict[str, Any]] = []
    try:
        with open(log_path, encoding="utf-8") as fh:
            for raw_line in fh:
                raw_line = raw_line.strip()
                if not raw_line:
                    continue
                try:
                    row = json.loads(raw_line)
                except Exception:
                    continue

                # Apply filters
                if since_dt:
                    ts_str = row.get("ts_iso", "")
                    try:
                        row_dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                        if row_dt < since_dt:
                            continue
                    except Exception:
                        pass  # malformed ts: don't filter out

                if platform:
                    if platform.lower() not in (row.get("platform") or "").lower():
                        continue

                if channel:
                    if channel not in (row.get("channel_id") or ""):
                        continue

                if user:
                    uid = (row.get("user_id") or "").lower()
                    uname = (row.get("user_name") or "").lower()
                    needle = user.lower()
                    if needle not in uid and needle not in uname:
                        continue

                records.append(row)

    except Exception:
        logger.warning("audit_logger.read_audit failed: %s", traceback.format_exc(limit=3).strip())
        return []

    # Newest-first, then apply limit
    records.reverse()
    return records[:limit]


def _parse_since(value: str) -> Optional[datetime]:
    """Parse ``since`` as an ISO-8601 string or a relative duration ("1h", "30m", "2d").

    Returns a timezone-aware ``datetime`` or ``None`` on parse failure.
    """
    value = value.strip()
    now = datetime.now(timezone.utc)

    # Relative: e.g. "1h", "30m", "2d", "7d", "90s"
    rel_match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([smhd])", value, re.IGNORECASE)
    if rel_match:
        num = float(rel_match.group(1))
        unit = rel_match.group(2).lower()
        seconds = {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
        from datetime import timedelta
        return now - timedelta(seconds=num * seconds)

    # Absolute ISO-8601
    try:
        # Accept "Z" suffix
        normalized = value.replace("Z", "+00:00")
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None
