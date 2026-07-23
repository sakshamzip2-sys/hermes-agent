#!/usr/bin/env python3
"""Ops -> Linear incident intake: the bridge's incident sync phase (ADR-0004).

This module is the TRUST BOUNDARY described in ADR-0004
(``docs/adr/0004-ops-linear-incident-intake.md``). Cross-task Kanban comments
are unrestricted, so an ``INCIDENT-RECORD-V1`` marker is forgeable by any
worker; a sha256 over canonical JSON is an integrity checksum, not an
authenticity proof. Authority lives HERE: before any Linear write this module
independently RE-DERIVES everything from engine facts --

* schema + closed enums (``hermes_cli.incident_schema.validate``),
* the sha256 marker (recomputed via ``compute_record_hash``, never trusted),
* a coordinator ``INCIDENT-CARD-ATTESTATION`` comment on the card,
* a topology/instruction re-scan of the free text (defense in depth), and
* an independently recomputed per-component 24h cap.

``INCIDENT-RECORD-V1`` and ``LINEAR-ISSUE-LINK`` card markers are NEVER read
as authority by any decision path in this file: ``LINEAR-ISSUE-LINK`` is
write-only (a display convenience for humans on the card) and dedup /
state tracking live exclusively in the sidecar ``incident_links`` table
below.

Reuses the parent runner's (``linear_kanban_bridge_runner.py``, "the
runner") existing Linear MCP invocation machinery -- ``mcp_call``,
``find_issue``, ``find_issue_with_marker``, ``find_existing_linear_issue``,
``choose_team``, ``team_identity``, cursor helpers -- rather than
re-implementing any of it; see the module-level ``bridge`` import below.

GUARD INVARIANTS (test-asserted in ``tests/scripts/test_linear_incident_sync.py``):

1. This module never calls a Kanban state-mutation API. It only ever reads
   (``kanban_db.list_comments`` / a local SELECT) and writes comments
   (``kanban_db.add_comment`` / a local UPDATE of a comment's own body). It
   never completes, blocks, unblocks, assigns, or creates a task.
2. No field read back from Linear (issue description, state, comments) is
   ever written to Kanban or folded into any subsequent Kanban write or
   Linear write, besides the issue's own ``id``/``identifier``/``url`` from
   the CREATE (or adopted pre-create-search) response, which is exactly the
   ``LINEAR-ISSUE-LINK`` marker's payload.
3. Nothing in this module parses ``LINEAR-ISSUE-LINK`` as input; it is
   write-only, upserted (created once, edited in place), never appended.
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import linear_kanban_bridge_runner as bridge  # noqa: E402  (path bootstrap above)

from hermes_cli import incident_schema as ischema  # noqa: E402
from hermes_cli import incident_runbooks  # noqa: E402

# ---------------------------------------------------------------------------
# Constants (fixed contract strings -- see implementation-plan.md)
# ---------------------------------------------------------------------------

RECORD_MARKER_PREFIX = "INCIDENT-RECORD-V1:"
_RECORD_MARKER_RE = re.compile(
    r"^INCIDENT-RECORD-V1:\s*sha256=([0-9a-fA-F]{64})\s+json=(.*?)(?:\s+escalate_human=true)?$",
    re.DOTALL,
)
_ATTESTATION_RE = re.compile(
    r"INCIDENT-CARD-ATTESTATION:\s*card_id=(\S+)\s+board=(\S+)\s+component=(\S+)"
)
# Bridge-side signal that a record's recurrence legitimately exceeds the cap
# with human sign-off. This is NOT a schema field (the record itself never
# self-attests escalation, consistent with "never trust the marker") -- it is
# a separate contract string the filing verb is expected to post as its own
# card comment when ``CAP_REACHED_ESCALATE_HUMAN`` fires. Presence-only check.
_ESCALATE_HUMAN_MARKER = ischema.ValidationReason.CAP_REACHED_ESCALATE_HUMAN.value

LINK_COMMENT_AUTHOR = "linear-bridge"
LINK_COMMENT_PREFIX = "LINEAR-ISSUE-LINK:"

MAX_RECORD_JSON_BYTES = 64 * 1024

CAP_THRESHOLD = 2  # more than 2 open chains/24h -> divergence flag
CAP_WINDOW_HOURS = 24
SEV4_SUPPRESS_THRESHOLD = 3
SEV4_WINDOW_HOURS = 24
DEADMAN_MINUTES = 30
BACKOFF_BASE_MINUTES = 5
BACKOFF_MAX_MINUTES = 120
RATELIMIT_BACKOFF_MINUTES = 30

_SEVERITY_RANK: dict[str, int] = {"SEV1": 1, "SEV2": 2, "SEV3": 3, "SEV4": 4}
_SEVERITY_PRIORITY: dict[str, int] = {"SEV1": 1, "SEV2": 2, "SEV3": 3, "SEV4": 4}
_SEVERITY_LABEL: dict[str, str] = {sev: f"severity:{sev}" for sev in _SEVERITY_RANK}

DISCLAIMER_LINE = (
    "Read-only mirror — comments here are not monitored; "
    "track/resolve at the linked Kanban card."
)

ORPHAN_COMMENT_BODY = "board archived; incident record retained in archive"

DEADMAN_BLOCKER = "incident-bridge-deadman"

_DIGEST_PREFIX = "__digest__:"


def _digest_key(component: str) -> str:
    return f"{_DIGEST_PREFIX}{component}"


def _is_digest_key(incident_id: str) -> bool:
    return incident_id.startswith(_DIGEST_PREFIX)


# ---------------------------------------------------------------------------
# Sidecar schema (additive; same CREATE-TABLE-IF-NOT-EXISTS pattern as the
# runner's SIDE_SCHEMA_SQL in linear_kanban_bridge_runner.py)
# ---------------------------------------------------------------------------

INCIDENT_SIDE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS incident_links (
    incident_id           TEXT PRIMARY KEY,
    board                 TEXT NOT NULL,
    task_id               TEXT NOT NULL,
    component              TEXT,
    issue_id               TEXT,
    issue_url              TEXT,
    state                  TEXT NOT NULL,
    last_event_id          INTEGER NOT NULL DEFAULT 0,
    severity                TEXT,
    suppressed_count        INTEGER NOT NULL DEFAULT 0,
    first_suppressed_utc    TEXT,
    digest_sha256           TEXT,
    skip_reason              TEXT,
    retry_count               INTEGER NOT NULL DEFAULT 0,
    next_retry_utc            TEXT,
    orphan_notice_sent        INTEGER NOT NULL DEFAULT 0,
    created_utc                TEXT NOT NULL,
    updated_utc                TEXT NOT NULL
);
"""


