"""Worktree leases: one writable owner per (repository, branch).

Implements ADR 0005 D5.  Today ``kanban_db._ensure_git_worktree`` is a bare
``git worktree add`` with no lock, no owner and no TTL, so two dispatchers --
or one dispatcher and one human -- can write the same branch concurrently.
(The interactive CLI ``-w`` path *does* take ``git worktree lock``; the
dispatcher path never has.)

Enforcement rides on the same primitive the dispatcher already trusts for
task claims: a ``BEGIN IMMEDIATE`` transaction plus a uniqueness constraint,
under WAL.  SQLite serializes writers, so the second concurrent acquirer
loses deterministically rather than both proceeding.

Expiry is evaluated **at use**, never by a background sweeper.  A sweeper
that stops running -- which is exactly what happens when the gateway is
down -- would leave leases valid forever.
"""

from __future__ import annotations

import sqlite3
import time
import uuid
from dataclasses import dataclass
from typing import Callable, Optional

from hermes_cli import kanban_db

__all__ = [
    "LEASE_MODES",
    "DEFAULT_TTL_SECONDS",
    "LeaseError",
    "LeaseHeld",
    "LeaseNotOwned",
    "LeaseExpired",
    "LeaseAlreadyReleased",
    "UnknownLease",
    "Lease",
    "ensure_schema",
    "acquire",
    "get_lease",
    "active_write_lease",
    "assert_writable",
    "release",
]

LEASE_MODES = ("write", "read")

#: Long enough for a slow build, short enough that a crashed worker's branch
#: becomes reusable the same working day.
DEFAULT_TTL_SECONDS = 3600


class LeaseError(Exception):
    """Base class for lease failures."""


class LeaseHeld(LeaseError):
    """Another live write lease already owns this (repository, branch)."""


class LeaseNotOwned(LeaseError):
    """The caller is not the owner of this lease."""


class LeaseExpired(LeaseError):
    """The lease has passed its expiry and may no longer be used to write."""


class LeaseAlreadyReleased(LeaseError):
    """The lease has already been released."""


class UnknownLease(LeaseError):
    """No such lease id."""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS worktree_leases (
    lease_id       TEXT PRIMARY KEY,
    repo_root      TEXT NOT NULL,
    branch         TEXT NOT NULL,
    worktree_path  TEXT NOT NULL,
    owner_run_id   INTEGER NOT NULL,
    mode           TEXT NOT NULL,
    acquired_at    INTEGER NOT NULL,
    expires_at     INTEGER NOT NULL,
    released_at    INTEGER,
    release_reason TEXT
);
"""

#: The single-writer invariant, enforced by the database rather than by a
#: read-then-write check in Python.  Partial index: only live *write*
#: leases participate, so read leases and released rows never collide.
_UNIQUE_LIVE_WRITER = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_worktree_leases_live_writer
    ON worktree_leases(repo_root, branch)
 WHERE mode = 'write' AND released_at IS NULL
"""

_INDEXES = (
    _UNIQUE_LIVE_WRITER,
    "CREATE INDEX IF NOT EXISTS idx_worktree_leases_owner "
    "ON worktree_leases(owner_run_id)",
)


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the lease table and indexes.  Idempotent."""
    conn.execute(_SCHEMA)
    for statement in _INDEXES:
        conn.execute(statement)


def _ensured(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'worktree_leases'"
    ).fetchone()
    if row is None:
        ensure_schema(conn)


@dataclass(frozen=True)
class Lease:
    lease_id: str
    repo_root: str
    branch: str
    worktree_path: str
    owner_run_id: int
    mode: str
    acquired_at: int
    expires_at: int
    released_at: Optional[int]
    release_reason: Optional[str]

    def is_expired(self, now: Optional[int] = None) -> bool:
        ts = int(now if now is not None else time.time())
        return self.expires_at <= ts

    def is_live(self, now: Optional[int] = None) -> bool:
        return self.released_at is None and not self.is_expired(now)

    def as_mapping(self) -> dict:
        """Shape consumed by :func:`hermes_cli.run_ledger.resume_decision`.

        Carries ``mode``, ``repo_root`` and ``branch``. Without them the
        seam discarded every field that makes a lease *mean* anything, so a
        **read** lease on a **different branch of a different repository**
        authorized a resume -- even though ``assert_writable`` enforces the
        read/write distinction three methods away.
        """
        return {
            "lease_id": self.lease_id,
            "owner_run_id": self.owner_run_id,
            "expires_at": self.expires_at,
            "released_at": self.released_at,
            "mode": self.mode,
            "repo_root": self.repo_root,
            "branch": self.branch,
        }


_SELECT = """
    SELECT lease_id, repo_root, branch, worktree_path, owner_run_id, mode,
           acquired_at, expires_at, released_at, release_reason
      FROM worktree_leases
