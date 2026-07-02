"""
Per-channel / per-org spend limits and usage tracking for OpenComputer v2.

SQLite-backed rolling monthly counters.  Mirrors the design of
``gateway.audit_logger``:  every public function is fail-open — callers
must NEVER crash because of a spend-tracking error.

Config keys (all under ``spend_limits:`` in ``~/.hermes/config.yaml``)::

    spend_limits:
      enabled: true                       # master switch (default: false)
      db_path: ~/.hermes/spend.db         # optional custom path

      # org-wide monthly token cap (prompt + completion combined)
      org_monthly_tokens: 10_000_000

      # per-channel caps: key = "platform/channel_id"
      per_channel_tokens:
        telegram/-100123456789: 500_000
        slack/C0A34N7S1ST: 1_000_000

      # warn at 75 % and 95 % of any cap
      alert_thresholds: [0.75, 0.95]

      # enforce: false (default) → WARN only, never blocks a turn
      # enforce: true            → BLOCK turns when a hard cap is exceeded
      enforce: false

      # ── Hard USD budget caps (Loop-Engineering money brake) ──
      # Independent of the token machinery above AND of ``enforce``: when
      # ANY of these is set (> 0) the agent loop HALTS the moment the
      # running session / day / month USD spend reaches the cap.  Cost is
      # the accurate ``agent.usage_pricing.estimate_usage_cost`` figure.
      # Unset / 0 (the default) = unbounded = exact current behavior.
      session_max_usd: 5.00       # halt one agent run at $5
      daily_max_usd:   20.00      # halt once today's spend reaches $20
      monthly_max_usd: 200.00     # halt once this month's spend reaches $200

Usage
-----
The two primary call sites are:

1. **Pre-dispatch gate** (``gateway/run.py``, before
   ``_handle_message_with_agent``): call ``check_limit()``; if the result
   is ``blocked``, reply and return early.

2. **Post-turn record** (``gateway/run.py`` ~line 9471 and
   ``gateway/platforms/api_server.py`` ~line 3082): call ``record()``
   right next to the audit ``_audit_record()`` call.

Both seams are wrapped in ``try/except Exception`` by the caller so a
spend-tracker bug can NEVER break message handling.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Module-level db connection cache (thread-local per path for safety)
# ---------------------------------------------------------------------------
_db_lock = threading.Lock()
_db_connections: Dict[str, sqlite3.Connection] = {}

# ---------------------------------------------------------------------------
# Approximate per-model pricing ($/million tokens, prompt + completion split).
# These are best-effort; unknown models get 0.0.  Primary metric is tokens.
# ---------------------------------------------------------------------------
_PRICE_TABLE: Dict[str, Tuple[float, float]] = {
    # model name substring → (prompt $/Mtok, completion $/Mtok)
    "claude-opus-4-5":       (15.0, 75.0),
    "claude-opus-4":         (15.0, 75.0),
    "claude-sonnet-4-6":     (3.0,  15.0),
    "claude-sonnet-4-5":     (3.0,  15.0),
    "claude-sonnet-4":       (3.0,  15.0),
    "claude-haiku-4-5":      (0.8,   4.0),
    "claude-haiku-4":        (0.8,   4.0),
    "claude-3-5-sonnet":     (3.0,  15.0),
    "claude-3-5-haiku":      (0.8,   4.0),
    "claude-3-opus":         (15.0, 75.0),
    "claude-3-haiku":        (0.25,  1.25),
}


def _estimate_cost(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    """Return best-effort USD cost for a turn.  Returns 0.0 for unknown models."""
    m = (model or "").lower()
    for key, (p_price, c_price) in _PRICE_TABLE.items():
        if key in m:
            return (prompt_tokens * p_price + completion_tokens * c_price) / 1_000_000
    return 0.0


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------

def _hermes_home() -> Path:
    """Return ~/.hermes path."""
    try:
        from hermes_cli.config import get_hermes_home
        return get_hermes_home()
    except Exception:
        return Path.home() / ".hermes"


def _default_db_path() -> Path:
    return _hermes_home() / "spend.db"


def _resolve_db_path(config: Optional[Dict[str, Any]]) -> Path:
    if config:
        try:
            from hermes_cli.config import cfg_get
            raw = cfg_get(config, "spend_limits", "db_path", default=None)
            if raw:
                return Path(os.path.expandvars(os.path.expanduser(str(raw))))
        except Exception:
            pass
    return _default_db_path()


def _is_enabled(config: Optional[Dict[str, Any]]) -> bool:
    """Return True only when spend_limits.enabled is explicitly true."""
    if not config:
        return False
    try:
        from hermes_cli.config import cfg_get
        return bool(cfg_get(config, "spend_limits", "enabled", default=False))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# SQLite helpers
# ---------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS monthly_spend (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    month_key     TEXT    NOT NULL,   -- YYYY-MM
    platform      TEXT    NOT NULL,   -- e.g. "telegram"
    channel_id    TEXT    NOT NULL,   -- e.g. "-100123456789"  OR "__org__" for aggregate
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    turn_count    INTEGER NOT NULL DEFAULT 0,
    est_cost_usd  REAL    NOT NULL DEFAULT 0.0,
    updated_at    TEXT    NOT NULL,
    UNIQUE (month_key, platform, channel_id)
);
CREATE INDEX IF NOT EXISTS idx_monthly_spend_month ON monthly_spend (month_key);

-- Global USD ledger for the hard money brake (session/day/month caps).
-- Keyed by date so day + month windows survive process restarts / cron
-- fires.  Distinct from monthly_spend (which is per-channel and token-
-- denominated); this is a process-agnostic running USD total.
CREATE TABLE IF NOT EXISTS usd_ledger (
    period_kind TEXT NOT NULL,   -- 'day' | 'month'
    period_key  TEXT NOT NULL,   -- YYYY-MM-DD (day) or YYYY-MM (month)
    spent_usd   REAL NOT NULL DEFAULT 0.0,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (period_kind, period_key)
);
"""

