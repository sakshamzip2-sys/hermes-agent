"""Worktree lease tests: single-writer enforcement, expiry, ownership.

Process-local: a ``tmp_path`` SQLite file. No git command is ever run, no
gateway, no network.
"""

from __future__ import annotations

import pytest

from hermes_cli import kanban_db, worktree_lease
from hermes_cli.worktree_lease import (
    LeaseAlreadyReleased,
    LeaseError,
    LeaseExpired,
    LeaseHeld,
    LeaseNotOwned,
    UnknownLease,
)

REPO = "/root/cp-work"
BRANCH = "feature/x"


@pytest.fixture()
def conn(tmp_path):
    c = kanban_db.connect(db_path=tmp_path / "kanban.db")
    worktree_lease.ensure_schema(c)
    try:
        yield c
    finally:
        c.close()


def take(conn, *, owner, branch=BRANCH, mode="write", ttl=3600, now=1_000):
    return worktree_lease.acquire(
        conn,
        repo_root=REPO,
        branch=branch,
        worktree_path=f"{REPO}/.worktrees/{owner}",
        owner_run_id=owner,
        mode=mode,
        ttl_seconds=ttl,
        now=now,
    )


# ---------------------------------------------------------------------------
# Acquisition
# ---------------------------------------------------------------------------


def test_acquire_returns_lease_with_owner_and_expiry(conn):
    lease = take(conn, owner=1)
    assert lease.owner_run_id == 1
    assert lease.repo_root == REPO
    assert lease.branch == BRANCH
    assert lease.mode == "write"
    assert lease.acquired_at == 1_000
    assert lease.expires_at == 4_600
    assert lease.released_at is None
    assert lease.is_live(now=1_001)


def test_acquire_rejects_unknown_mode(conn):
    with pytest.raises(LeaseError, match="unknown lease mode"):
        take(conn, owner=1, mode="exclusive")


def test_unknown_lease_id_raises(conn):
    with pytest.raises(UnknownLease):
        worktree_lease.get_lease(conn, "wt_nope")


# ---------------------------------------------------------------------------
# Single writer -- the core invariant
# ---------------------------------------------------------------------------


def test_duplicate_writer_denied(conn):
    first = take(conn, owner=1)
    with pytest.raises(LeaseHeld, match="already write-leased"):
        take(conn, owner=2)

    live = conn.execute(
        "SELECT COUNT(*) FROM worktree_leases WHERE mode='write' AND released_at IS NULL"
    ).fetchone()[0]
    assert live == 1, "a denied acquisition still created a row"
    assert worktree_lease.active_write_lease(conn, REPO, BRANCH, now=1_001).lease_id == first.lease_id


def test_duplicate_writer_denied_across_connections(conn, tmp_path):
    """Two connections race the same branch; exactly one holds it."""
    take(conn, owner=1)
    other = kanban_db.connect(db_path=tmp_path / "kanban.db")
    try:
        with pytest.raises(LeaseHeld):
            worktree_lease.acquire(
                other,
                repo_root=REPO,
                branch=BRANCH,
                worktree_path=f"{REPO}/.worktrees/2",
                owner_run_id=2,
                now=1_000,
            )
    finally:
        other.close()


def test_unique_index_is_the_real_enforcement(conn):
    """The DB, not a Python read-then-write, holds the invariant."""
    take(conn, owner=1)
    import sqlite3

    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO worktree_leases (lease_id, repo_root, branch, worktree_path,"
            " owner_run_id, mode, acquired_at, expires_at)"
            " VALUES ('wt_raw', ?, ?, '/x', 99, 'write', 1, 99999)",
            (REPO, BRANCH),
        )


def test_different_branches_do_not_contend(conn):
    a = take(conn, owner=1, branch="feature/a")
    b = take(conn, owner=2, branch="feature/b")
    assert a.lease_id != b.lease_id
    assert a.is_live(now=1_001) and b.is_live(now=1_001)


# ---------------------------------------------------------------------------
# Expiry -- evaluated at use, never by a sweeper
# ---------------------------------------------------------------------------


def test_expired_lease_cannot_be_used_to_write(conn):
    lease = take(conn, owner=1, ttl=10, now=1_000)
    with pytest.raises(LeaseExpired):
        worktree_lease.assert_writable(conn, lease.lease_id, owner_run_id=1, now=2_000)


