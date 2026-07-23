"""Integration seam test: Worker-B filing CLI output parsed by Worker-C bridge.

The filing CLI (hermes_cli.kanban_incident) and the bridge incident sync
(scripts.linear_kanban_bridge.incident_sync) were built against the same
ADR-0004 contract strings but never against each other's live output. This
test pins the seam: a record REALLY filed by ``incident-file`` (including the
cap-reached ``escalate_human=true`` marker suffix) must parse, hash-verify,
and re-validate through the bridge's independent rederivation path.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts" / "linear_kanban_bridge"))

import incident_sync  # noqa: E402  (bridge module, path-injected like its own tests)
from hermes_cli import incident_schema  # noqa: E402
from hermes_cli import kanban_db as kb  # noqa: E402
from hermes_cli import kanban_incident as ki  # noqa: E402

VALID_SHA = "a" * 40
VALID_DIGEST = "b" * 64
VALID_EVIDENCE_DIGEST = "c" * 64


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _draft(component: str = "gateway", symptom_class: str = "http-5xx-rate") -> dict:
    return {
        "schema_version": "1",
        "component": component,
        "symptom_class": symptom_class,
        "severity": "SEV2",
        "status": "open",
        "impact": {"customer_facing": True, "security": False, "data_loss": False, "scope": "single-component"},
        "detected_utc": "2026-07-23T10:00:00Z",
        "validated_utc": "2026-07-23T10:05:00Z",
        "deployed_identity": {"release_sha": VALID_SHA, "release_digest": VALID_DIGEST, "captured_utc": "2026-07-23T09:00:00Z"},
        "symptom_facts": ["error rate exceeded ten percent for five minutes"],
        "suspected_cause": {"hypothesis": "recent deploy introduced a regression", "confidence": "medium"},
        "evidence": {"digest_sha256": VALID_EVIDENCE_DIGEST, "refs": ["evidence-ref-001"]},
        "kanban": {"board": "default", "monitor_card_id": "task-monitor-1", "incident_card_id": "task-incident-1"},
        "proposed_mitigation_class": "rollback",
        "occurrence": 1,
        "recurrence_count": 0,
        "suppressed_count": 0,
        "linear_state": "pending",
    }


def _new_card_with_draft(draft: dict) -> str:
    with kb.connect_closing() as conn:
        task_id = kb.create_task(conn, title="ops incident card", assignee="eng-incident")
        kb.add_comment(conn, task_id, "eng-incident", f"INCIDENT-DRAFT-V1: json={json.dumps(draft)}")
        kb.add_comment(
            conn,
            task_id,
            "eng-pipeline",
            f"INCIDENT-CARD-ATTESTATION: card_id={task_id} board={kb.DEFAULT_BOARD} "
            f"component={draft['component']} parent_monitor=task-monitor-1 created_utc=2026-07-23T10:04:00Z",
        )
    return task_id


def _file(task_id: str, monkeypatch) -> tuple[int, dict]:
    monkeypatch.setenv("HERMES_KANBAN_TASK", task_id)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = ki.cmd_incident_file(argparse.Namespace())
    out = buf.getvalue().strip()
    return code, (json.loads(out) if out else {})


def _filed_record_comments(task_id: str) -> list:
    with kb.connect_closing() as conn:
        return [c for c in kb.list_comments(conn, task_id) if c.body.startswith(ki.RECORD_MARKER_PREFIX)]


def _rederive(body: str, task_id: str = "t"):
    registry = incident_schema.load_component_registry()
    raw = incident_sync.RawComment(id=1, task_id=task_id, author="incident-validator", body=body, created_at=0)
    return incident_sync.rederive_record(raw, board=kb.DEFAULT_BOARD, registry=registry, runbook_ids=frozenset())


def test_cli_filed_record_rederives_through_bridge(kanban_home, monkeypatch):
    task_id = _new_card_with_draft(_draft())
    code, result = _file(task_id, monkeypatch)
    assert code == 0 and result["ok"], result

    comments = _filed_record_comments(task_id)
    assert len(comments) == 1
    derivation = _rederive(comments[0].body, task_id)
    assert derivation.ok, derivation.reason
    assert derivation.record.incident_id == result["incident_id"]
    assert not incident_sync.record_marker_escalates(comments[0].body)


def test_cap_escalated_marker_suffix_parses_and_flags(kanban_home, monkeypatch):
    # Two prior open incidents on the same component (distinct symptom classes),
    # then a third filing crosses the cap and stamps escalate_human=true.
    for symptom_class in ("http-5xx-rate", "crash-loop"):
        task_id = _new_card_with_draft(_draft(symptom_class=symptom_class))
        code, result = _file(task_id, monkeypatch)
        assert code == 0, result

    third = _new_card_with_draft(_draft(symptom_class="latency-degradation"))
    code, result = _file(third, monkeypatch)
    assert code == 0, result
    assert result["escalate_human"] is True

    body = _filed_record_comments(third)[0].body
    assert body.rstrip().endswith(" escalate_human=true")
    derivation = _rederive(body, third)
    assert derivation.ok, derivation.reason
    assert incident_sync.record_marker_escalates(body)


def test_forged_internal_escalate_suffix_fails_closed(kanban_home):
    # A JSON payload whose visible tail mimics the suffix must not parse as a
    # legitimate record: the non-greedy marker regex truncates it and the JSON
    # decode fails, so the bridge skips it (fail-closed), never mis-adopts it.
    body = 'INCIDENT-RECORD-V1: sha256=' + "0" * 64 + ' json={"note":"x"} escalate_human=true extra escalate_human=true'
    derivation = _rederive(body)
    assert not derivation.ok
