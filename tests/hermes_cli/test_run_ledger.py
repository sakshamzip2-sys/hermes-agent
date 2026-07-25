"""Run-ledger tests: state machine, identity, resume predicate, retention.

Environment contract (ADR 0005 / Phase B test plan §1): every test here is
process-local.  A ``tmp_path`` SQLite file, no gateway, no network, no model
call, no privilege drop, and no read of any live config.
"""

from __future__ import annotations

import itertools
import json
import sqlite3
from unittest import mock

import pytest

from hermes_cli import kanban_db, run_ledger
from hermes_cli.run_ledger import (
    FAILURE_CLASSES,
    LEGAL_TRANSITIONS,
    NEW_ATTEMPT,
    RESUME,
    RUN_STATES,
    RUN_STATE_TO_TASK_STATUS,
    TERMINAL_RUN_STATES,
    IllegalTransition,
    InvalidFailureClass,
    PayloadRejected,
    RunLedgerError,
    TerminalStateImmutable,
    UnknownRun,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def db_path(tmp_path):
    # ``kanban_db.connect`` expects a Path, not a str.
    return tmp_path / "kanban.db"


@pytest.fixture()
def conn(db_path):
    c = kanban_db.connect(db_path=db_path)
    try:
        yield c
    finally:
        c.close()


def identity(**overrides):
    base = {
        "repository": "Open-Computer-AI/OpenComputerV2",
        "base_sha": "a" * 40,
        "head_sha": "b" * 40,
        "spec_sha256": "c" * 64,
        "task_contract_sha256": "d" * 64,
        "instruction_bundle_sha256": "e" * 64,
    }
    base.update(overrides)
    return base


def runner(**overrides):
    base = {
        "provider": "claude",
        "model_alias": "claude-opus-4-8",
        "reasoning_effort": "xhigh",
        "instruction_policy_version": "1",
        "external_session_id": "sess-1",
    }
    base.update(overrides)
    return base


def environment(**overrides):
    base = {
        "worktree_lease_id": "lease-1",
        "sandbox_policy_ref": "policy-1",
        "capability_grant_ref": "grant-1",
        "network_policy": "none",
    }
    base.update(overrides)
    return base


def make_run(conn, *, stage="build", **kwargs):
    kwargs.setdefault("task_id", "t-1")
    kwargs.setdefault("pipeline_id", "eng-1")
    kwargs.setdefault("input_identity", identity())
    kwargs.setdefault("runner", runner())
    kwargs.setdefault("environment", environment())
    return run_ledger.create_run(conn, stage=stage, **kwargs)


def live_lease(run, *, expires_at=10**12, released_at=None, mode="write",
               repo_root="/repo", branch="feature/x"):
    return {
        "owner_run_id": run.run_id,
        "expires_at": expires_at,
        "released_at": released_at,
        "mode": mode,
        "repo_root": repo_root,
        "branch": branch,
    }


# ---------------------------------------------------------------------------
# Environment guard -- runs first, fails loudly if a test drifts toward live state
# ---------------------------------------------------------------------------


def test_verification_environment_is_isolated(conn, db_path, tmp_path):
    row = conn.execute("PRAGMA database_list").fetchone()
    resolved = row[2]
    assert str(tmp_path) in resolved, f"test DB escaped tmp_path: {resolved}"
    assert "/root/.hermes" not in resolved
    assert ".hermes/kanban.db" not in resolved


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------


def test_schema_created_on_a_legacy_db(tmp_path):
    """A database built before this module existed gains the ledger table
    without any change to task_runs."""
    path = tmp_path / "legacy.db"
    legacy = sqlite3.connect(str(path))
    legacy.executescript(kanban_db.SCHEMA_SQL)
    legacy.execute(
        "INSERT INTO task_runs (task_id, status, started_at) VALUES (?, ?, ?)",
        ("legacy-task", "running", 1),
    )
    legacy.commit()
    before = [r[1] for r in legacy.execute("PRAGMA table_info(task_runs)")]
    legacy.close()

    c = kanban_db.connect(db_path=path)
    try:
        after = [r[1] for r in c.execute("PRAGMA table_info(task_runs)")]
        assert after == before, "task_runs was modified; the ledger owns its own table"
        assert run_ledger._table_exists(c, "control_plane_runs")
        row = c.execute("SELECT task_id, status FROM task_runs").fetchone()
        assert tuple(row) == ("legacy-task", "running")
    finally:
        c.close()


def test_ensure_schema_is_idempotent(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "x.db"))
    for _ in range(3):
        run_ledger.ensure_schema(conn)  # must not raise
    cols = [r[1] for r in conn.execute("PRAGMA table_info(control_plane_runs)")]
    assert len(cols) == len(set(cols))
    conn.close()