"""


def _row(row) -> Lease:
    return Lease(
        lease_id=row[0],
        repo_root=row[1],
        branch=row[2],
        worktree_path=row[3],
        owner_run_id=int(row[4]),
        mode=row[5],
        acquired_at=int(row[6]),
        expires_at=int(row[7]),
        released_at=int(row[8]) if row[8] is not None else None,
        release_reason=row[9],
    )


def _reap_expired_writers(
    conn: sqlite3.Connection,
    repo_root: str,
    branch: str,
    ts: int,
    liveness_check: Optional[Callable[["Lease"], bool]] = None,
) -> int:
    """Release expired write leases so the slot frees up.

    **TTL expiry is not evidence that the holder died.**  A worker still
    alive and mid-``git push`` at T+ttl keeps its worktree while a new
    acquirer starts writing the same branch -- manufacturing exactly the
    two-writer window the lease exists to close.  The lease is a database
    property; it becomes a filesystem property only because every writer
    calls :func:`assert_writable` first, which is what stops the displaced
    owner.

    *liveness_check* returns ``True`` when the owner is still alive.  A
    live owner's lease is **not** reaped.  When no check is supplied the
    lease is still reaped -- otherwise a crashed worker would hold a branch
    forever -- but the reason records that liveness was never established,
    so the window is auditable rather than invisible.

    Returns the number of leases reaped.
    """
    rows = conn.execute(
        _SELECT
        + " WHERE repo_root = ? AND branch = ? AND mode = 'write'"
          " AND released_at IS NULL AND expires_at <= ?",
        (repo_root, branch, ts),
    ).fetchall()
    reaped = 0
    for row in rows:
        lease = _row(row)
        if liveness_check is not None:
            try:
                still_alive = bool(liveness_check(lease))
            except Exception:
                still_alive = True  # cannot confirm death -> do not reap
            if still_alive:
                continue
            reason = "expired_owner_confirmed_dead"
        else:
            reason = "expired_liveness_unknown"
        conn.execute(
            "UPDATE worktree_leases SET released_at = ?, release_reason = ? "
            "WHERE lease_id = ? AND released_at IS NULL",
            (ts, reason, lease.lease_id),
        )
        reaped += 1
    return reaped


def acquire(
    conn: sqlite3.Connection,
    *,
    repo_root: str,
    branch: str,
    worktree_path: str,
    owner_run_id: int,
    mode: str = "write",
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    now: Optional[int] = None,
    liveness_check: Optional[Callable[["Lease"], bool]] = None,
) -> Lease:
    """Take a lease, or raise :class:`LeaseHeld`.

    A denied acquisition never queues silently -- the caller must decide
    what to do about a branch that is already being written.
    """
    if mode not in LEASE_MODES:
        raise LeaseError(f"unknown lease mode {mode!r}; expected one of {LEASE_MODES}")
    _ensured(conn)
    ts = int(now if now is not None else time.time())
    lease_id = f"wt_{uuid.uuid4().hex[:16]}"

    with kanban_db.write_txn(conn):
        if mode == "write":
            _reap_expired_writers(conn, repo_root, branch, ts, liveness_check)
            existing = conn.execute(
                _SELECT
                + " WHERE repo_root = ? AND branch = ? AND mode = 'write'"
                  " AND released_at IS NULL",
                (repo_root, branch),
            ).fetchone()
            if existing is not None:
                held = _row(existing)
                raise LeaseHeld(
                    f"branch {branch!r} in {repo_root!r} is already write-leased by "
                    f"run {held.owner_run_id} (lease {held.lease_id}, "
                    f"expires {held.expires_at})"
                )
        try:
            conn.execute(
                """
                INSERT INTO worktree_leases (
                    lease_id, repo_root, branch, worktree_path, owner_run_id,
                    mode, acquired_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    lease_id,
                    repo_root,
                    branch,
                    worktree_path,
                    owner_run_id,
                    mode,
                    ts,
                    ts + int(ttl_seconds),
                ),
            )
        except sqlite3.IntegrityError as exc:
            # The unique partial index is the real enforcement point; the
            # SELECT above is only a nicer error path.
            raise LeaseHeld(
                f"branch {branch!r} in {repo_root!r} is already write-leased"
            ) from exc

    return get_lease(conn, lease_id)


