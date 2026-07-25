"""Fault injection across the control plane (ADR 0005, Phase G).

Each test asserts what must happen when something goes *wrong*, which is
where a control plane earns its keep.  The recurring theme: every failure
mode must end somewhere explicit -- suspended, expired, denied, BLOCKED --
and never in a silent success.

Process-local: ``tmp_path`` SQLite, no gateway, no network, no model call.
"""

from __future__ import annotations

import sqlite3

import pytest

from hermes_cli import assurance, kanban_db, run_ledger, runner_policy, worktree_lease
from hermes_cli.assurance import Receipt
from hermes_cli.run_ledger import IllegalTransition, TerminalStateImmutable
from hermes_cli.worktree_lease import LeaseExpired, LeaseHeld, LeaseNotOwned

REPO = "/root/cp-work"
BRANCH = "feature/fault"

IDENTITY = {
    "repository": "Open-Computer-AI/OpenComputerV2",
    "base_sha": "a" * 40,
    "head_sha": "b" * 40,
    "spec_sha256": "c" * 64,
    "task_contract_sha256": "d" * 64,
    "instruction_bundle_sha256": "e" * 64,
}


@pytest.fixture()
def db(tmp_path):
    return tmp_path / "kanban.db"


@pytest.fixture()
def conn(db):
    c = kanban_db.connect(db_path=db)
    try:
        yield c
    finally:
        c.close()


def make_run(conn, *, stage="build", session="sess-1", **kw):
    return run_ledger.create_run(
        conn,
        task_id=kw.pop("task_id", "t-1"),
        pipeline_id="eng-1",
        stage=stage,
        input_identity=dict(kw.pop("identity", IDENTITY)),
        runner={"provider": "claude", "model_alias": "m", "external_session_id": session},
        environment={"capability_grant_ref": "g", "sandbox_policy_ref": "p"},
        **kw,
    )


# ---------------------------------------------------------------------------
# Process death mid-run
# ---------------------------------------------------------------------------


def test_process_killed_mid_running_never_becomes_succeeded(conn, db):
    """A worker that dies leaves a run that a later reader must not read as success."""
    run = make_run(conn)
    run_ledger.transition(conn, run.run_id, "running", actor="dispatcher", reason="claim")
    conn.close()  # simulate the process vanishing without a terminal transition

    reopened = kanban_db.connect(db_path=db)
    try:
        recovered = run_ledger.get_run(reopened, run.run_id)
        assert recovered.run_state == "running"
        assert recovered.ended_at is None
        assert not recovered.is_terminal

        # Recovery must move it somewhere explicit, and 'succeeded' is not
        # reachable from a heartbeat-loss path chosen by the recoverer.
        suspended = run_ledger.transition(
            reopened, run.run_id, "suspended", actor="recovery",
            reason="heartbeat lost", failure_class="heartbeat_lost",
        )
        assert suspended.run_state == "suspended"
        expired = run_ledger.transition(
            reopened, run.run_id, "expired", actor="recovery", reason="grace elapsed",
            failure_class="heartbeat_lost",
        )
        assert expired.run_state == "expired"
        assert expired.ended_at is not None
    finally:
        reopened.close()


def test_state_survives_reconnect(conn, db):
    """Control-plane state is durable across a gateway restart."""
    run = make_run(conn)
    run_ledger.transition(conn, run.run_id, "running", actor="d", reason="claim")
    run_ledger.transition(conn, run.run_id, "suspended", actor="d", reason="lost")
    conn.close()

    reopened = kanban_db.connect(db_path=db)
    try:
        record = run_ledger.get_run(reopened, run.run_id)
        assert record.run_state == "suspended"
        assert record.input_identity == IDENTITY
        assert record.attempt == 1
    finally:
        reopened.close()


def test_interrupted_run_cannot_be_silently_resumed_after_spec_change(conn):
    """The whole point of the resume predicate, exercised as a fault path."""
    run = make_run(conn)
    run_ledger.transition(conn, run.run_id, "running", actor="d", reason="claim")
    run_ledger.transition(conn, run.run_id, "suspended", actor="d", reason="killed")
    prior = run_ledger.get_run(conn, run.run_id)

    lease = {"owner_run_id": prior.run_id, "expires_at": 10**12, "released_at": None}
    changed = dict(IDENTITY, spec_sha256="NEW")
    decision = run_ledger.resume_decision(
        prior,
        {"stage": "build", "input_identity": changed,
         "environment": dict(prior.environment)},
        lease=lease,
    )
    assert decision.action == "NEW_ATTEMPT"
    assert "input_identity.spec_sha256" in decision.reasons


# ---------------------------------------------------------------------------
# Lease faults
# ---------------------------------------------------------------------------


