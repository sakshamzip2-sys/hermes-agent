"""Tests for gateway.spend_tracker.

Covers:
- record() increments per-channel and org counters
- monthly rollover (different month_key → separate rows)
- check_limit() returns ok / warn / blocked at correct thresholds
- enforce:false never returns blocked (even when cap exceeded)
- fail-open: corrupt/locked db → check_limit returns allowed=True
- price table cost estimation
- monthly_totals() reader
- no-op when spend_limits.enabled is false (the default)
"""

from __future__ import annotations

import sqlite3
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, Optional
from unittest.mock import patch

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _cfg(
    enabled: bool = True,
    org_cap: int = 0,
    channel_caps: Optional[Dict[str, int]] = None,
    enforce: bool = False,
    thresholds: Optional[list] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a minimal config dict matching the spend_limits schema."""
    cfg: Dict[str, Any] = {
        "spend_limits": {
            "enabled": enabled,
            "enforce": enforce,
        }
    }
    if org_cap:
        cfg["spend_limits"]["org_monthly_tokens"] = org_cap
    if channel_caps:
        cfg["spend_limits"]["per_channel_tokens"] = channel_caps
    if thresholds is not None:
        cfg["spend_limits"]["alert_thresholds"] = thresholds
    else:
        cfg["spend_limits"]["alert_thresholds"] = [0.75, 0.95]
    if db_path:
        cfg["spend_limits"]["db_path"] = db_path
    return cfg


def _fresh_db(tmp_path: Path) -> str:
    """Return path to a fresh temp spend.db."""
    return str(tmp_path / "spend.db")


# ---------------------------------------------------------------------------
# Import once at module level so import errors fail early
# ---------------------------------------------------------------------------

from gateway.spend_tracker import (  # noqa: E402
    SpendStatus,
    UsageSnapshot,
    _ORG_CHANNEL_SENTINEL,
    _ORG_PLATFORM_SENTINEL,
    _estimate_cost,
    _get_connection,
    _fetch_usage,
    check_limit,
    monthly_totals,
    record,
)


# ---------------------------------------------------------------------------
# 1. record() increments counters
# ---------------------------------------------------------------------------

class TestRecord:
    def test_increments_channel_row(self, tmp_path):
        db = _fresh_db(tmp_path)
        cfg = _cfg(db_path=db)

        record("telegram", "-100123", 1000, 200, model="", config=cfg)
        record("telegram", "-100123", 500, 100, model="", config=cfg)

        conn = _get_connection(Path(db))
        from gateway.spend_tracker import _current_month_key
        mk = _current_month_key()
        row = conn.execute(
            "SELECT prompt_tokens, completion_tokens, turn_count FROM monthly_spend "
            "WHERE month_key=? AND platform='telegram' AND channel_id='-100123'",
            (mk,),
        ).fetchone()
        assert row is not None
        assert row[0] == 1500  # prompt_tokens
        assert row[1] == 300   # completion_tokens
        assert row[2] == 2     # turn_count

    def test_increments_org_aggregate_row(self, tmp_path):
        db = _fresh_db(tmp_path)
        cfg = _cfg(db_path=db)

        record("telegram", "-100123", 1000, 200, config=cfg)
        record("slack", "C0A34N7S1ST", 3000, 800, config=cfg)

        conn = _get_connection(Path(db))
        from gateway.spend_tracker import _current_month_key
        mk = _current_month_key()
        org_row = conn.execute(
            "SELECT prompt_tokens, completion_tokens, turn_count FROM monthly_spend "
            "WHERE month_key=? AND platform=? AND channel_id=?",
            (mk, _ORG_PLATFORM_SENTINEL, _ORG_CHANNEL_SENTINEL),
        ).fetchone()
        assert org_row is not None
        assert org_row[0] == 4000   # 1000 + 3000
        assert org_row[1] == 1000   # 200 + 800
        assert org_row[2] == 2      # 2 turns total

    def test_noop_when_disabled(self, tmp_path):
        db = _fresh_db(tmp_path)
        cfg = _cfg(enabled=False, db_path=db)
        # Should not create the db file at all
        record("telegram", "-100123", 1000, 200, config=cfg)
        conn = _get_connection(Path(db))
        from gateway.spend_tracker import _current_month_key
        mk = _current_month_key()
        rows = conn.execute("SELECT COUNT(*) FROM monthly_spend WHERE month_key=?", (mk,)).fetchone()
        assert rows[0] == 0

    def test_noop_when_no_config(self, tmp_path):
        """record() with config=None must never raise and must be a no-op."""
        record("telegram", "-100123", 999, 111, config=None)  # no assertion needed — just must not raise

    def test_noop_when_zero_tokens(self, tmp_path):
        """Zero-token turns are not recorded (nothing happened)."""
        db = _fresh_db(tmp_path)
        cfg = _cfg(db_path=db)
        record("telegram", "-100123", 0, 0, config=cfg)
        conn = _get_connection(Path(db))
        from gateway.spend_tracker import _current_month_key
        mk = _current_month_key()
        rows = conn.execute("SELECT COUNT(*) FROM monthly_spend WHERE month_key=?", (mk,)).fetchone()
        assert rows[0] == 0


# ---------------------------------------------------------------------------
# 2. Monthly rollover — different month_key = separate rows
# ---------------------------------------------------------------------------

class TestMonthlyRollover:
    def test_different_months_are_independent(self, tmp_path):
        db = _fresh_db(tmp_path)

        # Manually insert rows for two different months
        conn = _get_connection(Path(db))
        from datetime import datetime, timezone
        now_iso = datetime.now(timezone.utc).isoformat()

        conn.execute(
            "INSERT INTO monthly_spend (month_key, platform, channel_id, "
            "prompt_tokens, completion_tokens, turn_count, est_cost_usd, updated_at) "
            "VALUES (?, 'telegram', '-100123', 5000, 1000, 5, 0.0, ?)",
            ("2026-05", now_iso),
        )
        conn.execute(
            "INSERT INTO monthly_spend (month_key, platform, channel_id, "
            "prompt_tokens, completion_tokens, turn_count, est_cost_usd, updated_at) "
            "VALUES (?, 'telegram', '-100123', 2000, 400, 2, 0.0, ?)",
            ("2026-06", now_iso),
        )
        conn.commit()

        may_rows = monthly_totals(config=_cfg(db_path=db), month_key="2026-05")
        jun_rows = monthly_totals(config=_cfg(db_path=db), month_key="2026-06")

        may_chan = next((r for r in may_rows if r["channel_id"] == "-100123"), None)
        jun_chan = next((r for r in jun_rows if r["channel_id"] == "-100123"), None)

        assert may_chan is not None
        assert jun_chan is not None
        assert may_chan["prompt_tokens"] == 5000
        assert jun_chan["prompt_tokens"] == 2000

    def test_record_uses_current_month(self, tmp_path):
        db = _fresh_db(tmp_path)
        cfg = _cfg(db_path=db)
        record("telegram", "-100123", 1000, 200, config=cfg)

        from gateway.spend_tracker import _current_month_key
        mk = _current_month_key()
        rows = monthly_totals(config=cfg, month_key=mk)
        assert any(r["channel_id"] == "-100123" for r in rows)


# ---------------------------------------------------------------------------
# 3. check_limit() — ok / warn / blocked thresholds
# ---------------------------------------------------------------------------

class TestCheckLimit:
    def _seed_usage(self, db: str, platform: str, channel_id: str, total_tokens: int, month_key: str = None):
        """Insert a usage row directly so we can test threshold logic."""
        conn = _get_connection(Path(db))
        from gateway.spend_tracker import _current_month_key
        mk = month_key or _current_month_key()
        from datetime import datetime, timezone
        now_iso = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT OR REPLACE INTO monthly_spend "
            "(month_key, platform, channel_id, prompt_tokens, completion_tokens, turn_count, est_cost_usd, updated_at) "
            "VALUES (?, ?, ?, ?, 0, 1, 0.0, ?)",
            (mk, platform, channel_id, total_tokens, now_iso),
        )
        conn.commit()

    def test_returns_ok_below_thresholds(self, tmp_path):
        db = _fresh_db(tmp_path)
        cfg = _cfg(org_cap=100_000, db_path=db)
        # 50% usage — below 75% threshold
        self._seed_usage(db, _ORG_PLATFORM_SENTINEL, _ORG_CHANNEL_SENTINEL, 50_000)

        status = check_limit("telegram", "-100123", config=cfg)
        assert status.allowed is True
        assert status.level == "ok"

    def test_returns_warn_at_75_percent(self, tmp_path):
        db = _fresh_db(tmp_path)
        cfg = _cfg(org_cap=100_000, db_path=db)
        # 77% usage — above 75% threshold
        self._seed_usage(db, _ORG_PLATFORM_SENTINEL, _ORG_CHANNEL_SENTINEL, 77_000)

        status = check_limit("telegram", "-100123", config=cfg)
        assert status.allowed is True
        assert status.level == "warn"
        assert "75%" in status.reason

    def test_returns_warn_at_95_percent(self, tmp_path):
        db = _fresh_db(tmp_path)
        cfg = _cfg(org_cap=100_000, db_path=db)
        # 97% usage — above 95% threshold (highest wins)
        self._seed_usage(db, _ORG_PLATFORM_SENTINEL, _ORG_CHANNEL_SENTINEL, 97_000)

        status = check_limit("telegram", "-100123", config=cfg)
        assert status.allowed is True
        assert status.level == "warn"
        assert "95%" in status.reason

    def test_returns_blocked_when_enforce_true(self, tmp_path):
        db = _fresh_db(tmp_path)
        cfg = _cfg(org_cap=100_000, enforce=True, db_path=db)
        # 110% usage — exceeded
        self._seed_usage(db, _ORG_PLATFORM_SENTINEL, _ORG_CHANNEL_SENTINEL, 110_000)

        status = check_limit("telegram", "-100123", config=cfg)
        assert status.allowed is False
        assert status.level == "blocked"

    def test_enforce_false_never_blocks(self, tmp_path):
        """enforce:false must NEVER return blocked, even at 200% of cap."""
        db = _fresh_db(tmp_path)
        cfg = _cfg(org_cap=100_000, enforce=False, db_path=db)
        self._seed_usage(db, _ORG_PLATFORM_SENTINEL, _ORG_CHANNEL_SENTINEL, 200_000)

        status = check_limit("telegram", "-100123", config=cfg)
        assert status.allowed is True
        assert status.level != "blocked"

    def test_per_channel_cap(self, tmp_path):
        db = _fresh_db(tmp_path)
        cfg = _cfg(
            channel_caps={"telegram/-100123": 50_000},
            enforce=True,
            db_path=db,
        )
        # Seed the channel row directly
        self._seed_usage(db, "telegram", "-100123", 60_000)

        status = check_limit("telegram", "-100123", config=cfg)
        assert status.allowed is False
        assert status.level == "blocked"
        assert status.limit_scope == "channel"

    def test_per_channel_cap_warn(self, tmp_path):
        db = _fresh_db(tmp_path)
        cfg = _cfg(
            channel_caps={"telegram/-100123": 50_000},
            enforce=False,
            db_path=db,
        )
        self._seed_usage(db, "telegram", "-100123", 40_000)  # 80% > 75%

        status = check_limit("telegram", "-100123", config=cfg)
        assert status.allowed is True
        assert status.level == "warn"

    def test_no_cap_configured_returns_ok(self, tmp_path):
        """When no cap is configured, check_limit always returns ok."""
        db = _fresh_db(tmp_path)
        cfg = _cfg(db_path=db)  # no org_cap, no channel_caps
        self._seed_usage(db, "telegram", "-100123", 9_000_000)

        status = check_limit("telegram", "-100123", config=cfg)
        assert status.level == "ok"

    def test_returns_ok_when_disabled(self):
        """check_limit must be a cheap ok when spend_limits.enabled is false."""
        cfg = _cfg(enabled=False, org_cap=1000)
        status = check_limit("telegram", "-100123", config=cfg)
        assert status.allowed is True
        assert status.level == "ok"

    def test_returns_ok_with_no_config(self):
        """check_limit with config=None must return ok (fail-open / default-inert)."""
        status = check_limit("telegram", "-100123", config=None)
        assert status.allowed is True
        assert status.level == "ok"


# ---------------------------------------------------------------------------
# 4. Fail-open on corrupt / locked db
# ---------------------------------------------------------------------------

class TestFailOpen:
    def test_record_fail_open_on_bad_path(self):
        """record() with a bad path must not raise."""
        cfg = _cfg(db_path="/no/such/dir/spend.db")
        # Force a fresh connection by clearing the cache for this path
        from gateway.spend_tracker import _db_connections
        _db_connections.pop("/no/such/dir/spend.db", None)
        # Should not raise
        record("telegram", "-100123", 1000, 200, config=cfg)

    def test_check_limit_fail_open_on_exception(self, tmp_path):
        """check_limit must return allowed=True when any exception is raised."""
        cfg = _cfg(org_cap=1000, db_path=str(tmp_path / "spend.db"))

        # Patch _get_connection to raise an exception
        with patch("gateway.spend_tracker._get_connection", side_effect=RuntimeError("simulated lock")):
            # clear cache so the patch is effective
            from gateway.spend_tracker import _db_connections
            _db_connections.clear()
            status = check_limit("telegram", "-100123", config=cfg)

        assert status.allowed is True
        assert status.level == "ok"

    def test_monthly_totals_returns_empty_on_error(self, tmp_path):
        """monthly_totals must return [] rather than raise on any error."""
        cfg = _cfg(db_path=str(tmp_path / "spend.db"))
        with patch("gateway.spend_tracker._get_connection", side_effect=RuntimeError("db gone")):
            from gateway.spend_tracker import _db_connections
            _db_connections.clear()
            result = monthly_totals(config=cfg)
        assert result == []


# ---------------------------------------------------------------------------
# 5. Price table cost estimation
# ---------------------------------------------------------------------------

class TestPriceTable:
    def test_known_model_produces_nonzero_cost(self):
        cost = _estimate_cost("claude-sonnet-4-6", 1_000_000, 0)
        assert cost == pytest.approx(3.0)   # $3 per M prompt tokens

    def test_known_model_completion_cost(self):
        cost = _estimate_cost("claude-sonnet-4-6", 0, 1_000_000)
        assert cost == pytest.approx(15.0)  # $15 per M completion tokens

    def test_unknown_model_returns_zero(self):
        cost = _estimate_cost("gpt-99-turbo", 1_000_000, 500_000)
        assert cost == 0.0

    def test_empty_model_returns_zero(self):
        assert _estimate_cost("", 1000, 500) == 0.0

    def test_haiku_pricing(self):
        cost = _estimate_cost("claude-haiku-4-5", 1_000_000, 1_000_000)
        expected = (0.8 + 4.0)   # $4.80
        assert cost == pytest.approx(expected)

    def test_opus_pricing(self):
        cost = _estimate_cost("claude-opus-4", 1_000_000, 0)
        assert cost == pytest.approx(15.0)

    def test_cost_stored_on_record(self, tmp_path):
        """record() should compute and store cost when model is known."""
        db = _fresh_db(tmp_path)
        cfg = _cfg(db_path=db)
        record("telegram", "-100123", 1_000_000, 0, model="claude-sonnet-4-6", config=cfg)

        conn = _get_connection(Path(db))
        from gateway.spend_tracker import _current_month_key
        mk = _current_month_key()
        row = conn.execute(
            "SELECT est_cost_usd FROM monthly_spend WHERE month_key=? AND platform='telegram' AND channel_id='-100123'",
            (mk,),
        ).fetchone()
        assert row is not None
        assert row[0] == pytest.approx(3.0)


# ---------------------------------------------------------------------------
# 6. monthly_totals() reader
# ---------------------------------------------------------------------------

class TestMonthlyTotals:
    def test_returns_rows_for_month(self, tmp_path):
        db = _fresh_db(tmp_path)
        cfg = _cfg(db_path=db)
        record("telegram", "-100123", 1000, 200, config=cfg)
        record("slack", "C0A34N7S1ST", 3000, 600, config=cfg)

        rows = monthly_totals(config=cfg)
        channel_ids = {r["channel_id"] for r in rows}
        # Both channels + the org sentinel row
        assert "-100123" in channel_ids
        assert "C0A34N7S1ST" in channel_ids
        assert _ORG_CHANNEL_SENTINEL in channel_ids

    def test_empty_for_no_data(self, tmp_path):
        db = _fresh_db(tmp_path)
        cfg = _cfg(db_path=db)
        rows = monthly_totals(config=cfg, month_key="2020-01")
        assert rows == []

    def test_returns_empty_list_no_config(self):
        """monthly_totals with no config must not crash."""
        result = monthly_totals(config=None)
        assert isinstance(result, list)

    def test_row_schema(self, tmp_path):
        db = _fresh_db(tmp_path)
        cfg = _cfg(db_path=db)
        record("telegram", "-100123", 100, 50, model="claude-haiku-4-5", config=cfg)

        rows = monthly_totals(config=cfg)
        chan_row = next((r for r in rows if r["channel_id"] == "-100123"), None)
        assert chan_row is not None
        assert set(chan_row.keys()) == {
            "month_key", "platform", "channel_id",
            "prompt_tokens", "completion_tokens", "turn_count", "est_cost_usd",
        }
        assert chan_row["prompt_tokens"] == 100
        assert chan_row["completion_tokens"] == 50
        assert chan_row["turn_count"] == 1