def test_expired_lease_is_reacquirable_by_a_new_run(conn):
    """A crashed worker must not hold a branch hostage forever."""
    stale = take(conn, owner=1, ttl=10, now=1_000)
    fresh = take(conn, owner=2, ttl=3600, now=2_000)

    assert fresh.lease_id != stale.lease_id
    assert fresh.owner_run_id == 2

    reaped = worktree_lease.get_lease(conn, stale.lease_id)
    assert reaped.released_at == 2_000
    assert reaped.release_reason == "expired_liveness_unknown"
    # Retained for audit, not deleted.
    assert worktree_lease.get_lease(conn, stale.lease_id) is not None


def test_active_write_lease_ignores_expired(conn):
    take(conn, owner=1, ttl=10, now=1_000)
    assert worktree_lease.active_write_lease(conn, REPO, BRANCH, now=2_000) is None


def test_expiry_is_not_swept_in_background(conn):
    """Nothing mutates the row until someone *uses* the lease.

    A background sweeper that stops running -- which is what happens when
    the gateway is down -- would leave leases valid forever.
    """
    lease = take(conn, owner=1, ttl=10, now=1_000)
    row = conn.execute(
        "SELECT released_at FROM worktree_leases WHERE lease_id = ?", (lease.lease_id,)
    ).fetchone()
    assert row[0] is None
    assert worktree_lease.get_lease(conn, lease.lease_id).is_expired(now=2_000)


# ---------------------------------------------------------------------------
# Ownership
# ---------------------------------------------------------------------------


def test_release_requires_ownership(conn):
    lease = take(conn, owner=1)
    with pytest.raises(LeaseNotOwned, match="may not release"):
        worktree_lease.release(conn, lease.lease_id, owner_run_id=2)

    still = worktree_lease.get_lease(conn, lease.lease_id)
    assert still.released_at is None
    assert still.is_live(now=1_001)


def test_release_by_owner_succeeds_and_records_reason(conn):
    lease = take(conn, owner=1)
    released = worktree_lease.release(
        conn, lease.lease_id, owner_run_id=1, reason="completed", now=1_500
    )
    assert released.released_at == 1_500
    assert released.release_reason == "completed"
    assert worktree_lease.active_write_lease(conn, REPO, BRANCH, now=1_501) is None


def test_release_is_not_silently_repeatable(conn):
    lease = take(conn, owner=1)
    worktree_lease.release(conn, lease.lease_id, owner_run_id=1, now=1_500)
    with pytest.raises(LeaseAlreadyReleased):
        worktree_lease.release(conn, lease.lease_id, owner_run_id=1, now=1_600)


def test_released_lease_cannot_be_used_to_write(conn):
    lease = take(conn, owner=1)
    worktree_lease.release(conn, lease.lease_id, owner_run_id=1, now=1_500)
    with pytest.raises(LeaseAlreadyReleased):
        worktree_lease.assert_writable(conn, lease.lease_id, owner_run_id=1, now=1_600)


def test_release_frees_the_branch_for_a_new_writer(conn):
    first = take(conn, owner=1)
    worktree_lease.release(conn, first.lease_id, owner_run_id=1, now=1_500)
    second = take(conn, owner=2, now=1_600)
    assert second.owner_run_id == 2


def test_assert_writable_rejects_non_owner(conn):
    lease = take(conn, owner=1)
    with pytest.raises(LeaseNotOwned):
        worktree_lease.assert_writable(conn, lease.lease_id, owner_run_id=2, now=1_001)


def test_assert_writable_accepts_owner(conn):
    lease = take(conn, owner=1)
    assert (
        worktree_lease.assert_writable(
            conn, lease.lease_id, owner_run_id=1, now=1_001
        ).lease_id
        == lease.lease_id
    )


# ---------------------------------------------------------------------------
# Read mode
# ---------------------------------------------------------------------------


def test_read_leases_coexist(conn):
    """Baseline/detached worktrees must not contend with each other."""
    a = take(conn, owner=1, mode="read")
    b = take(conn, owner=2, mode="read")
    assert a.lease_id != b.lease_id
    assert a.released_at is None and b.released_at is None


def test_read_lease_does_not_grant_write(conn):
    lease = take(conn, owner=1, mode="read")
    with pytest.raises(LeaseNotOwned, match="requires a 'write' lease"):
        worktree_lease.assert_writable(conn, lease.lease_id, owner_run_id=1, now=1_001)


def test_read_lease_does_not_block_a_writer(conn):
    take(conn, owner=1, mode="read")
    writer = take(conn, owner=2, mode="write")
    assert writer.mode == "write"