def test_dead_lease_holder_does_not_block_the_branch_forever(conn):
    run_a = make_run(conn)
    run_b = make_run(conn, task_id="t-2")
    lease = worktree_lease.acquire(
        conn, repo_root=REPO, branch=BRANCH, worktree_path="/w/a",
        owner_run_id=run_a.run_id, ttl_seconds=60, now=1_000,
    )
    # The holder dies. It never releases.
    with pytest.raises(LeaseHeld):
        worktree_lease.acquire(
            conn, repo_root=REPO, branch=BRANCH, worktree_path="/w/b",
            owner_run_id=run_b.run_id, now=1_010,
        )
    # After expiry the branch frees up, and the dead lease is retained for audit.
    fresh = worktree_lease.acquire(
        conn, repo_root=REPO, branch=BRANCH, worktree_path="/w/b",
        owner_run_id=run_b.run_id, now=2_000,
    )
    assert fresh.owner_run_id == run_b.run_id
    dead = worktree_lease.get_lease(conn, lease.lease_id)
    assert dead.release_reason == "expired_liveness_unknown"
    assert dead.released_at == 2_000


def test_dead_holder_cannot_write_after_its_lease_expired(conn):
    """A process that wakes up late must not resume writing someone else's branch."""
    run_a = make_run(conn)
    lease = worktree_lease.acquire(
        conn, repo_root=REPO, branch=BRANCH, worktree_path="/w/a",
        owner_run_id=run_a.run_id, ttl_seconds=60, now=1_000,
    )
    with pytest.raises(LeaseExpired):
        worktree_lease.assert_writable(
            conn, lease.lease_id, owner_run_id=run_a.run_id, now=5_000
        )


def test_competing_writer_is_denied_and_leaves_an_audit_row(conn):
    run_a = make_run(conn)
    run_b = make_run(conn, task_id="t-2")
    held = worktree_lease.acquire(
        conn, repo_root=REPO, branch=BRANCH, worktree_path="/w/a",
        owner_run_id=run_a.run_id, now=1_000,
    )
    with pytest.raises(LeaseHeld):
        worktree_lease.acquire(
            conn, repo_root=REPO, branch=BRANCH, worktree_path="/w/b",
            owner_run_id=run_b.run_id, now=1_001,
        )
    rows = conn.execute(
        "SELECT lease_id, owner_run_id FROM worktree_leases WHERE repo_root = ? "
        "AND branch = ?", (REPO, BRANCH),
    ).fetchall()
    assert len(rows) == 1
    assert rows[0][0] == held.lease_id


def test_a_denied_acquisition_rolls_back_cleanly(conn):
    """An exception inside write_txn must not leave a half-written row."""
    run_a = make_run(conn)
    run_b = make_run(conn, task_id="t-2")
    worktree_lease.acquire(
        conn, repo_root=REPO, branch=BRANCH, worktree_path="/w/a",
        owner_run_id=run_a.run_id, now=1_000,
    )
    before = conn.execute("SELECT COUNT(*) FROM worktree_leases").fetchone()[0]
    with pytest.raises(LeaseHeld):
        worktree_lease.acquire(
            conn, repo_root=REPO, branch=BRANCH, worktree_path="/w/b",
            owner_run_id=run_b.run_id, now=1_001,
        )
    after = conn.execute("SELECT COUNT(*) FROM worktree_leases").fetchone()[0]
    assert after == before
    # The connection is still usable -- the rollback did not poison it.
    assert worktree_lease.active_write_lease(conn, REPO, BRANCH, now=1_002) is not None


def test_hijacking_another_runs_lease_is_denied(conn):
    run_a = make_run(conn)
    run_b = make_run(conn, task_id="t-2")
    lease = worktree_lease.acquire(
        conn, repo_root=REPO, branch=BRANCH, worktree_path="/w/a",
        owner_run_id=run_a.run_id, now=1_000,
    )
    with pytest.raises(LeaseNotOwned):
        worktree_lease.assert_writable(
            conn, lease.lease_id, owner_run_id=run_b.run_id, now=1_001
        )
    with pytest.raises(LeaseNotOwned):
        worktree_lease.release(conn, lease.lease_id, owner_run_id=run_b.run_id)


# ---------------------------------------------------------------------------
# Assurance faults
# ---------------------------------------------------------------------------


ATTEST_KEY = b"fault-injection-key"


def _synth(parent, review, security):
    return assurance.synthesize(parent, review, security, attestation_key=ATTEST_KEY)


def _receipt(kind, verdict, *, identity=None, session=None):
    import dataclasses
    unsigned = Receipt(
        kind=kind, verdict=verdict,
        input_identity=dict(identity or IDENTITY),
        run_id=1 if kind == "review" else 2,
        external_session_id=session or f"s-{kind}",
    )
    return dataclasses.replace(
        unsigned, attestation=assurance.compute_attestation(unsigned, ATTEST_KEY)
    )