def test_ensure_schema_needs_no_task_runs(tmp_path):
    """The ledger no longer depends on task_runs existing at all, so a
    partial or concurrent migration cannot abort on it."""
    conn = sqlite3.connect(str(tmp_path / "partial.db"))
    conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY)")
    run_ledger.ensure_schema(conn)  # must not raise
    assert run_ledger._table_exists(conn, "control_plane_runs")
    conn.close()


# ---------------------------------------------------------------------------
# Creation
# ---------------------------------------------------------------------------


def test_create_starts_in_queued(conn):
    run = make_run(conn)
    assert run.run_state == "queued"
    assert run.attempt == 1
    assert run.prior_attempt_run_id is None
    assert run.stage == "build"
    assert run.pipeline_id == "eng-1"
    assert run.input_identity == identity()
    assert not run.is_terminal


def test_create_rejects_unknown_stage(conn):
    with pytest.raises(RunLedgerError, match="unknown stage"):
        make_run(conn, stage="not_a_stage")


def test_attempt_autoincrements_per_task_and_stage(conn):
    first = make_run(conn, stage="build")
    second = make_run(conn, stage="build")
    other_stage = make_run(conn, stage="eval")
    assert (first.attempt, second.attempt, other_stage.attempt) == (1, 2, 1)


def test_get_run_rejects_unknown_id(conn):
    with pytest.raises(UnknownRun):
        run_ledger.get_run(conn, 9999)


# ---------------------------------------------------------------------------
# State machine -- legal transitions
# ---------------------------------------------------------------------------

_LEGAL_EDGES = sorted(
    (src, dst) for src, dsts in LEGAL_TRANSITIONS.items() for dst in dsts
)


def _drive_to(conn, run_id, target):
    """Walk the legal graph from ``queued`` to ``target``."""
    routes = {
        "queued": [],
        "running": ["running"],
        "suspended": ["running", "suspended"],
        "succeeded": ["running", "succeeded"],
        "failed": ["running", "failed"],
        "timed_out": ["running", "timed_out"],
        "cancelled": ["cancelled"],
        "expired": ["running", "suspended", "expired"],
    }
    for step in routes[target]:
        fc = "internal_error" if step in ("failed", "timed_out", "expired") else None
        run_ledger.transition(conn, run_id, step, actor="test", reason="drive",
                              failure_class=fc)


@pytest.mark.parametrize("src,dst", _LEGAL_EDGES, ids=[f"{a}->{b}" for a, b in _LEGAL_EDGES])
def test_legal_transitions_accepted(conn, src, dst):
    run = make_run(conn)
    _drive_to(conn, run.run_id, src)
    fc = "internal_error" if dst in ("failed", "timed_out", "expired") else None
    result = run_ledger.transition(conn, run.run_id, dst, actor="test", reason="legal",
                                   failure_class=fc)
    assert result.run_state == dst
    assert run_ledger.get_run(conn, run.run_id).run_state == dst


_ILLEGAL_EDGES = sorted(
    (src, dst)
    for src, dst in itertools.product(RUN_STATES, RUN_STATES)
    if dst not in LEGAL_TRANSITIONS[src]
)


@pytest.mark.parametrize(
    "src,dst", _ILLEGAL_EDGES, ids=[f"{a}-x->{b}" for a, b in _ILLEGAL_EDGES]
)
def test_illegal_transitions_rejected(conn, src, dst):
    """Every edge NOT in the legal set raises and leaves state untouched."""
    run = make_run(conn)
    _drive_to(conn, run.run_id, src)
    before = run_ledger.get_run(conn, run.run_id)
    assert before.run_state == src

    fc = "internal_error" if dst in ("failed", "timed_out", "expired") else None
    with pytest.raises((IllegalTransition, TerminalStateImmutable)):
        run_ledger.transition(conn, run.run_id, dst, actor="test", reason="illegal",
                              failure_class=fc)

    after = run_ledger.get_run(conn, run.run_id)
    assert after.run_state == src, "state mutated despite a rejected transition"


