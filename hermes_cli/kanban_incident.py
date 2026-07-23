"""Atomic ops incident filing CLI (ADR-0004 component 2).

``oc kanban incident-file`` / ``oc kanban incident-validate`` — zero-data-argv
verbs: neither takes a positional payload argument. Context comes entirely
from ``HERMES_KANBAN_TASK`` (the invoking worker's own card id, set by the
dispatcher when it spawns a worker — see ``kanban_db._default_spawn``) and
the board resolution ``hermes kanban`` already performs for every subcommand
(``--board`` / ``HERMES_KANBAN_BOARD`` / the persisted current-board file).

Draft intake: the calling worker has already posted a comment on ITS OWN
card with the fixed marker ``INCIDENT-DRAFT-V1: json=<canonical-json>``
(see ``eng-pipeline-upgrade/ops-linear-run-20260723/implementation-plan.md``
"Fixed contract strings"). ``incident-file`` reads the LATEST such comment,
parses the JSON, and validates it via ``hermes_cli.incident_schema.validate``.

``incident-validate`` is a non-mutating dry run: schema-layer validation
only (no board scan, no occurrence/cap arithmetic, no writes) — it answers
"is this draft well-formed", not "what would filing it do to board state".

``incident-file`` performs validate -> occurrence/recurrence derivation ->
per-component 24h cap check -> redact -> hash -> write (record comment +
task_event) inside ONE ``BEGIN IMMEDIATE`` transaction
(``kanban_db.write_txn``), which is the single serialization point that
keeps concurrent filings for the same component/base_key correct (ADR-0004
security/adversarial-panel BLOCKER: "no standalone externally-trusted
check-cap (TOCTOU)").

Trust model reminder (ADR-0004): this CLI's validation is UX/first-line
filtering, not authority — the Linear bridge independently re-derives
everything from engine facts before ever trusting a card marker. This
module owns exactly one thing the bridge does not: it is the sole writer of
``INCIDENT-RECORD-V1`` comments, and it is the place occurrence/recurrence
arithmetic is authoritative (the bridge reads records, it does not mint
occurrences).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

from hermes_cli import incident_runbooks
from hermes_cli import incident_schema
from hermes_cli import kanban_db as kb

DRAFT_MARKER_PREFIX = "INCIDENT-DRAFT-V1:"
RECORD_MARKER_PREFIX = "INCIDENT-RECORD-V1:"
RECORD_AUTHOR = "incident-validator"
RECORD_EVENT_KIND = "incident_record_filed"

# Fixed contract: draft/record markers embed compact canonical JSON
# (``incident_schema.canonical_json`` uses ``separators=(",", ":")``, no
# internal whitespace), so a single space reliably separates the marker's
# own fields from the JSON blob and from the trailing ``escalate_human=true``
# suffix filing appends. ``re.DOTALL`` is defensive only — canonical JSON is
# always a single line.
_DRAFT_RE = re.compile(r"^INCIDENT-DRAFT-V1:\s*json=(.*)$", re.DOTALL)
_RECORD_RE = re.compile(
    r"^INCIDENT-RECORD-V1:\s*sha256=([0-9a-f]{64})\s+json=(.*?)(?:\s+escalate_human=true)?$",
    re.DOTALL,
)

MAX_DRAFT_JSON_BYTES = 64 * 1024

EXIT_OK = 0
EXIT_REJECTED = 2
EXIT_INTERNAL = 3


class _PreconditionError(RuntimeError):
    """A CLI-usage precondition failed (no env, no draft comment, ...).

    Reported as a plain stderr message + exit 1 — distinct from a schema
    validation rejection (exit 2, machine-readable JSON on stdout), because
    nothing here is "the draft record was invalid content", it's "there was
    no record to even look at".
    """


class _RejectedError(RuntimeError):
    """Schema validation rejected the draft. Carries the exact stdout payload."""

    def __init__(self, result: dict[str, Any]):
        super().__init__(str(result))
        self.result = result


class _InternalError(RuntimeError):
    """An internal invariant failed (e.g. REDACTION_DIVERGENCE). Exit 3."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _own_task_id() -> str:
    task_id = os.environ.get("HERMES_KANBAN_TASK", "").strip()
    if not task_id:
        raise _PreconditionError(
            "HERMES_KANBAN_TASK is not set. incident-file/incident-validate take no "
            "positional arguments -- they operate on the invoking worker's own card, "
            "identified by this env var. Run this from a dispatched worker context, "
            "or set HERMES_KANBAN_TASK explicitly."
        )
    return task_id