# ---------------------------------------------------------------------------
# Interop with the run ledger's resume predicate
# ---------------------------------------------------------------------------


def test_as_mapping_matches_resume_predicate_shape(conn):
    from hermes_cli import run_ledger

    lease = take(conn, owner=7)
    mapping = lease.as_mapping()
    assert set(mapping) >= {
        "owner_run_id", "expires_at", "released_at", "mode", "repo_root", "branch",
    }

    record = run_ledger.create_run(
        conn,
        task_id="t-1",
        stage="build",
        input_identity={
            "repository": "r",
            "base_sha": "a" * 40,
            "head_sha": None,
            "spec_sha256": "c" * 64,
            "task_contract_sha256": "d" * 64,
            "instruction_bundle_sha256": "e" * 64,
        },
        runner={"provider": "claude", "external_session_id": "s1"},
        environment={"capability_grant_ref": "g", "sandbox_policy_ref": "p"},
    )
    proposal = {
        "stage": "build",
        "input_identity": dict(record.input_identity),
        "environment": dict(record.environment),
        "repo_root": REPO,
        "branch": BRANCH,
    }
    owned = dict(mapping, owner_run_id=record.run_id)
    assert run_ledger.resume_decision(record, proposal, lease=owned, now=1_001).action == "RESUME"
    assert (
        run_ledger.resume_decision(record, proposal, lease=mapping, now=1_001).action
        == "NEW_ATTEMPT"
    )


def test_read_lease_on_another_branch_cannot_authorize_a_resume(conn):
    """The seam previously dropped mode/repo/branch, so a READ lease on an
    unrelated branch of an unrelated repo authorized a resume."""
    from hermes_cli import run_ledger

    record = run_ledger.create_run(
        conn, task_id="t-9", stage="build",
        input_identity={
            "repository": "r", "base_sha": "a" * 40, "head_sha": None,
            "spec_sha256": "c" * 64, "task_contract_sha256": "d" * 64,
            "instruction_bundle_sha256": "e" * 64,
        },
        runner={"provider": "claude", "external_session_id": "s1"},
        environment={"capability_grant_ref": "g", "sandbox_policy_ref": "p"},
    )
    proposal = {
        "stage": "build",
        "input_identity": dict(record.input_identity),
        "environment": dict(record.environment),
        "repo_root": REPO,
        "branch": BRANCH,
    }
    wrong = worktree_lease.acquire(
        conn, repo_root="/other/repo", branch="feature/unrelated",
        worktree_path="/x", owner_run_id=record.run_id, mode="read", now=1_000,
    )
    decision = run_ledger.resume_decision(
        record, proposal, lease=wrong.as_mapping(), now=1_001
    )
    assert decision.action == "NEW_ATTEMPT"
    assert "lease:not_write" in decision.reasons
    assert "lease:repo_mismatch" in decision.reasons
    assert "lease:branch_mismatch" in decision.reasons


def test_a_live_owner_is_not_reaped(conn):
    """TTL expiry is not evidence of death. Reaping a live owner hands the
    branch to a second writer while the first is still mid-push."""
    first = take(conn, owner=1, ttl=10, now=1_000)
    with pytest.raises(LeaseHeld):
        worktree_lease.acquire(
            conn, repo_root=REPO, branch=BRANCH, worktree_path="/w/b",
            owner_run_id=2, now=2_000, liveness_check=lambda lease: True,
        )
    assert worktree_lease.get_lease(conn, first.lease_id).released_at is None


def test_a_confirmed_dead_owner_is_reaped_and_recorded(conn):
    first = take(conn, owner=1, ttl=10, now=1_000)
    worktree_lease.acquire(
        conn, repo_root=REPO, branch=BRANCH, worktree_path="/w/b",
        owner_run_id=2, now=2_000, liveness_check=lambda lease: False,
    )
    assert (
        worktree_lease.get_lease(conn, first.lease_id).release_reason
        == "expired_owner_confirmed_dead"
    )


def test_a_liveness_check_that_errors_does_not_reap(conn):
    """Cannot confirm death -> do not take the branch away."""
    first = take(conn, owner=1, ttl=10, now=1_000)

    def boom(_lease):
        raise OSError("cannot probe")

    with pytest.raises(LeaseHeld):
        worktree_lease.acquire(
            conn, repo_root=REPO, branch=BRANCH, worktree_path="/w/b",
            owner_run_id=2, now=2_000, liveness_check=boom,
        )
    assert worktree_lease.get_lease(conn, first.lease_id).released_at is None