def test_failed_to_queued_is_not_a_transition(conn):
    """A retry is a new linked attempt, never a state change."""
    run = make_run(conn)
    _drive_to(conn, run.run_id, "failed")
    with pytest.raises(TerminalStateImmutable):
        run_ledger.transition(conn, run.run_id, "queued", actor="test", reason="retry")
    assert ("failed", "queued") in _ILLEGAL_EDGES
    assert "queued" not in LEGAL_TRANSITIONS["failed"]


@pytest.mark.parametrize("terminal", sorted(TERMINAL_RUN_STATES))
def test_terminal_states_are_sealed(conn, terminal):
    run = make_run(conn)
    _drive_to(conn, run.run_id, terminal)
    sealed = run_ledger.get_run(conn, run.run_id)
    assert sealed.ended_at is not None

    for target in RUN_STATES:
        fc = "internal_error" if target in ("failed", "timed_out", "expired") else None
        with pytest.raises(TerminalStateImmutable):
            run_ledger.transition(conn, run.run_id, target, actor="test", reason="x",
                                  failure_class=fc)

    again = run_ledger.get_run(conn, run.run_id)
    assert again.run_state == terminal
    assert again.ended_at == sealed.ended_at


def test_duplicate_terminal_mutation_is_deterministic(conn):
    """The same terminal call twice raises the SAME type both times.

    Not "succeed then fail", not silently idempotent -- a partial write on
    the second call is the failure mode this guards.
    """
    run = make_run(conn)
    run_ledger.transition(conn, run.run_id, "running", actor="t", reason="start")
    run_ledger.transition(
        conn, run.run_id, "succeeded", actor="t", reason="done",
        outcome_handoff_sha256="f" * 64,
    )
    first = None
    second = None
    with pytest.raises(TerminalStateImmutable) as exc1:
        run_ledger.transition(conn, run.run_id, "succeeded", actor="t", reason="done")
    first = type(exc1.value)
    with pytest.raises(TerminalStateImmutable) as exc2:
        run_ledger.transition(conn, run.run_id, "succeeded", actor="t", reason="done")
    second = type(exc2.value)
    assert first is second

    record = run_ledger.get_run(conn, run.run_id)
    assert record.outcome_handoff_sha256 == "f" * 64


def test_transition_records_actor_and_reason(conn):
    run = make_run(conn)

    def events():
        return conn.execute(
            "SELECT payload FROM task_events "
            "WHERE kind = 'control_plane_run_state' ORDER BY id"
        ).fetchall()

    assert len(events()) == 1  # creation
    run_ledger.transition(conn, run.run_id, "running", actor="dispatcher", reason="claimed")
    rows = events()
    assert len(rows) == 2
    payload = json.loads(rows[-1][0])
    assert payload == {
        "cp_run_id": run.run_id,
        "from": "queued",
        "to": "running",
        "actor": "dispatcher",
        "reason": "claimed",
    }


def test_rejected_transition_records_no_event(conn):
    run = make_run(conn)
    _drive_to(conn, run.run_id, "failed")
    before = conn.execute(
        "SELECT COUNT(*) FROM task_events WHERE kind = 'control_plane_run_state'"
    ).fetchone()[0]
    with pytest.raises(TerminalStateImmutable):
        run_ledger.transition(conn, run.run_id, "running", actor="t", reason="x")
    after = conn.execute(
        "SELECT COUNT(*) FROM task_events WHERE kind = 'control_plane_run_state'"
    ).fetchone()[0]
    assert before == after


def test_concurrent_transition_one_winner(conn, db_path):
    """Two connections race the same transition; exactly one wins."""
    run = make_run(conn)
    other = kanban_db.connect(db_path=db_path)
    try:
        run_ledger.transition(conn, run.run_id, "running", actor="a", reason="first")
        with pytest.raises(IllegalTransition):
            run_ledger.transition(other, run.run_id, "running", actor="b", reason="second")
        assert run_ledger.get_run(other, run.run_id).run_state == "running"
    finally:
        other.close()