_ORG_CHANNEL_SENTINEL = "__org__"
_ORG_PLATFORM_SENTINEL = "__org__"


def _get_connection(db_path: Path) -> sqlite3.Connection:
    """Return (cached) connection for *db_path*, creating schema if needed."""
    key = str(db_path)
    with _db_lock:
        if key not in _db_connections:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=5.0)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_SCHEMA)
            conn.commit()
            # Owner-only perms (once per cached connection, not per-op).
            try:
                from hermes_state import tighten_db_permissions
                tighten_db_permissions(db_path)
            except Exception:
                pass
            _db_connections[key] = conn
        return _db_connections[key]


def _current_month_key() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def _current_day_key() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _upsert_row(
    conn: sqlite3.Connection,
    month_key: str,
    platform: str,
    channel_id: str,
    prompt_tokens: int,
    completion_tokens: int,
    est_cost_usd: float,
) -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """
        INSERT INTO monthly_spend
            (month_key, platform, channel_id, prompt_tokens, completion_tokens,
             turn_count, est_cost_usd, updated_at)
        VALUES (?, ?, ?, ?, ?, 1, ?, ?)
        ON CONFLICT (month_key, platform, channel_id) DO UPDATE SET
            prompt_tokens     = prompt_tokens + excluded.prompt_tokens,
            completion_tokens = completion_tokens + excluded.completion_tokens,
            turn_count        = turn_count + 1,
            est_cost_usd      = est_cost_usd + excluded.est_cost_usd,
            updated_at        = excluded.updated_at
        """,
        (month_key, platform, channel_id, prompt_tokens, completion_tokens, est_cost_usd, now_iso),
    )


# ---------------------------------------------------------------------------
# Public data types
# ---------------------------------------------------------------------------

@dataclass
class UsageSnapshot:
    """Current usage numbers for a scope."""
    month_key: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    turn_count: int = 0
    est_cost_usd: float = 0.0

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


@dataclass
class SpendStatus:
    """Result of ``check_limit()``."""
    allowed: bool = True
    level: str = "ok"            # "ok" | "warn" | "blocked"
    reason: str = ""
    usage: Optional[UsageSnapshot] = field(default=None)
    limit_tokens: Optional[int] = field(default=None)
    limit_scope: str = ""        # "channel" | "org" | ""


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def record(
    platform: str,
    channel_id: str,
    prompt_tokens: int,
    completion_tokens: int,
    model: str = "",
    est_cost_usd: float = 0.0,
    config: Optional[Dict[str, Any]] = None,
) -> None:
    """Increment monthly counters for *platform*/*channel_id* and the org aggregate.

    NEVER raises — any error is swallowed and logged at DEBUG level.
    Is a cheap no-op when spend_limits.enabled is not true.
    """
    try:
        if not _is_enabled(config):
            return

        if not prompt_tokens and not completion_tokens:
            return

        # Compute cost if not provided and we have a model
        if est_cost_usd == 0.0 and model:
            est_cost_usd = _estimate_cost(model, prompt_tokens, completion_tokens)

        db_path = _resolve_db_path(config)
        conn = _get_connection(db_path)
        month_key = _current_month_key()

        with conn:  # auto-commit / rollback
            # Per-channel row
            _upsert_row(conn, month_key, platform or "", channel_id or "",
                        prompt_tokens, completion_tokens, est_cost_usd)
            # Org-wide aggregate row
            _upsert_row(conn, month_key, _ORG_PLATFORM_SENTINEL, _ORG_CHANNEL_SENTINEL,
                        prompt_tokens, completion_tokens, est_cost_usd)

    except Exception as exc:
        logger.debug("spend_tracker.record failed (non-fatal): %s", exc)


