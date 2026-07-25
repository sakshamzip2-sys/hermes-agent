"""Minimum viable run ledger for the Hermes engineering control plane.

Implements ADR 0005 (``docs/adr/0005-hermes-minimum-control-plane.md``):
a durable per-attempt record for every external worker Hermes spawns,
with a validated state machine and an exact-identity resume predicate.

Design notes that matter when editing this file:

* **Storage is ``task_runs``, not a new database.** That table already
  documents itself as "a historical attempt record ... a new row is
  created here" per claim (``kanban_db.py`` ``SCHEMA_SQL``), and it
  already participates in the module's WAL + ``BEGIN IMMEDIATE`` + CAS
  writer serialization.  Reusing that discipline is worth more than a
  clean-sheet schema; a second writer against the same task lifecycle
  with no transactional relationship to task status would be a
  correctness hazard, not an isolation benefit.
* **``run_state`` is a new column; legacy ``task_runs.status`` is left
  alone** and maintained as a deterministic projection, so existing
  Kanban readers keep working unchanged.
* **A retry is never a transition.**  ``failed -> queued`` does not
  exist.  Retrying means a new row with ``attempt = n + 1`` and
  ``prior_attempt_run_id`` set.  That is what makes "did we resume a
  stale context?" an auditable question instead of a guess.
* **The ledger stores digests and references, never payloads.**  Raw
  transcripts, prompts, model output and secrets are rejected at the
  boundary by :func:`_reject_payload`.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional, Sequence

from hermes_cli import kanban_db

__all__ = [
    "RUN_STATES",
    "TERMINAL_RUN_STATES",
    "LEGAL_TRANSITIONS",
    "RUN_STATE_TO_TASK_STATUS",
    "STAGES",
    "FAILURE_CLASSES",
    "RunLedgerError",
    "IllegalTransition",
    "TerminalStateImmutable",
    "InvalidFailureClass",
    "PayloadRejected",
    "UnknownRun",
    "RunRecord",
    "ResumeDecision",
    "ensure_schema",
    "create_run",
    "get_run",
    "transition",
    "new_linked_attempt",
    "attempt_chain",
    "resume_decision",
    "stage_required_identity",
]


# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

RUN_STATES = (
    "queued",
    "running",
    "suspended",
    "succeeded",
    "failed",
    "timed_out",
    "cancelled",
    "expired",
)

TERMINAL_RUN_STATES = frozenset(
    {"succeeded", "failed", "timed_out", "cancelled", "expired"}
)

#: The state machine.  Anything not listed here is rejected.  Note the
#: deliberate absence of ``failed -> queued``: a retry is a new linked
#: attempt, never a state change on the failed one.
LEGAL_TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"running", "cancelled"}),
    "running": frozenset(
        {"succeeded", "failed", "timed_out", "cancelled", "suspended"}
    ),
    "suspended": frozenset({"running", "failed", "expired", "cancelled"}),
    "succeeded": frozenset(),
    "failed": frozenset(),
    "timed_out": frozenset(),
    "cancelled": frozenset(),
    "expired": frozenset(),
}

#: Projection onto the pre-existing ``task_runs.status`` vocabulary
#: (``running | done | blocked | crashed | timed_out | failed | released``)
#: so legacy readers are unaffected.  The three non-terminal control-plane
#: states all mean "this attempt exists and has not concluded", which is
#: exactly what legacy ``running`` means; each terminal state maps to its
#: nearest legacy terminal.  ``blocked`` and ``crashed`` are never produced
#: by the ledger -- they remain reachable through the existing bespoke
#: task paths.
RUN_STATE_TO_TASK_STATUS = {
    "queued": "running",
    "running": "running",
    "suspended": "running",
    "succeeded": "done",
    "failed": "failed",
    "timed_out": "timed_out",
    "cancelled": "released",
    "expired": "released",
}

STAGES = (
    "plan",
    "build",
    "assurance",
    "assurance_review",
    "assurance_security",
    "eval",
    "deploy",
    "monitor",
)

#: Closed, sanitized vocabulary.  A free-text failure reason would defeat
#: the point of a "sanitized failure class" -- it would become a leak path.
FAILURE_CLASSES = frozenset(
    {
        "input_mismatch",
        "lease_denied",
        "lease_expired",
        "policy_rejected",
        "runner_unavailable",
        "budget_exhausted",
        "timeout",
        "heartbeat_lost",
        "receipt_invalid",
        "receipt_missing",
        "security_veto",
        "evaluator_unavailable",
        "internal_error",
    }
)

#: States for which a failure class is meaningful, and the subset that
#: requires one.  ``succeeded`` and ``cancelled`` must never carry one.
_FAILURE_CLASS_STATES = frozenset(
    {"suspended", "failed", "timed_out", "expired", "cancelled"}
)
_FAILURE_CLASS_REQUIRED = frozenset({"failed", "timed_out", "expired"})

_SHA256_RE = re.compile(r"[0-9a-f]{64}")

#: Identity fields compared by the resume predicate.  All of them, always
#: -- a partial comparison is how stale context gets resumed.
IDENTITY_FIELDS = (
    "repository",
    "base_sha",
    "head_sha",
    "spec_sha256",
    "task_contract_sha256",
    "instruction_bundle_sha256",
)

#: Environment references that must also match before a resume.
ENVIRONMENT_MATCH_FIELDS = ("capability_grant_ref", "sandbox_policy_ref")

_ALWAYS_REQUIRED_IDENTITY = (
    "repository",
    "base_sha",
    "task_contract_sha256",
    "instruction_bundle_sha256",
)

#: Stages that consume a spec produced upstream (the planner produces it,
#: so ``plan`` itself cannot require it).
_STAGES_REQUIRING_SPEC = frozenset(
    {"build", "assurance", "assurance_review", "assurance_security", "eval", "deploy"}
)

#: Stages that consume a candidate head SHA produced upstream (``build``
#: produces it, so ``build`` itself cannot require it).
_STAGES_REQUIRING_HEAD = frozenset(
    {"assurance", "assurance_review", "assurance_security", "eval", "deploy"}
)


def stage_required_identity(stage: str) -> tuple[str, ...]:
    """Identity fields that must be non-``None`` for *stage*."""
    required = list(_ALWAYS_REQUIRED_IDENTITY)
    if stage in _STAGES_REQUIRING_SPEC:
        required.append("spec_sha256")
    if stage in _STAGES_REQUIRING_HEAD:
        required.append("head_sha")
    return tuple(required)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class RunLedgerError(Exception):
    """Base class for run-ledger failures."""


class IllegalTransition(RunLedgerError):
    """A state transition that the state machine does not permit."""


class TerminalStateImmutable(RunLedgerError):
    """An attempt to mutate a run that has already reached a terminal state."""


class InvalidFailureClass(RunLedgerError):
    """A failure class outside the closed vocabulary."""


class PayloadRejected(RunLedgerError):
    """Raw transcript / prompt / secret-shaped content offered to the ledger."""


class UnknownRun(RunLedgerError):
    """No such run id."""


# ---------------------------------------------------------------------------
# Payload guard
# ---------------------------------------------------------------------------

#: Keys that carry model or human content rather than a reference to it.
FORBIDDEN_PAYLOAD_KEYS = frozenset(
    {
        "transcript",
        "raw_transcript",
        "transcripts",
        "prompt",
        "prompts",
        "messages",
        "chat_history",
        "conversation",
        "completion",
        "raw_output",
        "output_text",
        "stdout_raw",
        "stderr_raw",
        "system_prompt",
    }
)

_SECRET_KEY_RE = re.compile(
    r"(?i)(api[_-]?key|secret|token|password|passwd|credential|"
    r"private[_-]?key|authorization|bearer|session[_-]?key)"
)


#: A value longer than this is content, whatever the key is called.  Real
#: ledger values are digests, ids, paths and small integers.
MAX_VALUE_CHARS = 512

#: High-confidence secret *values*.  Deliberately narrow -- these are
#: vendor-prefixed shapes that essentially never occur by accident.
_SECRET_VALUE_RE = re.compile(
    r"(sk-ant-[A-Za-z0-9_-]{8,}|sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|"
    r"gho_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|"
    r"xox[baprs]-[A-Za-z0-9-]{10,}|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)


def _reject_payload(value: Any, *, path: str = "") -> None:
    """Refuse payload-shaped keys, oversized values, and known secret shapes.

    **What this is and is not.**  This is a boundary *lint*, not a proof
    that the ledger cannot hold a secret.  It catches three things: keys
    named like content (``transcript``, ``messages``), keys named like
    credentials (``api_key``), values long enough to be content rather
    than a reference, and values matching a small set of vendor-prefixed
    credential shapes.  It does **not** inspect arbitrary values for
    sensitivity, and a caller determined to store a secret under an
    innocuous short key will succeed.

    That limitation is stated plainly because the earlier version of this
    docstring implied a content guarantee, and the next engineer would
    reasonably have skipped the check that is actually needed.  The real
    defence is that callers pass digests and references; this guard exists
    to catch the honest mistake, not the motivated one.
    """
    if isinstance(value, str):
        if len(value) > MAX_VALUE_CHARS:
            raise PayloadRejected(
                f"{path or 'value'} is {len(value)} chars; the ledger stores "
                f"references, not content (limit {MAX_VALUE_CHARS})"
            )
        if _SECRET_VALUE_RE.search(value):
            raise PayloadRejected(
                f"{path or 'value'} matches a known credential shape"
            )
        return
    if isinstance(value, Mapping):
        for key, sub in value.items():
            key_str = str(key)
            where = f"{path}.{key_str}" if path else key_str
            if key_str.lower() in FORBIDDEN_PAYLOAD_KEYS:
                raise PayloadRejected(
                    f"run ledger stores references, not content: refused field {where!r}"
                )
            if _SECRET_KEY_RE.search(key_str):
                raise PayloadRejected(
                    f"run ledger refuses secret-shaped field {where!r}"
                )
            _reject_payload(sub, path=where)
    elif isinstance(value, (list, tuple)):
        for index, sub in enumerate(value):
            _reject_payload(sub, path=f"{path}[{index}]")


def _dump(value: Optional[Mapping[str, Any]], *, field: str) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise RunLedgerError(f"{field} must be a mapping, got {type(value).__name__}")
    _reject_payload(value, path=field)
    return json.dumps(dict(value), sort_keys=True, separators=(",", ":"))


def _load(raw: Optional[str]) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


# ---------------------------------------------------------------------------
# Schema (additive, idempotent -- matches the house migration pattern)
# ---------------------------------------------------------------------------

#: The ledger owns its own table.  It originally grafted 14 columns onto
#: ``task_runs``, reusing that table's WAL + ``BEGIN IMMEDIATE`` + CAS
#: discipline.  Reusing the *discipline* was right; reusing the *table* was
#: not -- ``write_txn`` works identically against a dedicated one, and
#: sharing meant ledger rows entered existing consumers' queries.  The
#: sharpest case: the rate-limit cooldown at ``kanban_db.py:8379-8383``
#: reads ``latest_run["outcome"] == "rate_limited"`` over
#: ``task_runs WHERE ended_at IS NOT NULL ORDER BY ended_at DESC LIMIT 1``.
#: A terminal ledger row (``outcome`` NULL) becomes that latest run, masks
#: the rate-limited one, and respawns the worker straight back into the
#: rate limit.  Same shape for the protocol-violation streak scan
#: (``:7786-7791``), ``latest_run()`` and ``list_runs()``.
LEDGER_SCHEMA = """
CREATE TABLE IF NOT EXISTS control_plane_runs (
    run_id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id                TEXT    NOT NULL,
    pipeline_id            TEXT,
    stage                  TEXT    NOT NULL,
    attempt                INTEGER NOT NULL,
    run_state              TEXT    NOT NULL,
    prior_attempt_run_id   INTEGER,
    input_identity         TEXT,
    runner                 TEXT,
    environment            TEXT,
    model_policy_version   TEXT,
    limits                 TEXT,
    started_at             INTEGER NOT NULL,
    ended_at               INTEGER,
    last_heartbeat_at      INTEGER,
    outcome_handoff_sha256 TEXT,
    receipt_refs           TEXT,
    failure_class          TEXT,
    retention              TEXT
);
"""

_LEDGER_INDEXES = (
    # UNIQUE: two dispatchers that both read MAX(attempt)=1 must not both
    # insert attempt 2. The read now happens inside the transaction, and
    # this is the backstop that makes that guarantee a database property.
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_cp_runs_attempt "
    "ON control_plane_runs(task_id, stage, attempt)",
    "CREATE INDEX IF NOT EXISTS idx_cp_runs_pipeline ON control_plane_runs(pipeline_id)",
    "CREATE INDEX IF NOT EXISTS idx_cp_runs_state ON control_plane_runs(run_state)",
    "CREATE INDEX IF NOT EXISTS idx_cp_runs_prior "
    "ON control_plane_runs(prior_attempt_run_id)",
)


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the ledger table and indexes.  Idempotent.

    Creates a dedicated table rather than touching ``task_runs``, so no
    pre-existing Kanban consumer can observe a ledger row.
    """
    conn.execute(LEDGER_SCHEMA)
    for statement in _LEDGER_INDEXES:
        conn.execute(statement)


