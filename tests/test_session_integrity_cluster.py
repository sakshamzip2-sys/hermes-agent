"""Session-integrity hardening cluster (adversarial-audit follow-up).

Covers the net-new fixes:
  * durable inbound-message dedup: UNIQUE(session_id, platform_message_id)
    partial index + ON CONFLICT DO NOTHING in add_message.
  * prune_empty_ghost_sessions reparents children before DELETE (FK-safe).
  * reconciler adapter: a live-but-slow bg agent is 'slow', never 'stalled'.
"""

import time

from hermes_state import SessionDB


# ── durable inbound-message dedup ──────────────────────────────────────────

def test_platform_message_id_durable_dedup(tmp_path):
    db = SessionDB(tmp_path / "state.db")
    db.create_session("s1", "telegram")
    db.append_message(session_id="s1", role="user", content="hi", platform_message_id="m-100")
    # Replay of the SAME platform message id -> deduped (no second row).
    db.append_message(session_id="s1", role="user", content="hi (replay)", platform_message_id="m-100")

    user_rows = [m for m in db.get_messages("s1") if m["role"] == "user"]
    assert len(user_rows) == 1
    assert db.has_platform_message_id("s1", "m-100")
    # Not double-counted for the deduped insert.
    assert db.get_session("s1")["message_count"] == 1

    # A different platform id is NOT deduped.
    db.append_message(session_id="s1", role="user", content="next", platform_message_id="m-101")
    assert len([m for m in db.get_messages("s1") if m["role"] == "user"]) == 2
    assert db.get_session("s1")["message_count"] == 2


def test_dedup_only_applies_to_nonnull_platform_id(tmp_path):
    """Rows with NO platform_message_id (CLI/assistant/tool) are never deduped
    by the partial unique index."""
    db = SessionDB(tmp_path / "state.db")
    db.create_session("s2", "cli")
    db.append_message(session_id="s2", role="user", content="a")
    db.append_message(session_id="s2", role="user", content="a")  # identical, no platform id
    assert len(db.get_messages("s2")) == 2


def test_platform_message_id_scoped_per_session(tmp_path):
    """The same platform id in DIFFERENT sessions is allowed (index is scoped
    by session_id)."""
    db = SessionDB(tmp_path / "state.db")
    db.create_session("a", "telegram")
    db.create_session("b", "telegram")
    db.append_message(session_id="a", role="user", content="x", platform_message_id="dup")
    db.append_message(session_id="b", role="user", content="x", platform_message_id="dup")
    assert db.has_platform_message_id("a", "dup")
    assert db.has_platform_message_id("b", "dup")


def test_durable_dedup_across_connections_multiworker(tmp_path):
    """Two SessionDB connections to the SAME db file — simulating a second
    gateway worker, or the same worker after a restart that wiped its in-memory
    adapter dedup cache — cannot both persist the same inbound message. The
    UNIQUE(session_id, platform_message_id) index makes the replay a no-op. This
    is the durable backstop the per-process in-memory caches could not provide
    (restart / eviction / multi-worker), which was the core audit finding."""
    dbfile = tmp_path / "state.db"
    a = SessionDB(dbfile)
    a.create_session("s", "whatsapp_cloud")
    a.append_message(session_id="s", role="user", content="hello",
                     platform_message_id="wamid-1")

    # Worker B (fresh connection, empty in-memory cache) sees it durably and a
    # redelivered webhook is deduped at the DB layer.
    b = SessionDB(dbfile)
    assert b.has_platform_message_id("s", "wamid-1")
    b.append_message(session_id="s", role="user", content="hello (redelivered)",
                     platform_message_id="wamid-1")

    # Exactly one user row across the shared db, from either connection's view.
    assert len([m for m in b.get_messages("s") if m["role"] == "user"]) == 1
    assert len([m for m in a.get_messages("s") if m["role"] == "user"]) == 1


# ── ghost-prune reparents children (FK-safe under PRAGMA foreign_keys=ON) ───

def test_prune_ghost_reparents_children(tmp_path):
    db = SessionDB(tmp_path / "state.db")
    old = time.time() - 90000  # >24h
    db.create_session("ghost", "tui")
    db.end_session("ghost", "done")
    db._conn.execute(
        "UPDATE sessions SET started_at=?, ended_at=?, title=NULL WHERE id=?",
        (old, old, "ghost"),
    )
    db._conn.commit()
    # A child references the soon-to-be-pruned ghost as its parent.
    db.create_session("child", "api_server", parent_session_id="ghost")

    removed = db.prune_empty_ghost_sessions()
    assert removed >= 1
    assert db.get_session("ghost") is None  # ghost pruned (did not abort)
    child = db.get_session("child")
    assert child is not None  # child preserved, not deleted
    assert child.get("parent_session_id") in (None, "")  # reparented