def test_cas_rejects_stale_read(conn):
    """The compare-and-swap is the backstop when the read is already stale.

    Simulated by handing ``transition`` a stale snapshot: the CAS must
    affect zero rows and raise rather than clobber the newer state.
    """
    run = make_run(conn)
    stale = run_ledger.get_run(conn, run.run_id)  # run_state == "queued"
    run_ledger.transition(conn, run.run_id, "running", actor="a", reason="real")

    with mock.patch.object(run_ledger, "get_run", return_value=stale):
        with pytest.raises(IllegalTransition, match="concurrently"):
            run_ledger.transition(conn, run.run_id, "running", actor="b", reason="stale")

    assert run_ledger.get_run(conn, run.run_id).run_state == "running"


# ---------------------------------------------------------------------------
# Legacy projection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("run_state,legacy", sorted(RUN_STATE_TO_TASK_STATUS.items()))
def test_run_state_projects_to_legacy_status(conn, run_state, legacy):
    """The projection is now *computed*, never written into task_runs."""
    run = make_run(conn)
    _drive_to(conn, run.run_id, run_state)
    record = run_ledger.get_run(conn, run.run_id)
    assert record.run_state == run_state
    assert record.status == legacy


def test_ledger_never_writes_into_task_runs(conn):
    """The regression this table move exists to prevent: a terminal ledger
    row becoming the 'latest run' for the rate-limit cooldown at
    kanban_db.py:8379 and masking a rate_limited outcome."""
    run = make_run(conn)
    _drive_to(conn, run.run_id, "succeeded")
    assert conn.execute("SELECT COUNT(*) FROM task_runs").fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM control_plane_runs"
    ).fetchone()[0] >= 1


def test_ledger_events_do_not_claim_a_task_runs_id(conn):
    """task_events.run_id refers to task_runs.id; a control-plane id from a
    different AUTOINCREMENT sequence would collide with that namespace."""
    run = make_run(conn)
    rows = conn.execute(
        "SELECT run_id, kind, payload FROM task_events WHERE kind = ?",
        ("control_plane_run_state",),
    ).fetchall()
    assert rows
    for run_id_col, _kind, payload in rows:
        assert run_id_col is None
        assert json.loads(payload)["cp_run_id"] == run.run_id


def test_attempt_uniqueness_is_a_database_property(conn):
    import sqlite3 as _sq
    run = make_run(conn)
    with pytest.raises(_sq.IntegrityError):
        conn.execute(
            "INSERT INTO control_plane_runs (task_id, stage, attempt, run_state,"
            " started_at) VALUES (?, ?, ?, ?, ?)",
            (run.task_id, run.stage, run.attempt, "queued", 1),
        )


def test_linked_attempt_requires_a_terminal_predecessor(conn):
    """Forking a running attempt produces two live attempts for one stage --
    the condition the worktree lease exists to prevent, reached from the
    other direction."""
    run = make_run(conn)
    run_ledger.transition(conn, run.run_id, "running", actor="t", reason="go")
    with pytest.raises(IllegalTransition, match="not terminal"):
        run_ledger.new_linked_attempt(conn, run.run_id, actor="c", reason="retry")


def test_projection_covers_every_run_state():
    assert set(RUN_STATE_TO_TASK_STATUS) == set(RUN_STATES)


def test_projection_targets_are_legacy_vocabulary():
    legacy_vocabulary = {
        "running", "done", "blocked", "crashed", "timed_out", "failed", "released",
    }
    assert set(RUN_STATE_TO_TASK_STATUS.values()) <= legacy_vocabulary


# ---------------------------------------------------------------------------
# Failure class
# ---------------------------------------------------------------------------


def test_failure_class_vocabulary_is_closed(conn):
    run = make_run(conn)
    run_ledger.transition(conn, run.run_id, "running", actor="t", reason="go")
    with pytest.raises(InvalidFailureClass):
        run_ledger.transition(
            conn, run.run_id, "failed", actor="t", reason="boom",
            failure_class="the model said it broke",
        )
    assert run_ledger.get_run(conn, run.run_id).run_state == "running"


@pytest.mark.parametrize("cls", sorted(FAILURE_CLASSES))
def test_every_declared_failure_class_is_accepted(conn, cls):
    run = make_run(conn)
    run_ledger.transition(conn, run.run_id, "running", actor="t", reason="go")
    result = run_ledger.transition(
        conn, run.run_id, "failed", actor="t", reason="boom", failure_class=cls
    )
    assert result.failure_class == cls