def _fetch_usage(
    conn: sqlite3.Connection,
    month_key: str,
    platform: str,
    channel_id: str,
) -> UsageSnapshot:
    """Fetch a single usage row; returns a zero snapshot if not found."""
    row = conn.execute(
        "SELECT prompt_tokens, completion_tokens, turn_count, est_cost_usd "
        "FROM monthly_spend WHERE month_key=? AND platform=? AND channel_id=?",
        (month_key, platform, channel_id),
    ).fetchone()
    if row:
        return UsageSnapshot(
            month_key=month_key,
            prompt_tokens=row[0],
            completion_tokens=row[1],
            turn_count=row[2],
            est_cost_usd=row[3],
        )
    return UsageSnapshot(month_key=month_key)


def _check_one_limit(
    usage: UsageSnapshot,
    cap_tokens: int,
    scope: str,
    enforce: bool,
    thresholds: List[float],
) -> Optional[SpendStatus]:
    """Check a single cap; returns a non-ok SpendStatus if a threshold is hit, else None."""
    if cap_tokens <= 0:
        return None

    ratio = usage.total_tokens / cap_tokens

    # Exceeded hard cap
    if ratio >= 1.0:
        if enforce:
            return SpendStatus(
                allowed=False,
                level="blocked",
                reason=(
                    f"Monthly {scope} token budget exhausted "
                    f"({usage.total_tokens:,} / {cap_tokens:,} tokens used)"
                ),
                usage=usage,
                limit_tokens=cap_tokens,
                limit_scope=scope,
            )
        else:
            # enforce=false → warn only
            return SpendStatus(
                allowed=True,
                level="warn",
                reason=(
                    f"Monthly {scope} token budget exceeded "
                    f"({usage.total_tokens:,} / {cap_tokens:,} tokens); "
                    "enforce is false so turns are still allowed"
                ),
                usage=usage,
                limit_tokens=cap_tokens,
                limit_scope=scope,
            )

    # Threshold warning (highest threshold that's been crossed)
    sorted_thresholds = sorted(thresholds, reverse=True)
    for thresh in sorted_thresholds:
        if ratio >= thresh:
            pct = int(thresh * 100)
            return SpendStatus(
                allowed=True,
                level="warn",
                reason=(
                    f"Monthly {scope} token budget at {ratio*100:.1f}% "
                    f"({usage.total_tokens:,} / {cap_tokens:,} tokens; "
                    f"{pct}% alert threshold)"
                ),
                usage=usage,
                limit_tokens=cap_tokens,
                limit_scope=scope,
            )

    return None  # ok


def check_limit(
    platform: str,
    channel_id: str,
    config: Optional[Dict[str, Any]] = None,
) -> SpendStatus:
    """Return a SpendStatus for the given channel + org-wide.

    Contract:
    - NEVER raises; any error returns SpendStatus(allowed=True, level="ok").
    - Returns ok immediately when spend_limits.enabled is false (the default).
    - Only returns ``blocked`` when ``spend_limits.enforce: true`` AND a hard
      cap is exceeded; otherwise the worst level is ``warn``.

    Args:
        platform:   e.g. "telegram", "slack"
        channel_id: e.g. "-100123456789" or "C0A34N7S1ST"
        config:     loaded config dict (pass _load_gateway_config() result)
    """
    try:
        if not _is_enabled(config):
            return SpendStatus()

        from hermes_cli.config import cfg_get

        db_path = _resolve_db_path(config)
        conn = _get_connection(db_path)
        month_key = _current_month_key()

        enforce: bool = bool(cfg_get(config, "spend_limits", "enforce", default=False))
        thresholds: List[float] = list(
            cfg_get(config, "spend_limits", "alert_thresholds", default=[0.75, 0.95]) or []
        )

        # --- Channel-level check ---
        chan_cap_key = f"{platform}/{channel_id}"
        per_channel_map = cfg_get(config, "spend_limits", "per_channel_tokens", default={}) or {}
        chan_cap = int(per_channel_map.get(chan_cap_key, 0) or 0)

        if chan_cap > 0:
            chan_usage = _fetch_usage(conn, month_key, platform or "", channel_id or "")
            status = _check_one_limit(chan_usage, chan_cap, "channel", enforce, thresholds)
            if status is not None and (status.level == "blocked" or status.level == "warn"):
                return status

        # --- Org-wide check ---
        org_cap = int(cfg_get(config, "spend_limits", "org_monthly_tokens", default=0) or 0)
        if org_cap > 0:
            org_usage = _fetch_usage(conn, month_key, _ORG_PLATFORM_SENTINEL, _ORG_CHANNEL_SENTINEL)
            status = _check_one_limit(org_usage, org_cap, "org", enforce, thresholds)
            if status is not None and (status.level == "blocked" or status.level == "warn"):
                return status

        return SpendStatus()

    except Exception as exc:
        logger.debug("spend_tracker.check_limit failed (non-fatal): %s", exc)
        return SpendStatus()  # fail-open