def _now() -> datetime:
    """Current UTC time, honoring the ``HERMES_INCIDENT_NOW`` test override."""
    override = os.environ.get("HERMES_INCIDENT_NOW")
    if not override:
        return datetime.now(timezone.utc)
    parsed = _parse_iso(override)
    if parsed is None:
        raise _PreconditionError(f"invalid HERMES_INCIDENT_NOW override: {override!r}")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _invalid_schema_result() -> dict[str, Any]:
    return {
        "ok": False,
        "reasons": [incident_schema.ValidationReason.INVALID_SCHEMA.value],
        "dropped_fields": [],
    }


# ---------------------------------------------------------------------------
# Draft comment lookup / parsing
# ---------------------------------------------------------------------------


def _fetch_latest_draft(conn, task_id: str) -> str:
    row = conn.execute(
        "SELECT body FROM task_comments WHERE task_id = ? AND body LIKE ? "
        "ORDER BY created_at DESC, id DESC LIMIT 1",
        (task_id, f"{DRAFT_MARKER_PREFIX}%"),
    ).fetchone()
    if row is None:
        raise _PreconditionError(
            f"no {DRAFT_MARKER_PREFIX!r} comment found on card {task_id}. "
            "Post the draft record as a comment on this card before calling "
            "incident-file/incident-validate."
        )
    return row["body"]


def _parse_draft_json(raw_body: str) -> Any:
    """Extract and parse the JSON payload from a draft marker comment.

    Any structural problem (missing marker shape, oversized payload,
    unparsable JSON) is reported as ``ValidationReason.INVALID_SCHEMA`` — the
    same reason ``incident_schema.validate`` would produce for a
    structurally-invalid record dict — so callers get one consistent
    rejection contract regardless of which layer caught the problem.
    """
    match = _DRAFT_RE.match(raw_body.strip())
    if not match:
        raise _RejectedError(_invalid_schema_result())
    json_text = match.group(1).strip()
    if len(json_text.encode("utf-8")) > MAX_DRAFT_JSON_BYTES:
        raise _RejectedError(_invalid_schema_result())
    try:
        return json.loads(json_text)
    except json.JSONDecodeError as exc:
        raise _RejectedError(_invalid_schema_result()) from exc


# ---------------------------------------------------------------------------
# Board-wide INCIDENT-RECORD-V1 scan (occurrence / recurrence / cap)
# ---------------------------------------------------------------------------


def _scan_incident_records(conn) -> list[dict[str, Any]]:
    """Every parseable ``INCIDENT-RECORD-V1`` comment on this board (any task).

    Must be called from inside the same ``write_txn`` that will perform the
    filing write, so the scan and the eventual insert see a consistent
    snapshot under the ``BEGIN IMMEDIATE`` write lock -- this is what makes
    occurrence/recurrence/cap arithmetic race-free across concurrent
    ``incident-file`` calls (ADR-0004: "no standalone check-cap, TOCTOU").
    """
    rows = conn.execute(
        "SELECT body FROM task_comments WHERE body LIKE ?",
        (f"{RECORD_MARKER_PREFIX}%",),
    ).fetchall()
    records: list[dict[str, Any]] = []
    for row in rows:
        match = _RECORD_RE.match(row["body"].strip())
        if not match:
            continue
        json_text = match.group(2)
        try:
            parsed = json.loads(json_text)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            records.append(parsed)
    return records


def _derive_occurrence(existing_records: list[dict[str, Any]], base_key: str) -> tuple[int, int, bool]:
    """Return ``(occurrence, recurrence_count, duplicate_open)``.

    * An open (non-``resolved``) record sharing ``base_key`` exists ->
      recurrence: same occurrence as that record, ``recurrence_count + 1``,
      ``duplicate_open=True`` (reported as ``DUPLICATE_OPEN_INCIDENT``, a
      non-fatal informational reason -- the filing still proceeds).
    * All matching records are ``resolved`` -> fresh occurrence
      (``max(existing) + 1``), ``recurrence_count`` resets to 0.
    * No matching records -> ``occurrence=1``, ``recurrence_count=0``.
    """
    matches = [r for r in existing_records if r.get("base_key") == base_key]
    open_matches = [r for r in matches if r.get("status") != incident_schema.Status.RESOLVED.value]
    if open_matches:
        # All open matches for one base_key share the same occurrence (that
        # is what "open chain" means) but may differ in recurrence_count if
        # a prior concurrent filer already bumped it -- pick the record with
        # the HIGHEST recurrence_count (the chain's latest known state), not
        # just the highest occurrence, or two concurrent recurrences racing
        # against the *original* filing (recurrence_count=0) would both tie
        # and both compute +1, losing an update.
        active = max(
            open_matches,
            key=lambda r: (_safe_int(r.get("occurrence"), 0), _safe_int(r.get("recurrence_count"), 0)),
        )
        occurrence = _safe_int(active.get("occurrence"), 1) or 1
        recurrence_count = _safe_int(active.get("recurrence_count"), 0) + 1
        return occurrence, recurrence_count, True
    if matches:
        occurrence = max(_safe_int(r.get("occurrence"), 0) for r in matches) + 1
        return occurrence, 0, False
    return 1, 0, False