# ---------------------------------------------------------------------------
# Payload rejection -- the ledger holds references, never content
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "blob",
    [
        {"transcript": "user: hi"},
        {"prompt": "you are a helpful assistant"},
        {"messages": [{"role": "user", "content": "x"}]},
        {"raw_output": "..."},
        {"nested": {"chat_history": []}},
        {"outer": [{"system_prompt": "..."}]},
    ],
    ids=["transcript", "prompt", "messages", "raw_output", "nested", "in_list"],
)
def test_ledger_rejects_payload_fields(conn, blob):
    with pytest.raises(PayloadRejected):
        make_run(conn, environment={**environment(), **blob})


@pytest.mark.parametrize(
    "blob",
    [
        {"api_key": "sk-live-x"},
        {"ANTHROPIC_API_KEY": "sk-x"},
        {"secret": "x"},
        {"password": "x"},
        {"auth_token": "x"},
        {"nested": {"private_key": "x"}},
    ],
    ids=["api_key", "env_key", "secret", "password", "auth_token", "nested_private"],
)
def test_ledger_rejects_secret_shaped_fields(conn, blob):
    with pytest.raises(PayloadRejected):
        make_run(conn, runner={**runner(), **blob})


def test_run_record_public_surface_has_no_raw_transcript(conn):
    run = make_run(conn)
    public = run.public_dict()
    serialized = json.dumps(public)
    for forbidden in run_ledger.FORBIDDEN_PAYLOAD_KEYS:
        assert f'"{forbidden}"' not in serialized
    assert set(public) & {"transcript", "prompt", "messages", "raw_output"} == set()


def test_digest_and_reference_fields_are_accepted(conn):
    """The guard must not be so broad that legitimate references are refused."""
    run = make_run(
        conn,
        environment={
            "worktree_lease_id": "lease-9",
            "sandbox_policy_ref": "policy-v3",
            "capability_grant_ref": "grant-7",
            "network_policy": "allowlist",
        },
        input_identity=identity(),
    )
    assert run.environment["sandbox_policy_ref"] == "policy-v3"
    assert run.input_identity["spec_sha256"] == "c" * 64


def test_retention_fields_persist(conn):
    run = make_run(
        conn, retention={"transcript_ttl_seconds": 3600, "artifact_ttl_seconds": 604800}
    )
    reloaded = run_ledger.get_run(conn, run.run_id)
    assert reloaded.retention == {
        "transcript_ttl_seconds": 3600,
        "artifact_ttl_seconds": 604800,
    }


# ---------------------------------------------------------------------------
# Resume predicate
# ---------------------------------------------------------------------------


def _proposal(**overrides):
    base = {
        "stage": "build",
        "input_identity": identity(),
        "environment": environment(),
        "repo_root": "/repo",
        "branch": "feature/x",
    }
    base.update(overrides)
    return base


def test_resume_allowed_when_identity_matches_exactly(conn):
    run = make_run(conn)
    before = conn.execute("SELECT COUNT(*) FROM task_runs").fetchone()[0]

    decision = run_ledger.resume_decision(run, _proposal(), lease=live_lease(run))

    assert decision.action == RESUME
    assert decision.may_resume
    assert decision.reasons == ()
    after = conn.execute("SELECT COUNT(*) FROM task_runs").fetchone()[0]
    assert after == before, "resume_decision must be pure -- it created a row"


@pytest.mark.parametrize("field", run_ledger.IDENTITY_FIELDS)
def test_resume_denied_on_field_mismatch(conn, field):
    """Exhaustive over every identity field -- not representative, exhaustive."""
    run = make_run(conn)
    proposal = _proposal(input_identity=identity(**{field: "CHANGED"}))

    decision = run_ledger.resume_decision(run, proposal, lease=live_lease(run))

    assert decision.action == NEW_ATTEMPT
    assert f"input_identity.{field}" in decision.reasons


def test_resume_denied_on_stage_mismatch(conn):
    run = make_run(conn, stage="build")
    decision = run_ledger.resume_decision(
        run, _proposal(stage="eval"), lease=live_lease(run)
    )
    assert decision.action == NEW_ATTEMPT
    assert "stage" in decision.reasons


@pytest.mark.parametrize("field", run_ledger.ENVIRONMENT_MATCH_FIELDS)
def test_resume_denied_on_environment_mismatch(conn, field):
    run = make_run(conn)
    proposal = _proposal(environment=environment(**{field: "CHANGED"}))
    decision = run_ledger.resume_decision(run, proposal, lease=live_lease(run))
    assert decision.action == NEW_ATTEMPT
    assert f"environment.{field}" in decision.reasons