# ── reconciler: live pid + stale progress => slow, never stalled ───────────

def test_reconciler_live_but_slow_is_slow_not_stalled():
    from plugins.oc_runs import agents_adapter, reconciler
    from plugins.oc_runs.reconciler import ReconcileConfig

    now = 1_000_000.0
    started = now - 300     # past startup grace (45), within absolute_timeout (1800)
    updated = now - 300     # progress stale (>180) — a long-but-live tool call
    row = {"id": "bg1", "status": "running", "pid": 4242,
           "started_at": started, "updated_at": updated}
    cfg = ReconcileConfig()

    # Live pid: liveness fresh (=now), progress stale -> 'slow', NOT 'stalled'.
    rl_live = agents_adapter._runliveness(row, now=now, pid_alive=lambda pid, st: True)
    assert rl_live.last_liveness_at == now
    assert rl_live.last_progress_at == updated
    v_live = reconciler.classify(rl_live, now=now, cfg=cfg, pid_alive=lambda pid, st: True)
    assert v_live.action == "slow"

    # Dead pid: liveness None -> classify's dead-pid branch -> 'failed'.
    rl_dead = agents_adapter._runliveness(row, now=now, pid_alive=lambda pid, st: False)
    assert rl_dead.last_liveness_at is None
    v_dead = reconciler.classify(rl_dead, now=now, cfg=cfg, pid_alive=lambda pid, st: False)
    assert v_dead.action == "failed"


# ── v18 migration: legacy DB with pre-existing duplicate rows ───────────────

def test_v18_migration_dedupes_legacy_duplicates(tmp_path):
    """The exact production scenario the migration must survive: a v17 DB whose
    non-unique index allowed duplicate (session_id, platform_message_id) rows.
    Opening with current code must dedupe (keeping the EARLIEST row), preserve
    every non-duplicate row, recreate the index UNIQUE, and bump the version."""
    import sqlite3 as _sq

    from hermes_state import SCHEMA_VERSION

    dbfile = tmp_path / "state.db"
    db = SessionDB(dbfile)
    db.create_session("legacy", "telegram")
    db.create_session("other", "telegram")
    db.close()

    # Downgrade to a v17 shape: non-unique index + version 17, then seed
    # duplicates raw (as a legacy binary would have written them).
    raw = _sq.connect(dbfile)
    raw.execute("DROP INDEX IF EXISTS idx_messages_platform_msg_id")
    raw.execute(
        "CREATE INDEX idx_messages_platform_msg_id "
        "ON messages(session_id, platform_message_id) "
        "WHERE platform_message_id IS NOT NULL"
    )
    raw.execute("UPDATE schema_version SET version = 17")
    rows = [
        ("legacy", "user", "first copy", "tg-1"),
        ("legacy", "user", "second copy (dup)", "tg-1"),
        ("legacy", "user", "third copy (dup)", "tg-1"),
        ("legacy", "user", "unique msg", "tg-2"),
        ("legacy", "assistant", "no platform id", None),
        ("other", "user", "same id other session", "tg-1"),
    ]
    for i, (sid, role, content, pmid) in enumerate(rows):
        raw.execute(
            "INSERT INTO messages (session_id, role, content, "
            "platform_message_id, timestamp) VALUES (?, ?, ?, ?, ?)",
            (sid, role, content, pmid, 1_700_000_000.0 + i),
        )
    raw.commit()
    keep_id = raw.execute(
        "SELECT MIN(id) FROM messages WHERE session_id='legacy' "
        "AND platform_message_id='tg-1'"
    ).fetchone()[0]
    raw.close()

    # Reopen with current code -> v18 migration runs.
    db2 = SessionDB(dbfile)
    try:
        conn = db2._conn
        # Duplicates collapsed to the earliest row, content preserved.
        survivors = conn.execute(
            "SELECT id, content FROM messages WHERE session_id='legacy' "
            "AND platform_message_id='tg-1'"
        ).fetchall()
        assert len(survivors) == 1
        assert survivors[0][0] == keep_id
        assert survivors[0][1] == "first copy"
        # Non-duplicate rows all intact (tg-2, NULL-id assistant, other session).
        remaining = {
            (r[0], r[1])
            for r in conn.execute(
                "SELECT session_id, content FROM messages ORDER BY id"
            ).fetchall()
        }
        assert ("legacy", "unique msg") in remaining
        assert ("legacy", "no platform id") in remaining
        assert ("other", "same id other session") in remaining
        assert len(remaining) == 4
        # Index recreated UNIQUE.
        idx_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' "
            "AND name='idx_messages_platform_msg_id'"
        ).fetchone()[0]
        assert idx_sql.upper().startswith("CREATE UNIQUE INDEX")
        # Version bumped to current.
        ver = conn.execute("SELECT version FROM schema_version").fetchone()[0]
        assert ver == SCHEMA_VERSION
        # And the upgraded DB now durably rejects a replay.
        db2.append_message(session_id="legacy", role="user",
                           content="replay", platform_message_id="tg-2")
        assert len(conn.execute(
            "SELECT id FROM messages WHERE session_id='legacy' "
            "AND platform_message_id='tg-2'"
        ).fetchall()) == 1
    finally:
        db2.close()