def _cap_reached(existing_records: list[dict[str, Any]], component: str, now: datetime) -> bool:
    """True when >=2 DISTINCT incident_ids already exist for ``component``
    within the trailing 24h (by each record's own ``validated_utc``).

    Counts per normalized ``component`` only -- symptom_class is never part
    of the key, so the cap cannot be evaded by symptom_class churn
    (ADR-0004: "closes hardening gap #1 with engine code").
    """
    window_start = now - timedelta(hours=24)
    # ADR-0004: the cap bounds OPEN chains. A chain's status is its LATEST
    # record's status (records arrive in comment order), so a chain that was
    # filed and later resolved no longer consumes cap budget, while its
    # original open filing row cannot resurrect it (audit MINOR, 2026-07-23).
    latest: dict[str, dict[str, Any]] = {}
    for record in existing_records:
        if record.get("component") != component:
            continue
        incident_id = record.get("incident_id")
        if incident_id:
            latest[incident_id] = record
    ids: set[str] = set()
    for incident_id, record in latest.items():
        if record.get("status") == "resolved":
            continue
        validated_at = _parse_iso(record.get("validated_utc"))
        if validated_at is None or validated_at < window_start:
            continue
        ids.add(incident_id)
    return len(ids) >= 2


# ---------------------------------------------------------------------------
# Writes (raw SQL, matching kanban_db.add_comment / _append_event exactly --
# NOT calling those functions directly: they each open their own
# ``write_txn``/``BEGIN IMMEDIATE``, and sqlite3 does not support nesting an
# explicit BEGIN inside an already-open transaction, which would abort the
# outer atomic filing transaction this module depends on.)
# ---------------------------------------------------------------------------


def _insert_record_comment(conn, task_id: str, body: str) -> int:
    now_ts = int(time.time())
    cur = conn.execute(
        "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
        (task_id, RECORD_AUTHOR, body, now_ts),
    )
    return int(cur.lastrowid or 0)


def _insert_incident_event(conn, task_id: str, incident_id: str, component: str) -> None:
    now_ts = int(time.time())
    payload = json.dumps({"incident_id": incident_id, "component": component}, ensure_ascii=False)
    conn.execute(
        "INSERT INTO task_events (task_id, run_id, kind, payload, created_at) VALUES (?, ?, ?, ?, ?)",
        (task_id, None, RECORD_EVENT_KIND, payload, now_ts),
    )


# ---------------------------------------------------------------------------
# incident-validate (dry run)
# ---------------------------------------------------------------------------


def cmd_incident_validate(args: argparse.Namespace) -> int:
    try:
        task_id = _own_task_id()
        registry = incident_schema.load_component_registry()
        runbook_ids = incident_runbooks.load_runbook_registry().keys()
        with kb.connect_closing() as conn:
            raw_body = _fetch_latest_draft(conn, task_id)
        record_dict = _parse_draft_json(raw_body)
        validated = incident_schema.validate(record_dict, registry=registry, runbook_ids=runbook_ids)
    except _PreconditionError as exc:
        print(f"kanban incident-validate: {exc}", file=sys.stderr)
        return 1
    except _RejectedError as exc:
        print(json.dumps(exc.result, sort_keys=True))
        return EXIT_REJECTED

    result: dict[str, Any] = {
        "ok": validated.ok,
        "reasons": validated.reasons,
        "dropped_fields": validated.dropped_fields,
    }
    if validated.record is not None:
        result["incident_id"] = validated.record.incident_id
    print(json.dumps(result, sort_keys=True))
    return EXIT_OK if validated.ok else EXIT_REJECTED