@pytest.mark.parametrize(
    "field,stage",
    [
        # The requirement is stage-dependent: a stage cannot require the
        # artifact it produces. ``plan`` produces the spec, ``build``
        # produces the head SHA -- so each is required only downstream.
        ("base_sha", "build"),
        ("task_contract_sha256", "build"),
        ("instruction_bundle_sha256", "build"),
        ("spec_sha256", "build"),
        ("head_sha", "eval"),
        ("head_sha", "assurance_security"),
    ],
    ids=["base@build", "contract@build", "instr@build", "spec@build", "head@eval", "head@sec"],
)
def test_resume_denied_on_missing_required_digest(conn, field, stage):
    """Both sides ``None`` on a required field is NOT a match. Absence != match."""
    run = make_run(conn, stage=stage, input_identity=identity(**{field: None}))
    proposal = _proposal(stage=stage, input_identity=identity(**{field: None}))

    decision = run_ledger.resume_decision(run, proposal, lease=live_lease(run))

    assert decision.action == NEW_ATTEMPT
    assert f"input_identity.{field}:missing" in decision.reasons


def test_plan_stage_does_not_require_spec_or_head(conn):
    """The planner produces the spec, so it cannot be required as its input."""
    run = make_run(conn, stage="plan", input_identity=identity(spec_sha256=None, head_sha=None))
    proposal = _proposal(
        stage="plan", input_identity=identity(spec_sha256=None, head_sha=None)
    )
    decision = run_ledger.resume_decision(run, proposal, lease=live_lease(run))
    assert decision.action == RESUME


def test_build_stage_does_not_require_head(conn):
    run = make_run(conn, stage="build", input_identity=identity(head_sha=None))
    proposal = _proposal(stage="build", input_identity=identity(head_sha=None))
    decision = run_ledger.resume_decision(run, proposal, lease=live_lease(run))
    assert decision.action == RESUME


def test_resume_denied_when_lease_missing(conn):
    run = make_run(conn)
    decision = run_ledger.resume_decision(run, _proposal(), lease=None)
    assert decision.action == NEW_ATTEMPT
    assert "lease:missing" in decision.reasons


def test_resume_denied_when_lease_expired(conn):
    run = make_run(conn)
    decision = run_ledger.resume_decision(
        run, _proposal(), lease=live_lease(run, expires_at=100), now=200
    )
    assert decision.action == NEW_ATTEMPT
    assert "lease:expired" in decision.reasons


def test_resume_denied_when_lease_released(conn):
    run = make_run(conn)
    decision = run_ledger.resume_decision(
        run, _proposal(), lease=live_lease(run, released_at=123)
    )
    assert decision.action == NEW_ATTEMPT
    assert "lease:released" in decision.reasons


def test_resume_denied_when_lease_owned_by_other_run(conn):
    run = make_run(conn)
    other = make_run(conn)
    decision = run_ledger.resume_decision(run, _proposal(), lease=live_lease(other))
    assert decision.action == NEW_ATTEMPT
    assert "lease:not_owned" in decision.reasons


def test_resume_denied_without_external_session(conn):
    run = make_run(conn, runner=runner(external_session_id=None))
    decision = run_ledger.resume_decision(run, _proposal(), lease=live_lease(run))
    assert decision.action == NEW_ATTEMPT
    assert "runner.external_session_id:missing" in decision.reasons


def test_resume_denial_reports_every_failing_field(conn):
    run = make_run(conn)
    proposal = _proposal(
        stage="eval",
        input_identity=identity(base_sha="X", spec_sha256="Y"),
        environment=environment(sandbox_policy_ref="Z"),
    )
    decision = run_ledger.resume_decision(run, proposal, lease=None)
    assert decision.action == NEW_ATTEMPT
    for expected in (
        "stage",
        "input_identity.base_sha",
        "input_identity.spec_sha256",
        "environment.sandbox_policy_ref",
        "lease:missing",
    ):
        assert expected in decision.reasons


# ---------------------------------------------------------------------------
# Linked attempts
# ---------------------------------------------------------------------------