def _ensured(conn: sqlite3.Connection) -> sqlite3.Connection:
    """Lazily guarantee the schema for callers that bypassed ``connect()``."""
    if not _table_exists(conn, "control_plane_runs"):
        ensure_schema(conn)
    return conn


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def _ensured(conn: sqlite3.Connection) -> sqlite3.Connection:
    """Lazily guarantee the schema for callers that bypassed ``connect()``."""
    if not _table_exists(conn, "task_runs"):
        return conn
    cols = {row[1] for row in conn.execute("PRAGMA table_info(task_runs)")}
    if "run_state" not in cols:
        ensure_schema(conn)
    return conn


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RunRecord:
    """One external-worker attempt."""

    run_id: int
    task_id: str
    pipeline_id: Optional[str]
    stage: Optional[str]
    attempt: int
    run_state: str
    prior_attempt_run_id: Optional[int]
    input_identity: dict[str, Any]
    runner: dict[str, Any]
    environment: dict[str, Any]
    model_policy_version: Optional[str]
    limits: dict[str, Any]
    started_at: Optional[int]
    ended_at: Optional[int]
    last_heartbeat_at: Optional[int]
    outcome_handoff_sha256: Optional[str]
    receipt_refs: list[Any]
    failure_class: Optional[str]
    retention: dict[str, Any]

    @property
    def is_terminal(self) -> bool:
        return self.run_state in TERMINAL_RUN_STATES

    @property
    def status(self) -> str:
        """Legacy-vocabulary rendering, computed rather than stored.

        Kept so a Kanban-shaped reader can render a ledger run, but it is
        never written into ``task_runs`` -- see :data:`LEDGER_SCHEMA`.
        """
        return RUN_STATE_TO_TASK_STATUS[self.run_state]

    def public_dict(self) -> dict[str, Any]:
        """Serializable form.  Carries references only -- never content."""
        return {
            "run_id": self.run_id,
            "task_id": self.task_id,
            "pipeline_id": self.pipeline_id,
            "stage": self.stage,
            "attempt": self.attempt,
            "run_state": self.run_state,
            "prior_attempt_run_id": self.prior_attempt_run_id,
            "input_identity": dict(self.input_identity),
            "runner": dict(self.runner),
            "environment": dict(self.environment),
            "model_policy_version": self.model_policy_version,
            "limits": dict(self.limits),
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "last_heartbeat_at": self.last_heartbeat_at,
            "outcome_handoff_sha256": self.outcome_handoff_sha256,
            "receipt_refs": list(self.receipt_refs),
            "failure_class": self.failure_class,
            "retention": dict(self.retention),
        }