def monthly_totals(
    config: Optional[Dict[str, Any]] = None,
    month_key: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Return all monthly spend rows for *month_key* (defaults to current month).

    Returns an empty list on any error (fail-open).
    Each dict has: month_key, platform, channel_id, prompt_tokens,
    completion_tokens, turn_count, est_cost_usd.
    """
    try:
        db_path = _resolve_db_path(config)
        conn = _get_connection(db_path)
        mk = month_key or _current_month_key()
        rows = conn.execute(
            "SELECT month_key, platform, channel_id, prompt_tokens, completion_tokens, "
            "turn_count, est_cost_usd "
            "FROM monthly_spend WHERE month_key=? "
            "ORDER BY (prompt_tokens + completion_tokens) DESC",
            (mk,),
        ).fetchall()
        return [
            {
                "month_key": r[0],
                "platform": r[1],
                "channel_id": r[2],
                "prompt_tokens": r[3],
                "completion_tokens": r[4],
                "turn_count": r[5],
                "est_cost_usd": round(r[6], 6),
            }
            for r in rows
        ]
    except Exception as exc:
        logger.debug("spend_tracker.monthly_totals failed (non-fatal): %s", exc)
        return []


# ---------------------------------------------------------------------------
# Hard USD budget caps — the Loop-Engineering "money brake"
# ---------------------------------------------------------------------------
# A token turn-cap already exists (agent.iteration_budget).  These three USD
# caps are the orthogonal *money* brake: when set, the agent loop HALTS the
# instant the running session / day / month dollar spend reaches a cap.  They
# are independent of ``spend_limits.enabled`` and of ``enforce`` — setting a
# cap > 0 is what activates it; leaving all three unset is exact prior
# behavior (unbounded).

_USD_CAP_KEYS = ("session_max_usd", "daily_max_usd", "monthly_max_usd")


def _extract_usd_caps(config: Any) -> Dict[str, float]:
    """Resolve the three hard USD caps from *config*.

    Accepts either a full config dict (caps nested under ``spend_limits``) or
    an already-flat caps dict (the form stashed on ``agent._usd_caps``).  Only
    caps strictly greater than zero are returned, so an empty dict means
    "unbounded" / feature off.  NEVER raises.
    """
    if not config:
        return {}

    raw_section: Dict[str, Any] = {}
    if isinstance(config, dict):
        sl = config.get("spend_limits")
        if isinstance(sl, dict):
            raw_section.update(sl)
        # A flat caps dict (the agent stash) takes precedence.
        for key in _USD_CAP_KEYS:
            if key in config:
                raw_section[key] = config[key]
    else:
        try:
            from hermes_cli.config import cfg_get
            for key in _USD_CAP_KEYS:
                raw_section[key] = cfg_get(config, "spend_limits", key, default=None)
        except Exception:
            return {}

    caps: Dict[str, float] = {}
    for key in _USD_CAP_KEYS:
        raw = raw_section.get(key)
        if raw is None:
            continue
        try:
            val = float(raw)
        except (TypeError, ValueError):
            continue
        if val > 0:
            caps[key] = val
    return caps


def read_usd_caps(config: Optional[Dict[str, Any]] = None) -> Dict[str, float]:
    """Return the configured hard USD caps; empty dict = unbounded.

    Loads ``~/.hermes/config.yaml`` when *config* is None so callers (e.g.
    ``agent.agent_init``) can stash the caps once without threading a config
    object through.  NEVER raises.
    """
    try:
        if config is None:
            from hermes_cli.config import read_raw_config
            config = read_raw_config()
    except Exception:
        config = None
    return _extract_usd_caps(config)


@dataclass
class UsdCapStatus:
    """Result of :func:`usd_cap_status` when a hard USD cap is reached."""
    exceeded: bool = False
    window: str = ""          # "session" | "day" | "month"
    cap_usd: float = 0.0
    spent_usd: float = 0.0
    reason: str = ""


def usd_cap_status(
    config: Any,
    *,
    session_cost_usd: float = 0.0,
    day_usd: float = 0.0,
    month_usd: float = 0.0,
) -> Optional[UsdCapStatus]:
    """Pure check: has any configured hard USD cap been reached?

    Returns a :class:`UsdCapStatus` describing the first exceeded window
    (checked session → day → month), or ``None`` when no cap is configured
    or none has been reached.  A cap counts as reached when spend ``>=`` cap,
    so an exactly-at-cap turn halts the loop *before* it overspends further.
    NEVER raises.
    """
    try:
        caps = _extract_usd_caps(config)
        if not caps:
            return None
        checks = (
            ("session", caps.get("session_max_usd", 0.0), float(session_cost_usd or 0.0)),
            ("day", caps.get("daily_max_usd", 0.0), float(day_usd or 0.0)),
            ("month", caps.get("monthly_max_usd", 0.0), float(month_usd or 0.0)),
        )
        for window, cap, spent in checks:
            if cap > 0 and spent >= cap:
                return UsdCapStatus(
                    exceeded=True,
                    window=window,
                    cap_usd=cap,
                    spent_usd=spent,
                    reason=(
                        f"Hard {window} USD budget cap reached "
                        f"(${spent:.4f} / ${cap:.2f}); halting the agent loop"
                    ),
                )
        return None
    except Exception as exc:
        logger.debug("spend_tracker.usd_cap_status failed (non-fatal): %s", exc)
        return None


def _upsert_usd(
    conn: sqlite3.Connection,
    period_kind: str,
    period_key: str,
    cost_usd: float,
    now_iso: str,
) -> None:
    conn.execute(
        """
        INSERT INTO usd_ledger (period_kind, period_key, spent_usd, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (period_kind, period_key) DO UPDATE SET
            spent_usd  = spent_usd + excluded.spent_usd,
            updated_at = excluded.updated_at
        """,
        (period_kind, period_key, cost_usd, now_iso),
    )


def _fetch_usd(conn: sqlite3.Connection, period_kind: str, period_key: str) -> float:
    row = conn.execute(
        "SELECT spent_usd FROM usd_ledger WHERE period_kind=? AND period_key=?",
        (period_kind, period_key),
    ).fetchone()
    return float(row[0]) if row else 0.0


def record_usd(
    cost_usd: float,
    config: Optional[Dict[str, Any]] = None,
) -> Tuple[float, float]:
    """Persist a USD increment into the day + month ledgers.

    Returns the new running ``(day_usd, month_usd)`` totals so the caller can
    keep an in-memory mirror without a second read.  Is a cheap no-op that
    returns ``(0.0, 0.0)`` when no hard USD cap is configured, so unconfigured
    deployments never touch the ledger.  NEVER raises.
    """
    try:
        if not _extract_usd_caps(config):
            return (0.0, 0.0)

        db_path = _resolve_db_path(config)
        conn = _get_connection(db_path)
        day_key = _current_day_key()
        month_key = _current_month_key()

        cost = float(cost_usd or 0.0)
        with conn:
            if cost > 0:
                now_iso = datetime.now(timezone.utc).isoformat()
                _upsert_usd(conn, "day", day_key, cost, now_iso)
                _upsert_usd(conn, "month", month_key, cost, now_iso)
            day_usd = _fetch_usd(conn, "day", day_key)
            month_usd = _fetch_usd(conn, "month", month_key)
        return (day_usd, month_usd)
    except Exception as exc:
        logger.debug("spend_tracker.record_usd failed (non-fatal): %s", exc)
        return (0.0, 0.0)


def usd_window_totals(
    config: Optional[Dict[str, Any]] = None,
    *,
    day_key: Optional[str] = None,
    month_key: Optional[str] = None,
) -> Dict[str, float]:
    """Return the running ``{day_usd, month_usd}`` totals from the ledger.

    Defaults to the current day + month.  Returns zeros on any error
    (fail-open) so a ledger hiccup can never wedge the loop.
    """
    try:
        db_path = _resolve_db_path(config)
        conn = _get_connection(db_path)
        dk = day_key or _current_day_key()
        mk = month_key or _current_month_key()
        return {
            "day_usd": _fetch_usd(conn, "day", dk),
            "month_usd": _fetch_usd(conn, "month", mk),
        }
    except Exception as exc:
        logger.debug("spend_tracker.usd_window_totals failed (non-fatal): %s", exc)
        return {"day_usd": 0.0, "month_usd": 0.0}