def test_new_attempt_is_linked_and_increments(conn):
    first = make_run(conn)
    _drive_to(conn, first.run_id, "failed")

    second = run_ledger.new_linked_attempt(
        conn, first.run_id, actor="coordinator", reason="eval failed"
    )

    assert second.attempt == first.attempt + 1
    assert second.prior_attempt_run_id == first.run_id
    assert second.run_state == "queued"
    assert second.task_id == first.task_id
    assert second.pipeline_id == first.pipeline_id
    assert run_ledger.get_run(conn, first.run_id).run_state == "failed"


def test_new_attempt_carries_structured_summary_not_transcript(conn):
    first = make_run(conn)
    run_ledger.transition(conn, first.run_id, "running", actor="t", reason="go")
    run_ledger.transition(
        conn, first.run_id, "failed", actor="t", reason="boom",
        failure_class="timeout", outcome_handoff_sha256="9" * 64,
    )
    prior = run_ledger.get_run(conn, first.run_id)

    second = run_ledger.new_linked_attempt(conn, first.run_id, actor="c", reason="retry")

    serialized = json.dumps(second.public_dict())
    for forbidden in run_ledger.FORBIDDEN_PAYLOAD_KEYS:
        assert f'"{forbidden}"' not in serialized
    # The predecessor's structured outcome is reachable by link, not by copy.
    assert second.prior_attempt_run_id == prior.run_id
    assert prior.failure_class == "timeout"
    assert prior.outcome_handoff_sha256 == "9" * 64


def test_attempt_chain_is_traversable(conn):
    first = make_run(conn)
    _drive_to(conn, first.run_id, "failed")
    second = run_ledger.new_linked_attempt(conn, first.run_id, actor="c", reason="r1")
    _drive_to(conn, second.run_id, "failed")
    third = run_ledger.new_linked_attempt(conn, second.run_id, actor="c", reason="r2")

    chain = run_ledger.attempt_chain(conn, third.run_id)

    assert chain == [first.run_id, second.run_id, third.run_id]
    assert run_ledger.attempt_chain(conn, first.run_id) == [first.run_id]
    assert third.attempt == 3


def test_attempt_chain_rejects_a_cycle(conn):
    run = make_run(conn)
    conn.execute(
        "UPDATE control_plane_runs SET prior_attempt_run_id = ? WHERE run_id = ?",
        (run.run_id, run.run_id),
    )
    conn.commit()
    with pytest.raises(RunLedgerError, match="cycle"):
        run_ledger.attempt_chain(conn, run.run_id)


def test_resume_then_new_attempt_end_to_end(conn):
    """The whole point: a changed spec must not resume a stale session."""
    first = make_run(conn)
    run_ledger.transition(conn, first.run_id, "running", actor="t", reason="go")
    run_ledger.transition(conn, first.run_id, "suspended", actor="t", reason="lost")
    prior = run_ledger.get_run(conn, first.run_id)

    same = run_ledger.resume_decision(prior, _proposal(), lease=live_lease(prior))
    assert same.action == RESUME
    run_ledger.transition(conn, prior.run_id, "failed", actor="t", reason="give up",
                          failure_class="internal_error")
    prior = run_ledger.get_run(conn, prior.run_id)

    changed = run_ledger.resume_decision(
        prior,
        _proposal(input_identity=identity(spec_sha256="NEW")),
        lease=live_lease(prior),
    )
    assert changed.action == NEW_ATTEMPT

    successor = run_ledger.new_linked_attempt(
        conn, prior.run_id, actor="coordinator", reason="spec changed",
        input_identity=identity(spec_sha256="NEW"),
    )
    assert successor.prior_attempt_run_id == prior.run_id
    assert successor.input_identity["spec_sha256"] == "NEW"


def test_ensure_schema_tolerates_missing_task_runs(tmp_path):
    """A partially-built schema must not abort the whole migration pass.

    ``_migrate_add_optional_columns`` is called directly by tests and by
    concurrent migrators against databases where ``task_runs`` may not
    exist yet.  ``PRAGMA table_info`` on a missing table returns empty
    rather than raising, so the table's existence has to be checked
    explicitly.  Regression guard for exactly that.
    """
    partial = sqlite3.connect(str(tmp_path / "partial.db"))
    partial.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY)")
    run_ledger.ensure_schema(partial)  # must not raise
    assert run_ledger._table_exists(partial, "task_runs") is False
    partial.close()