# ── D2: compaction re-insert must survive the dedup index ──────────────────

def test_archive_and_compact_survives_same_platform_message_id(tmp_path):
    """archive_and_compact soft-archives the live rows and re-inserts the
    retained tail carrying the SAME platform_message_id. The UNIQUE index is
    scoped to active = 1 rows precisely so this cannot abort the compaction
    transaction (the reviewer reproduced a full silent rollback here when the
    index was unscoped)."""
    db = SessionDB(tmp_path / "state.db")
    db.create_session("c1", "telegram")
    db.append_message(session_id="c1", role="user", content="q1",
                      platform_message_id="tg-a")
    db.append_message(session_id="c1", role="assistant", content="a1")
    db.append_message(session_id="c1", role="user", content="q2",
                      platform_message_id="tg-b")

    # Compact: summary + the retained tail row that still carries tg-b.
    compacted = [
        {"role": "assistant", "content": "[summary of earlier turns]"},
        {"role": "user", "content": "q2", "platform_message_id": "tg-b"},
    ]
    inserted = db.archive_and_compact("c1", compacted)
    assert inserted == 2  # did NOT roll back

    live = db.get_messages("c1")
    assert [m["content"] for m in live] == ["[summary of earlier turns]", "q2"]
    # Archived history preserved on disk.
    everything = db.get_messages("c1", include_inactive=True)
    assert len(everything) == 5

    # The dedup guard still works against the LIVE copy after compaction.
    db.append_message(session_id="c1", role="user", content="q2 (replay)",
                      platform_message_id="tg-b")
    assert len([m for m in db.get_messages("c1") if m["role"] == "user"]) == 1
    # And a replay of the ARCHIVED turn's id is still flagged as handled for
    # the gateway chokepoint (lookup covers active = 0 rows).
    assert db.has_platform_message_id("c1", "tg-a")


# ── D3: failed v18a must not bump the version, must not brick writes ───────

def test_v18a_failure_withholds_bump_and_writes_still_work(tmp_path):
    """Simulate a v18a failure (a TABLE squatting on the index name makes
    DROP INDEX a no-op and CREATE UNIQUE INDEX fail). The DB must: stay at
    v17 so the migration retries, keep accepting message writes via the
    plain-INSERT fallback, and self-heal at the next clean open."""
    import sqlite3 as _sq

    from hermes_state import SCHEMA_VERSION

    dbfile = tmp_path / "state.db"
    db = SessionDB(dbfile)
    db.create_session("s", "telegram")
    db.close()

    raw = _sq.connect(dbfile)
    raw.execute("DROP INDEX IF EXISTS idx_messages_platform_msg_id")
    raw.execute("DROP INDEX IF EXISTS idx_messages_pmid_lookup")
    raw.execute("UPDATE schema_version SET version = 17")
    # Same-namespace squatter: CREATE UNIQUE INDEX with this name now fails.
    raw.execute("CREATE TABLE idx_messages_platform_msg_id (x)")
    raw.commit()
    raw.close()

    db2 = SessionDB(dbfile)
    ver = db2._conn.execute("SELECT version FROM schema_version").fetchone()[0]
    assert ver == 17  # bump withheld, migration will retry
    # Writes must still work (plain-INSERT fallback, no upsert brick).
    mid = db2.append_message(session_id="s", role="user", content="hello",
                             platform_message_id="m1")
    assert mid is not None
    assert db2._pmid_upsert_ok is False  # degraded mode entered, once
    db2.close()

    # Self-heal: remove the squatter, reopen, migration completes.
    raw = _sq.connect(dbfile)
    raw.execute("DROP TABLE idx_messages_platform_msg_id")
    raw.commit()
    raw.close()
    db3 = SessionDB(dbfile)
    ver = db3._conn.execute("SELECT version FROM schema_version").fetchone()[0]
    assert ver == SCHEMA_VERSION
    idx = db3._conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' "
        "AND name='idx_messages_platform_msg_id'"
    ).fetchone()[0]
    assert idx.upper().startswith("CREATE UNIQUE INDEX")
    assert "active = 1" in idx
    # Upsert path live again on the healed DB: replay is deduped.
    db3.append_message(session_id="s", role="user", content="hello (replay)",
                       platform_message_id="m1")
    user_rows = [m for m in db3.get_messages("s") if m["role"] == "user"]
    assert len(user_rows) == 1
    db3.close()