# ---------------------------------------------------------------------------
# incident-file (atomic filing)
# ---------------------------------------------------------------------------


def _file_incident_locked(
    conn,
    task_id: str,
    now: datetime,
    registry: incident_schema.ComponentRegistry,
    runbook_ids: Any,
) -> dict[str, Any]:
    """Runs entirely inside an already-open ``write_txn``. No writes happen
    until every validation/derivation step has succeeded, so a raised
    exception here always leaves the board untouched (belt-and-suspenders:
    ``write_txn`` also rolls back on exception).
    """
    raw_body = _fetch_latest_draft(conn, task_id)
    record_dict = _parse_draft_json(raw_body)

    validated = incident_schema.validate(record_dict, registry=registry, runbook_ids=runbook_ids)
    if not validated.ok:
        raise _RejectedError(
            {
                "ok": False,
                "reasons": validated.reasons,
                "dropped_fields": validated.dropped_fields,
            }
        )

    draft_record = validated.record
    assert draft_record is not None  # validated.ok implies a record

    existing_records = _scan_incident_records(conn)
    occurrence, recurrence_count, duplicate_open = _derive_occurrence(existing_records, draft_record.base_key)

    # occurrence (and therefore incident_id) is CLI-derived, never trusted
    # from the draft -- a forged draft occurrence/incident_id is silently
    # overridden here (ADR-0004: "the CLI, not the drafting model, owns
    # occurrence"). Status is likewise always forced to "open": ops files
    # incidents, it never sets mitigated/resolved (closure authority is the
    # coordinator/human per Azure Well-Architected guidance cited in the ADR).
    incident_id = incident_schema.derive_incident_id(
        draft_record.component,
        draft_record.symptom_class,
        draft_record.deployed_identity.release_sha,
        occurrence,
    )
    cap_reached = _cap_reached(existing_records, draft_record.component, now)

    final_record = replace(
        draft_record,
        occurrence=occurrence,
        incident_id=incident_id,
        recurrence_count=recurrence_count,
        status=incident_schema.Status.OPEN.value,
    )

    hash_hex = incident_schema.compute_record_hash(final_record)
    embedded_record = incident_schema.redact_record(final_record)
    embedded_json = incident_schema.canonical_json(embedded_record)
    if hashlib.sha256(embedded_json.encode("utf-8")).hexdigest() != hash_hex:
        raise _InternalError(incident_schema.ValidationReason.REDACTION_DIVERGENCE.value)

    reasons = list(validated.reasons)
    if duplicate_open:
        reasons.append(incident_schema.ValidationReason.DUPLICATE_OPEN_INCIDENT.value)
    if cap_reached:
        reasons.append(incident_schema.ValidationReason.CAP_REACHED_ESCALATE_HUMAN.value)
    reasons = _dedupe(reasons)

    suffix = " escalate_human=true" if cap_reached else ""
    marker_body = f"{RECORD_MARKER_PREFIX} sha256={hash_hex} json={embedded_json}{suffix}"

    comment_id = _insert_record_comment(conn, task_id, marker_body)
    _insert_incident_event(conn, task_id, incident_id, final_record.component)

    return {
        "ok": True,
        "incident_id": incident_id,
        "base_key": final_record.base_key,
        "occurrence": occurrence,
        "recurrence_count": recurrence_count,
        "escalate_human": cap_reached,
        "reasons": reasons,
        "dropped_fields": validated.dropped_fields,
        "comment_id": comment_id,
    }


def cmd_incident_file(args: argparse.Namespace) -> int:
    try:
        task_id = _own_task_id()
        now = _now()
        registry = incident_schema.load_component_registry()
        runbook_ids = incident_runbooks.load_runbook_registry().keys()
        with kb.connect_closing() as conn:
            with kb.write_txn(conn):
                result = _file_incident_locked(conn, task_id, now, registry, runbook_ids)
    except _PreconditionError as exc:
        print(f"kanban incident-file: {exc}", file=sys.stderr)
        return 1
    except _RejectedError as exc:
        print(json.dumps(exc.result, sort_keys=True))
        return EXIT_REJECTED
    except _InternalError as exc:
        print(
            json.dumps({"ok": False, "reasons": [str(exc)], "dropped_fields": []}, sort_keys=True),
        )
        return EXIT_INTERNAL

    print(json.dumps(result, sort_keys=True))
    return EXIT_OK