def test_truncated_receipt_blocks(conn):
    """A receipt missing its identity binding is not evidence."""
    partial = Receipt(kind="review", verdict="PASS", input_identity={"repository": IDENTITY["repository"]})
    result = _synth(IDENTITY, partial, _receipt("security", "PASS"))
    assert result.verdict == "BLOCKED"
    assert result.failure_class == "receipt_invalid"


def test_security_veto_survives_a_confident_correctness_pass():
    result = _synth(
        IDENTITY, _receipt("review", "PASS"), _receipt("security", "REJECT")
    )
    assert result.verdict == "BLOCKED"
    assert result.failure_class == "security_veto"


def test_evaluator_unavailable_never_yields_pass(conn):
    """Fail closed: a missing evaluator is BLOCKED, not an absent objection."""
    run = make_run(conn, stage="eval")
    run_ledger.transition(conn, run.run_id, "running", actor="d", reason="claim")
    failed = run_ledger.transition(
        conn, run.run_id, "failed", actor="evaluator",
        reason="bubblewrap missing", failure_class="evaluator_unavailable",
    )
    assert failed.run_state == "failed"
    assert failed.failure_class == "evaluator_unavailable"
    assert failed.outcome_handoff_sha256 is None


def test_receipt_from_a_different_commit_blocks():
    stale = dict(IDENTITY, head_sha="f" * 40)
    result = _synth(
        IDENTITY, _receipt("review", "PASS", identity=stale), _receipt("security", "PASS")
    )
    assert result.verdict == "BLOCKED"


# ---------------------------------------------------------------------------
# Telemetry faults must not become availability faults
# ---------------------------------------------------------------------------


def test_trace_persistence_failure_does_not_block_dispatch():
    def unreachable(_run_record):
        raise ConnectionError("langfuse down")

    env = runner_policy.build_child_env(
        {"PATH": "/usr/bin", "HERMES_HOME": "/root/.hermes"},
        run_record={"run_id": 1},
        traceparent_hooks=[unreachable],
    )
    assert env["PATH"] == "/usr/bin"
    assert env["HERMES_HOME"] == "/root/.hermes"


def test_trace_data_cannot_stand_in_for_a_missing_receipt():
    """Losing a receipt must not be papered over with telemetry."""
    result = _synth(
        IDENTITY, {"trace_id": "t-1", "verdict": "PASS"}, _receipt("security", "PASS")
    )
    assert result.verdict == "BLOCKED"


# ---------------------------------------------------------------------------
# Runner faults
# ---------------------------------------------------------------------------


def test_router_outage_blocks_dispatch_rather_than_guessing():
    spec = runner_policy.resolve(None, "plan")

    def router_524(_spec):
        raise TimeoutError("OC Router 524")

    with pytest.raises(runner_policy.RunnerUnavailable):
        runner_policy.validate(spec, validator=router_524)


def test_budget_exhaustion_is_a_named_terminal_state(conn):
    run = make_run(conn)
    run_ledger.transition(conn, run.run_id, "running", actor="d", reason="claim")
    cancelled = run_ledger.transition(
        conn, run.run_id, "cancelled", actor="coordinator",
        reason="budget exhausted", failure_class="budget_exhausted",
    )
    assert cancelled.run_state == "cancelled"
    assert cancelled.failure_class == "budget_exhausted"
    assert cancelled.ended_at is not None
    # No zombie: a cancelled run cannot be revived.
    with pytest.raises(TerminalStateImmutable):
        run_ledger.transition(conn, run.run_id, "running", actor="worker", reason="still here")


# ---------------------------------------------------------------------------
# Retry storms
# ---------------------------------------------------------------------------


def test_retry_chain_is_bounded_by_evidence_not_by_hope(conn):
    """Every retry is a distinct, linked, countable row -- so it can be capped."""
    current = make_run(conn)
    chain_ids = [current.run_id]
    for i in range(3):
        run_ledger.transition(conn, current.run_id, "running", actor="d", reason="go")
        run_ledger.transition(
            conn, current.run_id, "failed", actor="d", reason="boom",
            failure_class="timeout",
        )
        current = run_ledger.new_linked_attempt(
            conn, current.run_id, actor="coordinator", reason=f"retry {i}"
        )
        chain_ids.append(current.run_id)

    assert current.attempt == 4
    assert run_ledger.attempt_chain(conn, current.run_id) == chain_ids
    # A coordinator can count attempts before deciding to retry again.
    assert len(run_ledger.attempt_chain(conn, current.run_id)) == 4


def test_a_failed_run_cannot_resurrect_itself(conn):
    """A worker cannot re-queue its own failed attempt to dodge a retry cap."""
    run = make_run(conn)
    run_ledger.transition(conn, run.run_id, "running", actor="d", reason="go")
    run_ledger.transition(conn, run.run_id, "failed", actor="d", reason="boom",
                          failure_class="internal_error")
    for target in ("queued", "running", "succeeded"):
        with pytest.raises(TerminalStateImmutable):
            run_ledger.transition(conn, run.run_id, target, actor="worker", reason="retry")