# ---------------------------------------------------------------------------
# Regressions from the independent review
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "lease",
    [{}, {"owner_run_id": 1}, {"expires_at": 10**12},
     {"owner_run_id": 1, "expires_at": 10**12}],
    ids=["empty", "owner_only", "expiry_only", "no_mode_or_resource"],
)
def test_partial_lease_never_authorizes_a_resume(conn, lease):
    """Guarding each check on ``is not None`` made a *missing* key read as
    *satisfied*, so ``lease={}`` returned RESUME. Absence is not a match."""
    run = make_run(conn)
    decision = run_ledger.resume_decision(run, _proposal(), lease=lease)
    assert decision.action == NEW_ATTEMPT
    assert decision.reasons


def test_receipt_refs_go_through_the_payload_guard(conn):
    """The one ledger field carrying worker-produced data originally
    bypassed the guard entirely."""
    run = make_run(conn)
    run_ledger.transition(conn, run.run_id, "running", actor="t", reason="go")
    with pytest.raises(PayloadRejected):
        run_ledger.transition(
            conn, run.run_id, "succeeded", actor="t", reason="done",
            receipt_refs=[{"transcript": "user: hi\nassistant: hello"}],
        )
    assert run_ledger.get_run(conn, run.run_id).run_state == "running"


def test_outcome_handoff_must_be_a_digest(conn):
    run = make_run(conn)
    run_ledger.transition(conn, run.run_id, "running", actor="t", reason="go")
    with pytest.raises(RunLedgerError, match="64 lowercase hex"):
        run_ledger.transition(
            conn, run.run_id, "succeeded", actor="t", reason="done",
            outcome_handoff_sha256="the build went fine",
        )


@pytest.mark.parametrize(
    "value",
    ["sk-ant-api03-AAAAAAAAAAAAAAAAAAAA", "ghp_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
     "AKIAIOSFODNN7EXAMPLE", "-----BEGIN RSA PRIVATE KEY-----", "x" * 600],
    ids=["anthropic", "github", "aws", "pem", "oversized"],
)
def test_payload_guard_also_inspects_values(conn, value):
    """Key-name-only checking was defeated by renaming the key."""
    with pytest.raises(PayloadRejected):
        make_run(conn, environment={**environment(), "note": value})


def test_failure_class_cannot_survive_a_resume(conn):
    """COALESCE meant a suspended run's failure class persisted into the
    resumed run, so a healthy run reported as failed."""
    run = make_run(conn)
    run_ledger.transition(conn, run.run_id, "running", actor="t", reason="go")
    run_ledger.transition(conn, run.run_id, "suspended", actor="t", reason="lost",
                          failure_class="heartbeat_lost")
    assert run_ledger.get_run(conn, run.run_id).failure_class == "heartbeat_lost"
    resumed = run_ledger.transition(conn, run.run_id, "running", actor="t", reason="back")
    assert resumed.failure_class is None


def test_succeeded_cannot_carry_a_failure_class(conn):
    run = make_run(conn)
    run_ledger.transition(conn, run.run_id, "running", actor="t", reason="go")
    with pytest.raises(InvalidFailureClass):
        run_ledger.transition(conn, run.run_id, "succeeded", actor="t",
                              reason="done", failure_class="timeout")


@pytest.mark.parametrize("state", ["failed", "timed_out", "expired"])
def test_failing_states_require_a_failure_class(conn, state):
    run = make_run(conn)
    run_ledger.transition(conn, run.run_id, "running", actor="t", reason="go")
    if state == "expired":
        run_ledger.transition(conn, run.run_id, "suspended", actor="t",
                              reason="lost", failure_class="heartbeat_lost")
    with pytest.raises(InvalidFailureClass, match="requires a failure_class"):
        run_ledger.transition(conn, run.run_id, state, actor="t", reason="x")


def test_empty_string_digest_is_treated_as_absent(conn):
    """A caller normalizing missing digests to "" would otherwise match
    "" == "" and resume against an unnamed spec."""
    run = make_run(conn, input_identity=identity(spec_sha256=""))
    decision = run_ledger.resume_decision(
        run, _proposal(input_identity=identity(spec_sha256="")), lease=live_lease(run)
    )
    assert decision.action == NEW_ATTEMPT
    assert "input_identity.spec_sha256:missing" in decision.reasons
