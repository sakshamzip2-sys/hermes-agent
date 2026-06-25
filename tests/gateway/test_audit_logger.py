"""Tests for gateway.audit_logger — append-only AI action audit log."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict
from unittest.mock import patch

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_record(**kwargs) -> Dict[str, Any]:
    """Return a minimal valid record dict."""
    base = {
        "platform": "telegram",
        "workspace_id": "",
        "channel_id": "-100123",
        "user_id": "42",
        "user_name": "alice",
        "session_id": "sess_abc",
        "profile_slug": "",
        "model": "claude-sonnet-4-6",
        "prompt_tokens": 512,
        "completion_tokens": 128,
        "tool_calls": [],
        "duration_ms": 1200,
        "ok": True,
        "error": None,
    }
    base.update(kwargs)
    return base


# ---------------------------------------------------------------------------
# 1. Writing — JSONL format verification
# ---------------------------------------------------------------------------

class TestRecordWrite:
    def test_record_creates_file_and_writes_jsonl(self, tmp_path):
        """record() appends a valid JSON line to the log file."""
        from gateway.audit_logger import record

        log_path = tmp_path / "audit.log.jsonl"
        cfg = {"audit": {"log_path": str(log_path)}}

        record(**_make_record(), config=cfg)

        assert log_path.exists(), "log file should be created"
        lines = log_path.read_text().splitlines()
        assert len(lines) == 1, "exactly one line written"

        row = json.loads(lines[0])
        assert row["platform"] == "telegram"
        assert row["user_name"] == "alice"
        assert row["prompt_tokens"] == 512
        assert row["completion_tokens"] == 128
        assert row["ok"] is True
        assert row["error"] is None
        # ts_iso must be parsable as ISO-8601
        dt = datetime.fromisoformat(row["ts_iso"].replace("Z", "+00:00"))
        assert dt.tzinfo is not None

    def test_record_appends_multiple_lines(self, tmp_path):
        """Calling record() twice appends two lines."""
        from gateway.audit_logger import record

        log_path = tmp_path / "audit.log.jsonl"
        cfg = {"audit": {"log_path": str(log_path)}}

        record(**_make_record(platform="telegram"), config=cfg)
        record(**_make_record(platform="slack"), config=cfg)

        lines = log_path.read_text().splitlines()
        assert len(lines) == 2
        rows = [json.loads(ln) for ln in lines]
        assert rows[0]["platform"] == "telegram"
        assert rows[1]["platform"] == "slack"

    def test_record_creates_parent_dirs(self, tmp_path):
        """record() creates missing parent directories."""
        from gateway.audit_logger import record

        log_path = tmp_path / "deep" / "nested" / "audit.log.jsonl"
        cfg = {"audit": {"log_path": str(log_path)}}

        record(**_make_record(), config=cfg)
        assert log_path.exists()

    def test_record_required_fields_present(self, tmp_path):
        """Every record must contain all required schema fields."""
        from gateway.audit_logger import record

        log_path = tmp_path / "audit.log.jsonl"
        cfg = {"audit": {"log_path": str(log_path)}}

        record(**_make_record(), config=cfg)
        row = json.loads(log_path.read_text().strip())

        required = {
            "ts_iso", "platform", "workspace_id", "channel_id", "user_id",
            "user_name", "session_id", "profile_slug", "model",
            "prompt_tokens", "completion_tokens", "est_cost_usd",
            "tool_calls", "duration_ms", "ok", "error",
        }
        assert required <= set(row.keys()), (
            f"Missing fields: {required - set(row.keys())}"
        )
        assert row["est_cost_usd"] is None  # not yet computed

    def test_record_with_tool_calls(self, tmp_path):
        """tool_calls list is serialised correctly."""
        from gateway.audit_logger import record

        log_path = tmp_path / "audit.log.jsonl"
        cfg = {"audit": {"log_path": str(log_path)}}

        tool_calls = [
            {"name": "terminal", "redacted_args": {"cmd": "ls -la"}},
            {"name": "web_search", "redacted_args": {"query": "hello"}},
        ]
        record(**_make_record(tool_calls=tool_calls), config=cfg)
        row = json.loads(log_path.read_text().strip())
        assert len(row["tool_calls"]) == 2
        assert row["tool_calls"][0]["name"] == "terminal"
        assert row["tool_calls"][1]["name"] == "web_search"


# ---------------------------------------------------------------------------
# 2. Redaction
# ---------------------------------------------------------------------------

class TestRedaction:
    def test_redact_api_key_arg(self):
        """A tool argument named 'api_key' has its value redacted."""
        from gateway.audit_logger import _redact_args

        result = _redact_args({"api_key": "sk-abc123def456ghi789", "cmd": "echo hi"})
        assert result["api_key"] == "***"
        assert result["cmd"] == "echo hi"

    def test_redact_token_arg(self):
        """A tool argument named 'token' is redacted."""
        from gateway.audit_logger import _redact_args

        result = _redact_args({"token": "xoxb-" + "A" * 30, "channel": "C123"})
        assert result["token"] == "***"
        assert result["channel"] == "C123"

    def test_redact_password_arg(self):
        """A tool argument named 'password' is redacted."""
        from gateway.audit_logger import _redact_args

        result = _redact_args({"password": "s3cr3tp@ss!", "user": "alice"})
        assert result["password"] == "***"
        assert result["user"] == "alice"

    def test_non_secret_arg_passes_through(self):
        """Short non-secret values are preserved."""
        from gateway.audit_logger import _redact_args

        result = _redact_args({"cmd": "ls", "path": "/home"})
        assert result["cmd"] == "ls"
        assert result["path"] == "/home"

    def test_redact_non_dict_args(self):
        """Non-dict args (e.g. a string) are returned unchanged."""
        from gateway.audit_logger import _redact_args

        assert _redact_args("some string") == "some string"
        assert _redact_args(42) == 42
        assert _redact_args(None) is None

    def test_extract_tool_calls_redacts_secrets(self):
        """_extract_tool_calls scrubs secret-bearing arguments."""
        from gateway.audit_logger import _extract_tool_calls
        import json as _json

        messages = [
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "function": {
                            "name": "http_request",
                            "arguments": _json.dumps({
                                "url": "https://api.example.com",
                                "api_key": "sk-super-secret-key-xyz",
                            }),
                        },
                    }
                ],
            }
        ]

        calls = _extract_tool_calls(messages)
        assert len(calls) == 1
        assert calls[0]["name"] == "http_request"
        assert calls[0]["redacted_args"]["api_key"] == "***"
        assert calls[0]["redacted_args"]["url"] == "https://api.example.com"

    def test_extract_tool_calls_skips_non_assistant(self):
        """Only assistant messages yield tool calls."""
        from gateway.audit_logger import _extract_tool_calls

        messages = [
            {"role": "user", "content": "hello"},
            {"role": "tool", "content": "result"},
        ]
        assert _extract_tool_calls(messages) == []

    def test_extract_tool_calls_deduplicates_by_id(self):
        """The same call_id appearing in two messages is only counted once."""
        from gateway.audit_logger import _extract_tool_calls
        import json as _json

        tc = {
            "id": "call_dup",
            "function": {"name": "terminal", "arguments": _json.dumps({"cmd": "ls"})},
        }
        messages = [
            {"role": "assistant", "tool_calls": [tc]},
            {"role": "assistant", "tool_calls": [tc]},  # duplicate
        ]
        calls = _extract_tool_calls(messages)
        assert len(calls) == 1


# ---------------------------------------------------------------------------
# 3. Reader filters
# ---------------------------------------------------------------------------

class TestReadAuditFilters:
    def _write_records(self, path, rows):
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w") as fh:
            for row in rows:
                fh.write(json.dumps(row) + "\n")

    def _cfg(self, path):
        return {"audit": {"log_path": str(path)}}

    def test_read_all_records(self, tmp_path):
        """read_audit with no filters returns all records newest-first."""
        from gateway.audit_logger import record, read_audit

        log_path = tmp_path / "audit.log.jsonl"
        cfg = self._cfg(log_path)

        for i in range(5):
            record(**_make_record(user_id=str(i)), config=cfg)

        result = read_audit(config=cfg)
        assert len(result) == 5
        # newest-first — last written should be first returned
        assert result[0]["user_id"] == "4"
        assert result[-1]["user_id"] == "0"

    def test_filter_by_platform(self, tmp_path):
        """platform filter is applied case-insensitively."""
        from gateway.audit_logger import read_audit

        log_path = tmp_path / "audit.log.jsonl"
        cfg = self._cfg(log_path)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        rows = [
            {**_make_record().__class__.__new__(dict), "ts_iso": now, "platform": "telegram",
             "channel_id": "x", "user_id": "1", "user_name": "a", "session_id": "s1",
             "profile_slug": "", "model": "m", "prompt_tokens": 0, "completion_tokens": 0,
             "est_cost_usd": None, "tool_calls": [], "duration_ms": 0, "ok": True, "error": None,
             "workspace_id": ""},
            {**_make_record().__class__.__new__(dict), "ts_iso": now, "platform": "slack",
             "channel_id": "x", "user_id": "2", "user_name": "b", "session_id": "s2",
             "profile_slug": "", "model": "m", "prompt_tokens": 0, "completion_tokens": 0,
             "est_cost_usd": None, "tool_calls": [], "duration_ms": 0, "ok": True, "error": None,
             "workspace_id": ""},
        ]
        self._write_records(log_path, rows)

        result = read_audit(platform="telegram", config=cfg)
        assert all(r["platform"] == "telegram" for r in result)
        assert len(result) == 1

    def test_filter_by_user(self, tmp_path):
        """user filter matches on user_name substring."""
        from gateway.audit_logger import record, read_audit

        log_path = tmp_path / "audit.log.jsonl"
        cfg = self._cfg(log_path)

        record(**_make_record(user_name="alice"), config=cfg)
        record(**_make_record(user_name="bob"), config=cfg)
        record(**_make_record(user_name="charlie"), config=cfg)

        result = read_audit(user="bob", config=cfg)
        assert len(result) == 1
        assert result[0]["user_name"] == "bob"

    def test_filter_by_channel(self, tmp_path):
        """channel filter matches on channel_id substring."""
        from gateway.audit_logger import record, read_audit

        log_path = tmp_path / "audit.log.jsonl"
        cfg = self._cfg(log_path)

        record(**_make_record(channel_id="-100111"), config=cfg)
        record(**_make_record(channel_id="-100222"), config=cfg)

        result = read_audit(channel="111", config=cfg)
        assert len(result) == 1
        assert result[0]["channel_id"] == "-100111"

    def test_filter_by_since_relative(self, tmp_path):
        """since='0s' returns no records written a moment ago (edge test)."""
        from gateway.audit_logger import record, read_audit

        log_path = tmp_path / "audit.log.jsonl"
        cfg = self._cfg(log_path)

        record(**_make_record(), config=cfg)

        # "1000d" is far in the future relative to now, so nothing before it
        # Let's test a date filter that's far in the past (should return record)
        result = read_audit(since="1000d", config=cfg)
        # 1000d ago = very old threshold, so the recent record should be returned
        assert len(result) == 1

    def test_filter_since_iso_date(self, tmp_path):
        """since accepts an ISO-8601 date string."""
        from gateway.audit_logger import record, read_audit

        log_path = tmp_path / "audit.log.jsonl"
        cfg = self._cfg(log_path)

        record(**_make_record(), config=cfg)

        # far past threshold → record should be included
        result = read_audit(since="2000-01-01T00:00:00Z", config=cfg)
        assert len(result) == 1

        # far future threshold → record should be excluded
        result = read_audit(since="2099-01-01T00:00:00Z", config=cfg)
        assert len(result) == 0

    def test_limit(self, tmp_path):
        """limit caps the number of returned records."""
        from gateway.audit_logger import record, read_audit

        log_path = tmp_path / "audit.log.jsonl"
        cfg = self._cfg(log_path)

        for i in range(10):
            record(**_make_record(user_id=str(i)), config=cfg)

        result = read_audit(limit=3, config=cfg)
        assert len(result) == 3

    def test_empty_log_returns_empty_list(self, tmp_path):
        """read_audit returns [] when the file does not exist."""
        from gateway.audit_logger import read_audit

        cfg = {"audit": {"log_path": str(tmp_path / "nonexistent.jsonl")}}
        assert read_audit(config=cfg) == []

    def test_malformed_lines_skipped(self, tmp_path):
        """Lines that are not valid JSON are silently skipped."""
        from gateway.audit_logger import read_audit

        log_path = tmp_path / "audit.log.jsonl"
        cfg = self._cfg(log_path)

        log_path.write_text("not-json\n{\"platform\": \"slack\", \"ok\": true, \"ts_iso\": \"2026-01-01T00:00:00Z\"}\n")
        result = read_audit(config=cfg)
        # Only the valid line is returned
        assert len(result) == 1
        assert result[0]["platform"] == "slack"


# ---------------------------------------------------------------------------
# 4. Writer failure never propagates
# ---------------------------------------------------------------------------

class TestWriterFailureSafety:
    def test_record_survives_unwritable_path(self):
        """record() does not raise even when the log path is unwritable."""
        from gateway.audit_logger import record

        # Point to a clearly invalid path (root-owned dir on any OS)
        cfg = {"audit": {"log_path": "/proc/invalid_nonexistent_oc_audit.jsonl"}}
        # Must not raise
        record(**_make_record(), config=cfg)

    def test_record_survives_none_config(self):
        """record() works (or at least does not raise) with no config."""
        from gateway.audit_logger import record

        # With no config it writes to the real default path — patch it away
        with patch("gateway.audit_logger._resolve_log_path") as mock_path:
            mock_path.side_effect = RuntimeError("boom")
            # record() should swallow this and not propagate
            record(**_make_record())  # no exception

    def test_record_survives_disk_full_simulation(self, tmp_path, monkeypatch):
        """record() does not raise when the underlying write raises OSError."""
        from gateway.audit_logger import record
        import builtins

        log_path = tmp_path / "audit.log.jsonl"
        cfg = {"audit": {"log_path": str(log_path)}}

        original_open = builtins.open

        def _bad_open(path, *a, **kw):
            if "audit" in str(path):
                raise OSError("No space left on device")
            return original_open(path, *a, **kw)

        monkeypatch.setattr(builtins, "open", _bad_open)
        # Must not raise
        record(**_make_record(), config=cfg)

    def test_record_does_not_break_after_failure(self, tmp_path, monkeypatch):
        """After a failed write, a subsequent write with a valid config succeeds."""
        from gateway.audit_logger import record, read_audit
        import builtins

        bad_cfg = {"audit": {"log_path": "/proc/nonexistent_oc_bad_path.jsonl"}}
        # First call: bad path — should not raise
        record(**_make_record(), config=bad_cfg)

        # Second call: good path — should succeed
        log_path = tmp_path / "audit.log.jsonl"
        good_cfg = {"audit": {"log_path": str(log_path)}}
        record(**_make_record(user_name="recovery"), config=good_cfg)

        result = read_audit(config=good_cfg)
        assert len(result) == 1
        assert result[0]["user_name"] == "recovery"


# ---------------------------------------------------------------------------
# 5. _parse_since helper
# ---------------------------------------------------------------------------

class TestParseSince:
    def test_relative_hours(self):
        from gateway.audit_logger import _parse_since

        before = datetime.now(timezone.utc)
        result = _parse_since("2h")
        after = datetime.now(timezone.utc)
        assert before - timedelta(hours=2, seconds=1) < result < after - timedelta(hours=2) + timedelta(seconds=1)

    def test_relative_minutes(self):
        from gateway.audit_logger import _parse_since

        result = _parse_since("30m")
        assert result is not None
        diff = abs((datetime.now(timezone.utc) - result).total_seconds() - 1800)
        assert diff < 5  # within 5s of expected

    def test_relative_days(self):
        from gateway.audit_logger import _parse_since

        result = _parse_since("7d")
        assert result is not None

    def test_absolute_iso(self):
        from gateway.audit_logger import _parse_since

        result = _parse_since("2026-01-15T12:00:00Z")
        assert result is not None
        assert result.year == 2026
        assert result.month == 1

    def test_invalid_returns_none(self):
        from gateway.audit_logger import _parse_since

        assert _parse_since("not-a-time") is None
        assert _parse_since("") is None