def ensure_incident_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(INCIDENT_SIDE_SCHEMA_SQL)
    conn.commit()


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _minutes_between(now: datetime, then: datetime | None) -> float:
    if then is None:
        return 0.0
    return (now - then).total_seconds() / 60.0


# ---------------------------------------------------------------------------
# Kanban read/write helpers (thin, monkeypatchable wrappers -- mirrors the
# runner's own idiom, e.g. ``get_current_task``/``collect_changed_tasks``)
# ---------------------------------------------------------------------------


@dataclass
class RawComment:
    id: int
    task_id: str
    author: str
    body: str
    created_at: int


def read_incident_record_comments(board: str, after_id: int, limit: int = 200) -> list[RawComment]:
    """Scan ``task_comments`` on ``board`` for INCIDENT-RECORD-V1 markers.

    Global (per-board) comment-id ordering, used both as the discovery
    cursor and as the source of truth for the replay guard.
    """
    from hermes_cli import kanban_db as kb

    with kb.scoped_current_board(board):
        conn = kb.connect(board=board)
        try:
            rows = conn.execute(
                """
                SELECT id, task_id, author, body, created_at
                FROM task_comments
                WHERE id > ? AND body LIKE ?
                ORDER BY id ASC
                LIMIT ?
                """,
                (int(after_id), f"{RECORD_MARKER_PREFIX}%", int(limit)),
            ).fetchall()
            return [
                RawComment(
                    id=int(row["id"]),
                    task_id=str(row["task_id"]),
                    author=str(row["author"]),
                    body=str(row["body"]),
                    created_at=int(row["created_at"]),
                )
                for row in rows
            ]
        finally:
            conn.close()


def read_task_comments(board: str, task_id: str) -> list[RawComment]:
    from hermes_cli import kanban_db as kb

    with kb.scoped_current_board(board):
        conn = kb.connect(board=board)
        try:
            comments = kb.list_comments(conn, task_id)
            return [
                RawComment(id=int(c.id), task_id=str(c.task_id), author=str(c.author), body=str(c.body), created_at=int(c.created_at))
                for c in comments
            ]
        finally:
            conn.close()


def read_task_status(board: str, task_id: str) -> str | None:
    from hermes_cli import kanban_db as kb

    with kb.scoped_current_board(board):
        conn = kb.connect(board=board)
        try:
            task = kb.get_task(conn, task_id)
            return str(task.status) if task is not None else None
        finally:
            conn.close()


def board_is_available(board: str) -> bool:
    """True if ``board`` exists on disk and is not archived."""
    from hermes_cli import kanban_db as kb

    for meta in kb.list_boards(include_archived=True):
        if meta.get("slug") == board:
            return not bool(meta.get("archived"))
    return False


def write_task_comment(board: str, task_id: str, author: str, body: str) -> int:
    """Append-only comment write. Never a state mutation."""
    from hermes_cli import kanban_db as kb

    with kb.scoped_current_board(board):
        conn = kb.connect(board=board)
        try:
            return kb.add_comment(conn, task_id, author, body)
        finally:
            conn.close()


def _update_comment_body(board: str, comment_id: int, body: str) -> None:
    """Edit an existing comment IN PLACE (used only for the single upserted
    ``LINEAR-ISSUE-LINK`` display comment -- never for record/attestation
    comments, which are append-only). No ``kanban_db`` helper exists for
    this; uses the same ``write_txn`` boundary as every other Kanban write
    in this codebase, via the already-committed ``kanban_db`` connection.
    """
    from hermes_cli import kanban_db as kb

    with kb.scoped_current_board(board):
        conn = kb.connect(board=board)
        try:
            with kb.write_txn(conn):
                conn.execute("UPDATE task_comments SET body = ? WHERE id = ?", (body, int(comment_id)))
        finally:
            conn.close()


def upsert_link_comment(board: str, task_id: str, body: str) -> None:
    """Create-or-edit the single ``LINEAR-ISSUE-LINK`` comment on a card.

    Never appends a second copy: finds the existing comment authored by
    :data:`LINK_COMMENT_AUTHOR` with the :data:`LINK_COMMENT_PREFIX` and
    edits it in place; only writes a new comment if none exists yet.
    """
    for comment in read_task_comments(board, task_id):
        if comment.author == LINK_COMMENT_AUTHOR and comment.body.startswith(LINK_COMMENT_PREFIX):
            if comment.body != body:
                _update_comment_body(board, comment.id, body)
            return
    write_task_comment(board, task_id, LINK_COMMENT_AUTHOR, body)