def get_lease(conn: sqlite3.Connection, lease_id: str) -> Lease:
    _ensured(conn)
    row = conn.execute(_SELECT + " WHERE lease_id = ?", (lease_id,)).fetchone()
    if row is None:
        raise UnknownLease(f"no lease with id {lease_id!r}")
    return _row(row)


def active_write_lease(
    conn: sqlite3.Connection, repo_root: str, branch: str, now: Optional[int] = None
) -> Optional[Lease]:
    """The live write lease for this branch, if any."""
    _ensured(conn)
    row = conn.execute(
        _SELECT
        + " WHERE repo_root = ? AND branch = ? AND mode = 'write'"
          " AND released_at IS NULL",
        (repo_root, branch),
    ).fetchone()
    if row is None:
        return None
    lease = _row(row)
    return lease if lease.is_live(now) else None


def assert_writable(
    conn: sqlite3.Connection,
    lease_id: str,
    *,
    owner_run_id: int,
    now: Optional[int] = None,
) -> Lease:
    """Gate every write behind a valid, owned, unexpired ``write`` lease."""
    lease = get_lease(conn, lease_id)
    if lease.mode != "write":
        raise LeaseNotOwned(
            f"lease {lease_id!r} is mode {lease.mode!r}; a write requires a 'write' lease"
        )
    if lease.owner_run_id != owner_run_id:
        raise LeaseNotOwned(
            f"lease {lease_id!r} is owned by run {lease.owner_run_id}, not {owner_run_id}"
        )
    if lease.released_at is not None:
        raise LeaseAlreadyReleased(f"lease {lease_id!r} was released")
    if lease.is_expired(now):
        raise LeaseExpired(
            f"lease {lease_id!r} expired at {lease.expires_at}; refusing to write"
        )
    return lease


def release(
    conn: sqlite3.Connection,
    lease_id: str,
    *,
    owner_run_id: int,
    reason: str = "completed",
    now: Optional[int] = None,
) -> Lease:
    """Release a lease you own.  Releasing another run's lease is refused."""
    _ensured(conn)
    lease = get_lease(conn, lease_id)
    if lease.owner_run_id != owner_run_id:
        raise LeaseNotOwned(
            f"run {owner_run_id} may not release lease {lease_id!r} "
            f"owned by run {lease.owner_run_id}"
        )
    if lease.released_at is not None:
        raise LeaseAlreadyReleased(
            f"lease {lease_id!r} was already released ({lease.release_reason})"
        )
    ts = int(now if now is not None else time.time())
    with kanban_db.write_txn(conn):
        cur = conn.execute(
            "UPDATE worktree_leases SET released_at = ?, release_reason = ? "
            "WHERE lease_id = ? AND released_at IS NULL",
            (ts, reason, lease_id),
        )
        if cur.rowcount != 1:
            # The pre-check above runs outside the transaction, so two
            # concurrent releases both reach here. Without this the loser
            # returned normally while reporting the winner's reason -- a
            # duplicate release that succeeds concurrently and raises
            # sequentially.
            raise LeaseAlreadyReleased(
                f"lease {lease_id!r} was released concurrently"
            )
    return get_lease(conn, lease_id)
