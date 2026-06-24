"""The derived read-only ``source`` field on a normalized cron job record.

Lets the Schedule tab show a clean per-job badge (web / telegram / slack ...)
without parsing the origin dict. Purely additive on read.
"""
from __future__ import annotations

from cron.jobs import _normalize_job_record


def test_api_server_origin_reads_as_web():
    job = _normalize_job_record(
        {"id": "a" * 12, "prompt": "p", "origin": {"platform": "api_server", "chat_id": "api"}}
    )
    assert job["source"] == "web"


def test_webhook_origin_reads_as_web():
    job = _normalize_job_record(
        {"id": "b" * 12, "prompt": "p", "origin": {"platform": "webhook"}}
    )
    assert job["source"] == "web"


def test_telegram_origin_keeps_platform_and_label():
    job = _normalize_job_record(
        {
            "id": "c" * 12,
            "prompt": "p",
            "origin": {"platform": "telegram", "chat_id": "123", "chat_name": "Saksham DM"},
        }
    )
    assert job["source"] == "telegram"
    assert job["source_label"] == "Saksham DM"


def test_no_origin_defaults_to_web():
    job = _normalize_job_record({"id": "d" * 12, "prompt": "p"})
    assert job["source"] == "web"
    assert "source_label" not in job