# ---------------------------------------------------------------------------
# Sidecar incident_links row access
# ---------------------------------------------------------------------------


def get_incident_link(conn: sqlite3.Connection, incident_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM incident_links WHERE incident_id = ?", (incident_id,)).fetchone()


def reserve_incident(
    conn: sqlite3.Connection,
    *,
    incident_id: str,
    board: str,
    task_id: str,
    component: str,
    severity: str,
    now_utc: str,
) -> sqlite3.Row:
    """``BEGIN IMMEDIATE`` reserve -- INSERT OR IGNORE state=pending.

    Idempotent: a second reservation of the same ``incident_id`` (e.g. a
    retried run after a prior Linear failure) is a no-op that returns the
    existing row untouched.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            """
            INSERT OR IGNORE INTO incident_links (
                incident_id, board, task_id, component, issue_id, issue_url,
                state, last_event_id, severity, suppressed_count,
                first_suppressed_utc, digest_sha256, skip_reason,
                retry_count, next_retry_utc, orphan_notice_sent,
                created_utc, updated_utc
            ) VALUES (?, ?, ?, ?, '', '', 'pending', 0, ?, 0, NULL, NULL, NULL, 0, NULL, 0, ?, ?)
            """,
            (incident_id, board, task_id, component, severity, now_utc, now_utc),
        )
        conn.commit()
        return get_incident_link(conn, incident_id)
    except Exception:
        conn.rollback()
        raise


def finalize_incident(conn: sqlite3.Connection, incident_id: str, **fields: Any) -> None:
    """Finalize a sidecar row in one transaction (state/issue/last_event_id/...)."""
    if not fields:
        return
    fields = dict(fields)
    fields["updated_utc"] = fields.get("updated_utc", utc_now_iso())
    set_clause = ", ".join(f"{key} = ?" for key in fields)
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            f"UPDATE incident_links SET {set_clause} WHERE incident_id = ?",
            (*fields.values(), incident_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def record_sync_run(conn: sqlite3.Connection, run_id: str, status: str, blocker: str, details: dict[str, Any]) -> None:
    """Reuses the runner's ``sync_runs`` table (shared sidecar schema)."""
    bridge.record_run(conn, run_id, status, blocker, details)


# ---------------------------------------------------------------------------
# Independent re-derivation
# ---------------------------------------------------------------------------


@dataclass
class Derivation:
    ok: bool
    reason: str | None  # a ValidationReason value, or None on success
    record: ischema.IncidentRecord | None
    redacted_record: ischema.IncidentRecord | None


def parse_record_marker(body: str) -> tuple[str, str] | None:
    match = _RECORD_MARKER_RE.match(body.strip())
    if not match:
        return None
    return match.group(1).lower(), match.group(2)


def record_marker_escalates(body: str) -> bool:
    """True when the filing CLI stamped the marker line's ``escalate_human=true``
    suffix (the cap-reached signal; kanban_incident.py appends it after json=)."""
    return _RECORD_MARKER_RE.match(body.strip()) is not None and body.rstrip().endswith(" escalate_human=true")


def has_attestation(board: str, task_id: str, component: str) -> bool:
    normalized = ischema.normalize_component(component)
    for comment in read_task_comments(board, task_id):
        match = _ATTESTATION_RE.search(comment.body)
        if not match:
            continue
        card_id, attested_board, attested_component = match.groups()
        if card_id == task_id and attested_board == board and ischema.normalize_component(attested_component) == normalized:
            return True
    return False


def has_escalate_human_marker(board: str, task_id: str) -> bool:
    return any(_ESCALATE_HUMAN_MARKER in comment.body for comment in read_task_comments(board, task_id))


def rederive_record(
    raw: RawComment,
    *,
    board: str,
    registry: ischema.ComponentRegistry,
    runbook_ids: frozenset[str],
) -> Derivation:
    """Independently re-derive+validate a candidate INCIDENT-RECORD-V1 marker.

    Never trusts anything about the marker except that it is a starting
    point to re-derive from -- schema, hash, and attestation are all
    recomputed here, never read off the marker as authority.
    """
    parsed = parse_record_marker(raw.body)
    if parsed is None:
        return Derivation(False, ischema.ValidationReason.INVALID_SCHEMA.value, None, None)
    marker_sha, json_blob = parsed

    if len(json_blob.encode("utf-8")) > MAX_RECORD_JSON_BYTES:
        return Derivation(False, ischema.ValidationReason.INVALID_SCHEMA.value, None, None)

    try:
        record_dict = json.loads(json_blob)
    except (json.JSONDecodeError, ValueError):
        return Derivation(False, ischema.ValidationReason.INVALID_SCHEMA.value, None, None)

    result = ischema.validate(record_dict, registry=registry, runbook_ids=runbook_ids)
    if not result.ok or result.record is None:
        fatal = next(
            (r for r in result.reasons if r != ischema.ValidationReason.INSTRUCTION_CONTENT_DROPPED.value),
            result.reasons[0] if result.reasons else ischema.ValidationReason.INVALID_SCHEMA.value,
        )
        return Derivation(False, fatal, None, None)

    record = result.record

    # b. sha256 marker must equal the independently recomputed hash.
    recomputed = ischema.compute_record_hash(record)
    if recomputed.lower() != marker_sha:
        return Derivation(False, ischema.ValidationReason.HASH_MISMATCH.value, None, None)

    redacted = ischema.redact_record(record)

    # d. defense-in-depth re-scan on the (already schema-topology-checked)
    #    free text -- validate() already rejects topology hits as fatal, so
    #    this is a second independent gate against a bypassed/forged
    #    filing path re-confirming what validate() found.
    free_text = (*redacted.symptom_facts, redacted.suspected_cause.hypothesis)
    if any(ischema.contains_topology_content(text) for text in free_text):
        return Derivation(False, ischema.ValidationReason.TOPOLOGY_CONTENT_BLOCKED.value, None, None)

    # c. coordinator attestation must exist on the card the marker was
    #    actually found on (never on ``record.kanban.incident_card_id``,
    #    which is an unverified field of the untrusted record itself).
    if not has_attestation(board, raw.task_id, record.component):
        return Derivation(False, ischema.ValidationReason.MISSING_ATTESTATION.value, None, None)

    return Derivation(True, None, record, redacted)


# ---------------------------------------------------------------------------
# Cap re-derivation (informational; never suppresses visibility)
# ---------------------------------------------------------------------------


def recompute_cap_divergence(conn: sqlite3.Connection, *, component: str, now: datetime) -> bool:
    """True if independently-recomputed board history shows > CAP_THRESHOLD
    open chains for ``component`` in the trailing window and this filing did
    not carry an escalate-human sign-off (checked by the caller).
    """
    window_start = (now - timedelta(hours=CAP_WINDOW_HOURS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = conn.execute(
        "SELECT incident_id, created_utc FROM incident_links WHERE component = ? AND created_utc >= ?",
        (component, window_start),
    ).fetchall()
    count = len({row["incident_id"] for row in rows if not _is_digest_key(row["incident_id"])})
    return count > CAP_THRESHOLD


# ---------------------------------------------------------------------------
# Issue title/body/labels
# ---------------------------------------------------------------------------


def build_issue_title(record: ischema.IncidentRecord) -> str:
    sha8 = record.deployed_identity.release_sha[:8]
    return f"[{record.severity}] {record.component}: {record.symptom_class} — {sha8}"




def _fence_safe(text: str) -> str:
    """Render-side belt-and-braces for untrusted free text inside ```text fences.

    The schema instruction-scan already drops backtick/heading-bearing text,
    but records validated by older code (or any future scan gap) must still
    not be able to break out of the fence (audit MAJOR, 2026-07-23).
    """
    return text.replace("`", "'")


def build_issue_body(
    record: ischema.IncidentRecord,
    redacted: ischema.IncidentRecord,
    *,
    board: str,
    task_id: str,
    flags: list[str],
) -> str:
    lines = [
        f"Severity: {record.severity}",
        f"Component: {record.component}",
        f"Symptom class: {record.symptom_class}",
        f"Status: {record.status}",
        f"Detected UTC: {record.detected_utc}",
        f"Validated UTC: {record.validated_utc}",
        f"Deployed identity: sha={record.deployed_identity.release_sha} digest={record.deployed_identity.release_digest}",
        f"Evidence digest: {record.evidence.digest_sha256}",
        f"Evidence refs: {', '.join(record.evidence.refs) if record.evidence.refs else '(none)'}",
        "",
        f"Suspected cause (confidence: {redacted.suspected_cause.confidence}):",
        "```text",
        _fence_safe(redacted.suspected_cause.hypothesis),
        "```",
    ]
    if redacted.symptom_facts:
        lines.append("")
        lines.append("Symptom facts:")
        for fact in redacted.symptom_facts:
            lines.extend(["```text", _fence_safe(fact), "```"])
    lines.extend(
        [
            "",
            f"Recurrence count: {record.recurrence_count}",
            f"Kanban board/card: {board}/{task_id}",
            f"Lookup: `oc kanban show {task_id}`",
            f"Flags: {', '.join(flags) if flags else '(none)'}",
            f"incident_id={record.incident_id}",
            "",
            DISCLAIMER_LINE,
        ]
    )
    return "\n".join(lines)


def build_digest_body(component: str, suppressed_count: int, sample: ischema.IncidentRecord | None) -> str:
    lines = [
        "Severity: SEV4",
        f"Component: {component}",
        f"Suppressed count: {suppressed_count}",
    ]
    if sample is not None:
        lines.append(f"Latest symptom class: {sample.symptom_class}")
        lines.append(f"Latest incident_id: {sample.incident_id}")
    lines.extend(["", DISCLAIMER_LINE])
    return "\n".join(lines)


def issue_labels(severity: str) -> list[str]:
    return ["incident", _SEVERITY_LABEL[severity], "auto-filed"]


def issue_priority(severity: str) -> int:
    return _SEVERITY_PRIORITY[severity]


def build_link_comment(*, incident_id: str, issue_key: str, issue_url: str) -> str:
    return f"{LINK_COMMENT_PREFIX} incident_id={incident_id} issue={issue_key} url={issue_url} updated_utc={utc_now_iso()}"


def build_escalation_comment(old_severity: str, new_severity: str) -> str:
    return (
        f"INCIDENT-SEVERITY-ESCALATED: {old_severity} -> {new_severity} at {utc_now_iso()}\n\n"
        "Priority and labels updated to match the new severity."
    )


# ---------------------------------------------------------------------------
# Linear write path (reuses the runner's MCP machinery exactly)
# ---------------------------------------------------------------------------


def _is_ratelimited(exc: Exception) -> bool:
    return "ratelimit" in str(exc).replace("_", "").replace("-", "").lower()


def _backoff_minutes(retry_count: int, *, ratelimited: bool) -> int:
    if ratelimited:
        return RATELIMIT_BACKOFF_MINUTES
    return min(BACKOFF_BASE_MINUTES * (2**retry_count), BACKOFF_MAX_MINUTES)


def _is_label_resolution_error(exc: Exception) -> bool:
    return "could not resolve label" in str(exc).lower()


def _create_issue(registry: Any, *, team_id: str, project: str, title: str, body: str, labels: list[str], priority: int) -> dict[str, Any]:
    args: dict[str, Any] = {
        "team": team_id,
        "title": title,
        "description": body,
        "project": project,
        "labels": labels,
        "priority": priority,
    }
    try:
        response = bridge.mcp_call(registry, "mcp__linear__save_issue", args)
    except Exception as exc:
        # Visibility first: a workspace missing the incident labels must not
        # defer the issue behind retry backoff — severity survives in the
        # title and the native priority field. Discovered live 2026-07-23.
        if not _is_label_resolution_error(exc):
            raise
        fallback = {key: value for key, value in args.items() if key != "labels"}
        response = bridge.mcp_call(registry, "mcp__linear__save_issue", fallback)
        response = dict(response) if isinstance(response, dict) else {"result": response}
        response["labels_missing"] = True
    issue = bridge.find_issue(response)
    if not issue:
        raise RuntimeError(f"Linear save_issue returned no issue for incident create: {response}")
    if isinstance(response, dict) and response.get("labels_missing"):
        issue = dict(issue)
        issue["labels_missing"] = True
    return issue


def _update_issue_severity(registry: Any, *, issue_key: str, labels: list[str], priority: int) -> None:
    try:
        bridge.mcp_call(registry, "mcp__linear__save_issue", {"id": issue_key, "labels": labels, "priority": priority})
    except Exception as exc:
        # Same visibility-first fallback as _create_issue: a label-less
        # workspace must not defer a severity ESCALATION behind retry backoff
        # (audit MINOR, 2026-07-23) -- priority alone still escalates.
        if not _is_label_resolution_error(exc):
            raise
        bridge.mcp_call(registry, "mcp__linear__save_issue", {"id": issue_key, "priority": priority})


def _close_issue(registry: Any, *, issue_key: str) -> None:
    bridge.mcp_call(registry, "mcp__linear__save_issue", {"id": issue_key, "state": "Done"})


def _comment_issue(registry: Any, *, issue_id: str, body: str) -> None:
    bridge.mcp_call(registry, "mcp__linear__save_comment", {"issueId": issue_id, "body": body})


# ---------------------------------------------------------------------------
# Per-candidate processing
# ---------------------------------------------------------------------------


@dataclass
class SyncContext:
    registry: Any
    conn: sqlite3.Connection
    board: str
    team: dict[str, Any]
    team_id: str
    component_registry: ischema.ComponentRegistry
    now: datetime

    @property
    def now_iso(self) -> str:
        """``self.now`` formatted -- ALWAYS use this (never the wall-clock
        ``utc_now_iso()``) for anything that later feeds a window/backoff
        comparison, so injecting ``now=`` into :func:`run_incident_sync` is
        actually deterministic end to end.
        """
        return self.now.strftime("%Y-%m-%dT%H:%M:%SZ")


def _process_non_sev4(ctx: SyncContext, raw: RawComment, record: ischema.IncidentRecord, redacted: ischema.IncidentRecord, flags: list[str]) -> dict[str, Any]:
    entry = ctx.component_registry.lookup(record.component)
    project = entry.linear_project if entry else None
    if project is None:
        return {"incident_id": record.incident_id, "action": "skipped", "reason": ischema.ValidationReason.UNKNOWN_COMPONENT.value}

    now_utc = ctx.now_iso
    row = reserve_incident(
        ctx.conn,
        incident_id=record.incident_id,
        board=ctx.board,
        task_id=raw.task_id,
        component=record.component,
        severity=record.severity,
        now_utc=now_utc,
    )

    # Backoff itself is enforced by the caller: the discovery loop only ever
    # sees a comment once (the cursor always advances past it, success or
    # failure -- see run_incident_sync), so a SECOND attempt at this
    # incident can only arrive via retry_pending(), which already filters
    # on next_retry_utc before calling back in here.
    title = build_issue_title(record)
    body = build_issue_body(record, redacted, board=ctx.board, task_id=raw.task_id, flags=flags)
    labels = issue_labels(record.severity)
    priority = issue_priority(record.severity)

    try:
        has_existing = bool(row["issue_id"])
        if has_existing:
            issue_key = row["issue_id"]
            escalated = False
            if _SEVERITY_RANK[record.severity] < _SEVERITY_RANK[row["severity"] or record.severity]:
                _update_issue_severity(ctx.registry, issue_key=issue_key, labels=labels, priority=priority)
                _comment_issue(ctx.registry, issue_id=issue_key, body=build_escalation_comment(row["severity"], record.severity))
                escalated = True
            if record.status == ischema.Status.RESOLVED.value:
                _close_issue(ctx.registry, issue_key=issue_key)
            action = "updated"
            issue = {"id": issue_key, "identifier": row["issue_id"], "url": row["issue_url"]}
        else:
            marker = f"incident_id={record.incident_id}"
            existing = bridge.find_existing_linear_issue(ctx.registry, team_id=ctx.team_id, team=ctx.team, marker=marker)
            if existing:
                issue = existing
                action = "created"  # adopted (crash-mid-create backstop), not a duplicate
            else:
                issue = _create_issue(
                    ctx.registry,
                    team_id=ctx.team_id,
                    project=project,
                    title=title,
                    body=body,
                    labels=labels,
                    priority=priority,
                )
                action = "created"
                if record.status == ischema.Status.RESOLVED.value:
                    _close_issue(ctx.registry, issue_key=str(issue.get("identifier") or issue.get("id")))
            escalated = False

        issue_key_out = str(issue.get("identifier") or issue.get("id"))
        issue_url_out = str(issue.get("url") or row["issue_url"] or "")

        finalize_incident(
            ctx.conn,
            record.incident_id,
            state=action,
            issue_id=issue_key_out,
            issue_url=issue_url_out,
            last_event_id=raw.id,
            severity=record.severity,
            digest_sha256=ischema.compute_record_hash(record),
            retry_count=0,
            next_retry_utc=None,
            skip_reason=None,
        )
        upsert_link_comment(
            ctx.board,
            raw.task_id,
            build_link_comment(incident_id=record.incident_id, issue_key=issue_key_out, issue_url=issue_url_out),
        )
        outcome = {"incident_id": record.incident_id, "action": action, "issue": issue_key_out, "escalated": escalated}
        if isinstance(issue, dict) and issue.get("labels_missing"):
            outcome["labels_missing"] = True
        return outcome
    except Exception as exc:
        ratelimited = _is_ratelimited(exc)
        retry_count = int(row["retry_count"] or 0) + 1
        next_retry_utc = (ctx.now + timedelta(minutes=_backoff_minutes(retry_count, ratelimited=ratelimited))).strftime("%Y-%m-%dT%H:%M:%SZ")
        # NOTE: last_event_id is deliberately NOT advanced here. It only
        # advances on a FINAL outcome (created/updated/skipped) -- advancing
        # it on a failed attempt would make the replay guard (comment id <=
        # last_event_id) mistake a legitimate retry of the same comment for
        # a replay and swallow it forever.
        finalize_incident(
            ctx.conn,
            record.incident_id,
            state="pending",
            severity=record.severity,
            retry_count=retry_count,
            next_retry_utc=next_retry_utc,
        )
        return {"incident_id": record.incident_id, "action": "pending", "error": str(exc), "ratelimited": ratelimited}


def _process_sev4(ctx: SyncContext, raw: RawComment, record: ischema.IncidentRecord, redacted: ischema.IncidentRecord) -> dict[str, Any]:
    entry = ctx.component_registry.lookup(record.component)
    project = entry.linear_project if entry else None
    now_utc = ctx.now_iso
    digest_id = _digest_key(record.component)

    digest_row = get_incident_link(ctx.conn, digest_id)
    if digest_row is None:
        digest_row = reserve_incident(
            ctx.conn,
            incident_id=digest_id,
            board=ctx.board,
            task_id=raw.task_id,
            component=record.component,
            severity="SEV4",
            now_utc=now_utc,
        )

    first_suppressed = _parse_utc(digest_row["first_suppressed_utc"])
    window_expired = first_suppressed is None or _minutes_between(ctx.now, first_suppressed) > SEV4_WINDOW_HOURS * 60

    digest_open = digest_row["state"] in ("created", "updated") and digest_row["issue_id"]

    if digest_open:
        # Digest issue already exists and is open: attach this occurrence,
        # never re-enter suppression counting while it stays open.
        issue_key = digest_row["issue_id"]
        issue_url = digest_row["issue_url"]
        _comment_issue(
            ctx.registry,
            issue_id=issue_key,
            body=f"Additional SEV4 occurrence: incident_id={record.incident_id} at {now_utc}",
        )
        finalize_incident(
            ctx.conn,
            digest_id,
            state="updated",
            suppressed_count=int(digest_row["suppressed_count"] or 0) + 1,
        )
        if get_incident_link(ctx.conn, record.incident_id) is None:
            reserve_incident(
                ctx.conn,
                incident_id=record.incident_id,
                board=ctx.board,
                task_id=raw.task_id,
                component=record.component,
                severity="SEV4",
                now_utc=now_utc,
            )
        finalize_incident(
            ctx.conn,
            record.incident_id,
            state="updated",
            issue_id=issue_key,
            issue_url=issue_url,
            last_event_id=raw.id,
            severity="SEV4",
        )
        upsert_link_comment(ctx.board, raw.task_id, build_link_comment(incident_id=record.incident_id, issue_key=issue_key, issue_url=issue_url))
        return {"incident_id": record.incident_id, "action": "updated", "issue": issue_key, "sev4": "attached-to-digest"}

    suppressed_count = 1 if window_expired else int(digest_row["suppressed_count"] or 0) + 1
    first_suppressed_utc = now_utc if window_expired else (digest_row["first_suppressed_utc"] or now_utc)

    if suppressed_count < SEV4_SUPPRESS_THRESHOLD:
        finalize_incident(
            ctx.conn,
            digest_id,
            state="skipped",
            suppressed_count=suppressed_count,
            first_suppressed_utc=first_suppressed_utc,
        )
        if get_incident_link(ctx.conn, record.incident_id) is None:
            reserve_incident(
                ctx.conn, incident_id=record.incident_id, board=ctx.board, task_id=raw.task_id, component=record.component, severity="SEV4", now_utc=now_utc
            )
        finalize_incident(
            ctx.conn,
            record.incident_id,
            state="skipped",
            last_event_id=raw.id,
            severity="SEV4",
            suppressed_count=suppressed_count,
            skip_reason="SEV4_SUPPRESSED",
        )
        return {"incident_id": record.incident_id, "action": "skipped", "reason": "SEV4_SUPPRESSED", "suppressed_count": suppressed_count}

    # Threshold reached: create ONE digest-style issue.
    title = f"[SEV4] {record.component}: recurrence digest — {suppressed_count} suppressed events"
    body = build_digest_body(record.component, suppressed_count, record)
    try:
        issue = _create_issue(
            ctx.registry,
            team_id=ctx.team_id,
            project=project or bridge.DEFAULT_LINEAR_PROJECT,
            title=title,
            body=body,
            labels=issue_labels("SEV4"),
            priority=issue_priority("SEV4"),
        )
    except Exception as exc:
        finalize_incident(ctx.conn, digest_id, state="skipped", suppressed_count=suppressed_count, first_suppressed_utc=first_suppressed_utc)
        return {"incident_id": record.incident_id, "action": "pending", "error": str(exc)}

    issue_key = str(issue.get("identifier") or issue.get("id"))
    issue_url = str(issue.get("url") or "")
    finalize_incident(
        ctx.conn,
        digest_id,
        state="created",
        issue_id=issue_key,
        issue_url=issue_url,
        suppressed_count=suppressed_count,
        first_suppressed_utc=first_suppressed_utc,
    )
    if get_incident_link(ctx.conn, record.incident_id) is None:
        reserve_incident(ctx.conn, incident_id=record.incident_id, board=ctx.board, task_id=raw.task_id, component=record.component, severity="SEV4", now_utc=now_utc)
    finalize_incident(
        ctx.conn,
        record.incident_id,
        state="created",
        issue_id=issue_key,
        issue_url=issue_url,
        last_event_id=raw.id,
        severity="SEV4",
        suppressed_count=suppressed_count,
    )
    upsert_link_comment(ctx.board, raw.task_id, build_link_comment(incident_id=record.incident_id, issue_key=issue_key, issue_url=issue_url))
    return {"incident_id": record.incident_id, "action": "created", "issue": issue_key, "sev4": "digest-created", "suppressed_count": suppressed_count}


def process_candidate(ctx: SyncContext, raw: RawComment) -> dict[str, Any]:
    derivation = rederive_record(raw, board=ctx.board, registry=ctx.component_registry, runbook_ids=frozenset(incident_runbooks.load_runbook_registry().keys()))
    if not derivation.ok or derivation.record is None:
        return {"comment_id": raw.id, "task_id": raw.task_id, "action": "skipped", "reason": derivation.reason}

    record = derivation.record
    redacted = derivation.redacted_record

    # f. replay guard -- per-incident, keyed by the sidecar's own watermark.
    existing = get_incident_link(ctx.conn, record.incident_id)
    if existing is not None and int(existing["last_event_id"] or 0) >= raw.id:
        return {"comment_id": raw.id, "incident_id": record.incident_id, "action": "skipped", "reason": ischema.ValidationReason.REPLAY_STALE_EVENT.value}

    flags: list[str] = []
    # Primary signal is the filing CLI's marker-line suffix; the comment-scan
    # fallback keeps older records (or coordinator-authored escalations) working.
    escalate_human = record_marker_escalates(raw.body) or has_escalate_human_marker(ctx.board, raw.task_id)
    if escalate_human:
        flags.append("escalate_human")
    elif recompute_cap_divergence(ctx.conn, component=record.component, now=ctx.now):
        flags.append("cap-divergence")

    if record.severity == ischema.Severity.SEV4.value:
        outcome = _process_sev4(ctx, raw, record, redacted)
    else:
        outcome = _process_non_sev4(ctx, raw, record, redacted, flags)
    outcome["comment_id"] = raw.id
    return outcome


# ---------------------------------------------------------------------------
# Resolution mirroring / orphan sweep / dead-man (sweep over existing rows)
# ---------------------------------------------------------------------------


def mirror_open_resolutions(ctx: SyncContext) -> list[dict[str, Any]]:
    """Kanban card completion (without a fresh ``resolved`` record) also
    closes the mirrored issue. Only Kanban state closes issues.
    """
    results: list[dict[str, Any]] = []
    rows = ctx.conn.execute(
        "SELECT * FROM incident_links WHERE board = ? AND state IN ('created','updated') AND issue_id != ''",
        (ctx.board,),
    ).fetchall()
    for row in rows:
        if _is_digest_key(row["incident_id"]):
            continue
        status = read_task_status(ctx.board, row["task_id"])
        if status not in ("done", "archived"):
            continue
        try:
            _close_issue(ctx.registry, issue_key=row["issue_id"])
        except Exception as exc:  # non-fatal; retried next pass
            results.append({"incident_id": row["incident_id"], "action": "close-failed", "error": str(exc)})
            continue
        finalize_incident(ctx.conn, row["incident_id"], state="updated")
        results.append({"incident_id": row["incident_id"], "action": "closed-on-card-completion"})
    return results


def sweep_orphans(ctx: SyncContext) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    rows = ctx.conn.execute(
        "SELECT * FROM incident_links WHERE board = ? AND state IN ('created','updated') AND issue_id != '' AND orphan_notice_sent = 0",
        (ctx.board,),
    ).fetchall()
    if board_is_available(ctx.board):
        return results
    for row in rows:
        try:
            _comment_issue(ctx.registry, issue_id=row["issue_id"], body=ORPHAN_COMMENT_BODY)
        except Exception as exc:
            results.append({"incident_id": row["incident_id"], "action": "orphan-notice-failed", "error": str(exc)})
            continue
        finalize_incident(ctx.conn, row["incident_id"], state="skipped", orphan_notice_sent=1, skip_reason="BOARD_ARCHIVED")
        results.append({"incident_id": row["incident_id"], "action": "orphan-swept"})
    return results


def check_deadman(ctx: SyncContext) -> list[dict[str, Any]]:
    warnings: list[dict[str, Any]] = []
    rows = ctx.conn.execute(
        "SELECT * FROM incident_links WHERE board = ? AND state = 'pending' AND issue_id = ''",
        (ctx.board,),
    ).fetchall()
    for row in rows:
        created = _parse_utc(row["created_utc"])
        if created is None or _minutes_between(ctx.now, created) < DEADMAN_MINUTES:
            continue
        details = {"incident_id": row["incident_id"], "board": ctx.board, "pending_minutes": _minutes_between(ctx.now, created)}
        record_sync_run(ctx.conn, f"deadman-{row['incident_id']}", "warning", DEADMAN_BLOCKER, details)
        warnings.append(details)
    return warnings


def _find_record_comment_for_incident(board: str, task_id: str, incident_id: str) -> RawComment | None:
    """Re-locate the ORIGINAL ``INCIDENT-RECORD-V1`` comment for a still-
    pending sidecar row, so a failed Linear attempt can be retried on a
    later pass without relying on the discovery cursor (which has already
    moved past this comment -- see :func:`retry_pending`).

    Only recomputes ``incident_id`` (cheap: normalize + derive), it does not
    re-run full ``validate()`` -- :func:`process_candidate` does that once
    the comment is handed back to it, exactly as on first discovery.
    """
    for comment in read_task_comments(board, task_id):
        if not comment.body.startswith(RECORD_MARKER_PREFIX):
            continue
        parsed = parse_record_marker(comment.body)
        if parsed is None:
            continue
        try:
            record_dict = json.loads(parsed[1])
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(record_dict, dict):
            continue
        component = record_dict.get("component")
        symptom_class = record_dict.get("symptom_class")
        deployed = record_dict.get("deployed_identity")
        occurrence = record_dict.get("occurrence")
        if not (isinstance(component, str) and isinstance(symptom_class, str) and isinstance(deployed, dict) and isinstance(occurrence, int)):
            continue
        release_sha = deployed.get("release_sha")
        if not isinstance(release_sha, str):
            continue
        try:
            candidate_id = ischema.derive_incident_id(ischema.normalize_component(component), symptom_class, release_sha, occurrence)
        except ValueError:
            continue
        if candidate_id == incident_id:
            return comment
    return None


def retry_pending(ctx: SyncContext) -> list[dict[str, Any]]:
    """Re-attempt Linear writes for sidecar rows still ``pending`` from a
    prior failed run, once their backoff window has elapsed. Independent of
    the discovery cursor (see :func:`_find_record_comment_for_incident`).
    """
    results: list[dict[str, Any]] = []
    rows = ctx.conn.execute(
        "SELECT * FROM incident_links WHERE board = ? AND state = 'pending' AND issue_id = ''",
        (ctx.board,),
    ).fetchall()
    for row in rows:
        incident_id = row["incident_id"]
        if _is_digest_key(incident_id):
            continue
        next_retry = _parse_utc(row["next_retry_utc"]) if row["next_retry_utc"] else None
        if next_retry is not None and ctx.now < next_retry:
            continue
        raw = _find_record_comment_for_incident(ctx.board, row["task_id"], incident_id)
        if raw is None:
            continue
        outcome = process_candidate(ctx, raw)
        outcome["retry"] = True
        results.append(outcome)
    return results


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def run_incident_sync(
    registry: Any,
    sidecar: sqlite3.Connection,
    *,
    board: str,
    team: dict[str, Any],
    team_id: str,
    run_id: str,
    limit: int = 200,
    now: str | None = None,
) -> dict[str, Any]:
    """Run one pass of the incident intake sync for ``board``.

    ``now`` (ISO-8601 UTC) may be injected for deterministic backoff/window
    tests; defaults to the real current time.
    """
    ensure_incident_schema(sidecar)
    now_dt = _parse_utc(now) or datetime.now(timezone.utc)

    component_registry = ischema.load_component_registry()
    ctx = SyncContext(
        registry=registry,
        conn=sidecar,
        board=board,
        team=team,
        team_id=team_id,
        component_registry=component_registry,
        now=now_dt,
    )

    cursor_scope = f"incident:{board}"
    after = bridge.get_cursor(sidecar, cursor_scope)
    candidates = read_incident_record_comments(board, after, limit)

    processed: list[dict[str, Any]] = []
    max_seen = after
    for raw in candidates:
        max_seen = max(max_seen, raw.id)
        try:
            processed.append(process_candidate(ctx, raw))
        except Exception as exc:  # a single bad candidate must not wedge the scan
            processed.append({"comment_id": raw.id, "action": "error", "error": str(exc)})

    if max_seen > after:
        bridge.set_cursor(sidecar, cursor_scope, max_seen)

    retries = retry_pending(ctx)
    resolutions = mirror_open_resolutions(ctx)
    orphans = sweep_orphans(ctx)
    deadman = check_deadman(ctx)

    details = {
        "board": board,
        "candidates_seen": len(candidates),
        "processed": processed,
        "retries": retries,
        "resolutions": resolutions,
        "orphans": orphans,
        "deadman_warnings": deadman,
        "cursor_before": after,
        "cursor_after": max_seen,
    }
    status = "warning" if deadman else "pass"
    record_sync_run(sidecar, run_id, status, "" if not deadman else DEADMAN_BLOCKER, details)
    return details