_SELECT = """
    SELECT run_id, task_id, pipeline_id, stage, attempt, run_state,
           prior_attempt_run_id, input_identity, runner, environment,
           model_policy_version, limits, started_at, ended_at,
           last_heartbeat_at, outcome_handoff_sha256, receipt_refs,
           failure_class, retention
      FROM control_plane_runs
"""


def _row_to_record(row: Sequence[Any]) -> RunRecord:
    receipts = _load(row[16]).get("refs", []) if row[16] else []
    return RunRecord(
        run_id=int(row[0]),
        task_id=row[1],
        pipeline_id=row[2],
        stage=row[3],
        attempt=int(row[4]) if row[4] is not None else 1,
        run_state=row[5],
        prior_attempt_run_id=int(row[6]) if row[6] is not None else None,
        input_identity=_load(row[7]),
        runner=_load(row[8]),
        environment=_load(row[9]),
        model_policy_version=row[10],
        limits=_load(row[11]),
        started_at=row[12],
        ended_at=row[13],
        last_heartbeat_at=row[14],
        outcome_handoff_sha256=row[15],
        receipt_refs=list(receipts),
        failure_class=row[17],
        retention=_load(row[18]),
    )


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


def create_run(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    stage: str,
    input_identity: Mapping[str, Any],
    runner: Mapping[str, Any],
    pipeline_id: Optional[str] = None,
    environment: Optional[Mapping[str, Any]] = None,
    limits: Optional[Mapping[str, Any]] = None,
    retention: Optional[Mapping[str, Any]] = None,
    model_policy_version: Optional[str] = None,
    prior_attempt_run_id: Optional[int] = None,
    attempt: Optional[int] = None,
    profile: Optional[str] = None,
    actor: str = "coordinator",
    reason: str = "created",
    now: Optional[int] = None,
) -> RunRecord:
    """Register a new attempt in ``queued``."""
    if stage not in STAGES:
        raise RunLedgerError(f"unknown stage {stage!r}; expected one of {STAGES}")
    _ensured(conn)
    ts = int(now if now is not None else time.time())

    payload = {
        "input_identity": _dump(dict(input_identity), field="input_identity"),
        "runner": _dump(dict(runner), field="runner"),
        "environment": _dump(dict(environment or {}), field="environment"),
        "limits": _dump(dict(limits or {}), field="limits"),
        "retention": _dump(dict(retention or {}), field="retention"),
    }

    with kanban_db.write_txn(conn):
        # Read MAX(attempt) *inside* the IMMEDIATE transaction. Outside it,
        # two dispatchers both read 1 and both insert attempt 2; the UNIQUE
        # index on (task_id, stage, attempt) is the backstop.
        resolved_attempt = attempt
        if resolved_attempt is None:
            row = conn.execute(
                "SELECT COALESCE(MAX(attempt), 0) FROM control_plane_runs "
                "WHERE task_id = ? AND stage = ?",
                (task_id, stage),
            ).fetchone()
            resolved_attempt = int(row[0] or 0) + 1

        cur = conn.execute(
            """
            INSERT INTO control_plane_runs (
                task_id, pipeline_id, stage, attempt, run_state,
                prior_attempt_run_id, input_identity, runner, environment,
                model_policy_version, limits, retention, started_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task_id,
                pipeline_id,
                stage,
                resolved_attempt,
                "queued",
                prior_attempt_run_id,
                payload["input_identity"],
                payload["runner"],
                payload["environment"],
                model_policy_version,
                payload["limits"],
                payload["retention"],
                ts,
            ),
        )
        run_id = int(cur.lastrowid)
        _record_event(conn, task_id, run_id, None, "queued", actor, reason, ts)

    return get_run(conn, run_id)


def get_run(conn: sqlite3.Connection, run_id: int) -> RunRecord:
    _ensured(conn)
    row = conn.execute(_SELECT + " WHERE run_id = ?", (run_id,)).fetchone()
    if row is None:
        raise UnknownRun(f"no run with id {run_id}")
    return _row_to_record(row)


def transition(
    conn: sqlite3.Connection,
    run_id: int,
    new_state: str,
    *,
    actor: str,
    reason: str,
    failure_class: Optional[str] = None,
    outcome_handoff_sha256: Optional[str] = None,
    receipt_refs: Optional[Iterable[Any]] = None,
    now: Optional[int] = None,
) -> RunRecord:
    """Move *run_id* to *new_state*, or raise.

    The write is a compare-and-swap on ``run_state`` inside an IMMEDIATE
    transaction, so a concurrent second writer loses deterministically
    rather than clobbering.
    """
    if new_state not in RUN_STATES:
        raise IllegalTransition(f"unknown run_state {new_state!r}")
    if failure_class is not None and failure_class not in FAILURE_CLASSES:
        raise InvalidFailureClass(
            f"{failure_class!r} is not in the closed failure-class vocabulary"
        )

    _ensured(conn)
    current = get_run(conn, run_id)

    if current.is_terminal:
        raise TerminalStateImmutable(
            f"run {run_id} is sealed in {current.run_state!r}; "
            f"refusing transition to {new_state!r}"
        )
    if new_state not in LEGAL_TRANSITIONS[current.run_state]:
        raise IllegalTransition(
            f"{current.run_state!r} -> {new_state!r} is not a legal transition"
        )

    # ``receipt_refs`` is the one ledger field whose content originates
    # with an external worker, so it needs the payload guard more than any
    # other -- and it originally bypassed it entirely.
    receipts_blob = None
    if receipt_refs is not None:
        refs = list(receipt_refs)
        _reject_payload(refs, path="receipt_refs")
        receipts_blob = json.dumps({"refs": refs}, sort_keys=True)

    if outcome_handoff_sha256 is not None and not _SHA256_RE.fullmatch(
        str(outcome_handoff_sha256)
    ):
        raise RunLedgerError(
            "outcome_handoff_sha256 must be 64 lowercase hex characters; "
            "the ledger stores digests, not free text"
        )

    # A failure class describes a state the run is *in*. Letting it be set
    # on a non-failing transition -- or persist across a resume via
    # COALESCE -- produces a `succeeded` run that still reports `timeout`.
    if failure_class is not None and new_state not in _FAILURE_CLASS_STATES:
        raise InvalidFailureClass(
            f"failure_class is not meaningful for run_state {new_state!r}; "
            f"it applies to {sorted(_FAILURE_CLASS_STATES)}"
        )
    if new_state in _FAILURE_CLASS_REQUIRED and failure_class is None:
        raise InvalidFailureClass(
            f"transition to {new_state!r} requires a failure_class from the "
            "closed vocabulary"
        )

    ts = int(now if now is not None else time.time())
    ended_at = ts if new_state in TERMINAL_RUN_STATES else None

    with kanban_db.write_txn(conn):
        cur = conn.execute(
            """
            UPDATE control_plane_runs
               SET run_state = ?,
                   ended_at = COALESCE(?, ended_at),
                   failure_class = ?,
                   outcome_handoff_sha256 = COALESCE(?, outcome_handoff_sha256),
                   receipt_refs = COALESCE(?, receipt_refs)
             WHERE run_id = ? AND run_state = ?
            """,
            (
                new_state,
                ended_at,
                failure_class,
                outcome_handoff_sha256,
                receipts_blob,
                run_id,
                current.run_state,
            ),
        )
        if cur.rowcount != 1:
            # Someone else moved it between our read and our CAS. Re-read
            # so the rejection type matches the sequential path: a caller
            # that treats TerminalStateImmutable as "already done" and
            # retries on IllegalTransition would otherwise spin forever
            # depending only on interleaving.
            row = conn.execute(
                "SELECT run_state FROM control_plane_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            actual = (row[0] if row else None) or "queued"
            if actual in TERMINAL_RUN_STATES:
                raise TerminalStateImmutable(
                    f"run {run_id} was sealed in {actual!r} concurrently; "
                    f"refusing transition to {new_state!r}"
                )
            raise IllegalTransition(
                f"run {run_id} changed state concurrently ({actual!r}); "
                f"{current.run_state!r} -> {new_state!r} refused"
            )
        _record_event(
            conn, current.task_id, run_id, current.run_state, new_state, actor, reason, ts
        )

    return get_run(conn, run_id)


def new_linked_attempt(
    conn: sqlite3.Connection,
    prior_run_id: int,
    *,
    actor: str,
    reason: str,
    input_identity: Optional[Mapping[str, Any]] = None,
    runner: Optional[Mapping[str, Any]] = None,
    environment: Optional[Mapping[str, Any]] = None,
    now: Optional[int] = None,
) -> RunRecord:
    """Create the successor attempt for *prior_run_id*.

    This -- not a state transition -- is how a retry happens.
    """
    prior = get_run(conn, prior_run_id)
    if not prior.is_terminal:
        # Forking a running attempt produces two live attempts for one
        # stage -- exactly the condition the worktree lease exists to
        # prevent, arrived at from the other direction.
        raise IllegalTransition(
            f"run {prior_run_id} is {prior.run_state!r}, not terminal; "
            "conclude it before creating a linked successor"
        )
    return create_run(
        conn,
        task_id=prior.task_id,
        stage=prior.stage or "plan",
        pipeline_id=prior.pipeline_id,
        input_identity=dict(input_identity if input_identity is not None else prior.input_identity),
        runner=dict(runner if runner is not None else prior.runner),
        environment=dict(environment if environment is not None else prior.environment),
        limits=dict(prior.limits),
        retention=dict(prior.retention),
        model_policy_version=prior.model_policy_version,
        prior_attempt_run_id=prior.run_id,
        attempt=prior.attempt + 1,
        actor=actor,
        reason=reason,
        now=now,
    )


def attempt_chain(conn: sqlite3.Connection, run_id: int) -> list[int]:
    """Run ids from the root attempt to *run_id* inclusive."""
    chain: list[int] = []
    seen: set[int] = set()
    cursor: Optional[int] = run_id
    while cursor is not None:
        if cursor in seen:  # defensive: a cycle would loop forever
            raise RunLedgerError(f"attempt chain for run {run_id} contains a cycle")
        seen.add(cursor)
        record = get_run(conn, cursor)
        chain.append(record.run_id)
        cursor = record.prior_attempt_run_id
    chain.reverse()
    return chain


def _record_event(
    conn: sqlite3.Connection,
    task_id: str,
    run_id: int,
    from_state: Optional[str],
    to_state: str,
    actor: str,
    reason: str,
    ts: int,
) -> None:
    # ``run_id`` is left NULL on purpose: ``task_events.run_id`` refers to
    # ``task_runs.id``, and a control-plane run id drawn from a different
    # AUTOINCREMENT sequence would collide with that namespace and make a
    # ledger event look like a dispatcher run. The real id goes in payload.
    conn.execute(
        "INSERT INTO task_events (task_id, run_id, kind, payload, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            task_id,
            None,
            "control_plane_run_state",
            json.dumps(
                {
                    "cp_run_id": run_id,
                    "from": from_state,
                    "to": to_state,
                    "actor": actor,
                    "reason": reason,
                },
                sort_keys=True,
            ),
            ts,
        ),
    )


# ---------------------------------------------------------------------------
# Resume predicate
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ResumeDecision:
    """Outcome of the resume predicate.

    ``action`` is ``"RESUME"`` or ``"NEW_ATTEMPT"``.  ``reasons`` names
    every field that failed, so a denial is explainable rather than a
    bare boolean.
    """

    action: str
    reasons: tuple[str, ...] = ()

    @property
    def may_resume(self) -> bool:
        return self.action == "RESUME"


RESUME = "RESUME"
NEW_ATTEMPT = "NEW_ATTEMPT"


def resume_decision(
    prior: RunRecord,
    proposed: Mapping[str, Any],
    *,
    lease: Optional[Mapping[str, Any]] = None,
    now: Optional[int] = None,
) -> ResumeDecision:
    """Decide whether *prior* may be resumed for the *proposed* work.

    Resume requires exact equality on the stage, every identity field,
    and the capability/sandbox references, plus a currently-valid lease
    owned by *prior* and a recorded external session.  Anything else --
    including a required digest that is ``None`` on both sides -- yields
    a linked fresh attempt.  Absence is not a match.
    """
    reasons: list[str] = []
    ts = int(now if now is not None else time.time())

    proposed_stage = proposed.get("stage")
    if proposed_stage != prior.stage:
        reasons.append("stage")

    stage_for_requirements = proposed_stage if proposed_stage in STAGES else prior.stage
    required = stage_required_identity(stage_for_requirements or "plan")

    proposed_identity = proposed.get("input_identity") or {}
    if not isinstance(proposed_identity, Mapping):
        return ResumeDecision(NEW_ATTEMPT, ("input_identity:malformed",))

    # Set-equality as well as field-equality: an identity dimension added
    # later must not be silently ignored by a fixed allowlist.
    if set(proposed_identity) != set(prior.input_identity):
        reasons.append("input_identity:field_set_differs")

    for field in IDENTITY_FIELDS:
        prior_value = prior.input_identity.get(field)
        proposed_value = proposed_identity.get(field)
        if prior_value != proposed_value:
            reasons.append(f"input_identity.{field}")
        elif field in required and not prior_value:
            # Equal, but absent on a field this stage requires. ``not`` and
            # not ``is None`` on purpose: a caller that normalizes missing
            # digests to "" (the shape you get from os.environ.get(k, "")
            # or shell capture) would otherwise match "" == "" and resume.
            reasons.append(f"input_identity.{field}:missing")

    proposed_env = proposed.get("environment") or {}
    for field in ENVIRONMENT_MATCH_FIELDS:
        if prior.environment.get(field) != proposed_env.get(field):
            reasons.append(f"environment.{field}")

    if not prior.runner.get("external_session_id"):
        reasons.append("runner.external_session_id:missing")

    # Every check below is *positive*: a missing key is a denial, never a
    # pass. Guarding each on ``is not None`` -- the shape this code had
    # first -- meant an empty dict satisfied all of them, so `lease={}`
    # authorized a resume. That is the same "absence is not a match" rule
    # the identity loop above implements, and it has to hold here too.
    if lease is None:
        reasons.append("lease:missing")
    else:
        if lease.get("released_at") is not None:
            reasons.append("lease:released")

        if lease.get("mode") != "write":
            reasons.append("lease:not_write")

        expires_at = lease.get("expires_at")
        if expires_at is None:
            reasons.append("lease:expires_at:missing")
        else:
            try:
                expired = int(expires_at) <= ts
            except (TypeError, ValueError):
                reasons.append("lease:expires_at:invalid")
                expired = True
            if expired:
                reasons.append("lease:expired")

        owner = lease.get("owner_run_id")
        if owner is None:
            reasons.append("lease:owner:missing")
        else:
            try:
                owned = int(owner) == prior.run_id
            except (TypeError, ValueError):
                owned = False
            if not owned:
                reasons.append("lease:not_owned")

        # A lease is only meaningful for the resource it names. Without
        # these the seam would authorize resuming work on branch A using a
        # lease held on branch B of a different repository.
        proposed_repo = proposed.get("repo_root")
        proposed_branch = proposed.get("branch")
        if proposed_repo is not None and lease.get("repo_root") != proposed_repo:
            reasons.append("lease:repo_mismatch")
        if proposed_branch is not None and lease.get("branch") != proposed_branch:
            reasons.append("lease:branch_mismatch")

    if reasons:
        return ResumeDecision(NEW_ATTEMPT, tuple(reasons))
    return ResumeDecision(RESUME)
