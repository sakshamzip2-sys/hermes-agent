"""Regression tests for the DURABLE kanban-db group-access under OS-isolation.

Root cause these lock in: `_sqlite_connect` calls `tighten_db_permissions`, which
chmods the board db to 0600 on EVERY connect (dispatcher ticks every 60s). A
one-shot ACL grant is collapsed within a tick. `_relax_kanban_perms_for_isolation`
runs right after each tighten and re-grants the worker group rw, so the grant is
durable. When no worker_uid_map is set it must be a strict no-op (no chown/chmod).
"""

import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hermes_cli import kanban_db


def _reset_cache():
    kanban_db._KANBAN_WORKER_GID_CACHE = None


def test_no_map_gid_is_none_and_relax_is_noop(monkeypatch):
    _reset_cache()
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: {"kanban": {}}, raising=False)
    assert kanban_db._kanban_worker_group_gid() is None
    with mock.patch("os.chown") as chown, mock.patch("pathlib.Path.chmod") as chmod:
        kanban_db._relax_kanban_perms_for_isolation("/root/.hermes/kanban/boards/eng-1/kanban.db")
    chown.assert_not_called()
    chmod.assert_not_called()


def test_mapped_user_resolves_gid_and_relaxes_db_and_board_dir(tmp_path, monkeypatch):
    _reset_cache()
    monkeypatch.setattr(
        "hermes_cli.config.load_config",
        lambda: {"kanban": {"worker_uid_map": {"engineering": "ocworker"}}},
        raising=False,
    )
    fake_pw = mock.Mock(pw_gid=987)
    monkeypatch.setattr("pwd.getpwnam", lambda u: fake_pw, raising=False)
    assert kanban_db._kanban_worker_group_gid() == 987

    # a real per-board layout: <tmp>/kanban/boards/eng-1/kanban.db
    board = tmp_path / "kanban" / "boards" / "eng-1"
    board.mkdir(parents=True)
    db = board / "kanban.db"
    db.write_bytes(b"x")
    (board / "kanban.db-wal").write_bytes(b"y")

    chowned, chmodded = [], []
    monkeypatch.setattr("os.chown", lambda p, u, g: chowned.append((str(p), u, g)))
    monkeypatch.setattr(Path, "chmod", lambda self, m: chmodded.append((str(self), oct(m))))

    kanban_db._relax_kanban_perms_for_isolation(str(db))

    # board dir chowned to gid 987 + setgid 2770; db + existing wal chowned + 0660
    assert (str(board), -1, 987) in chowned
    assert any(p == str(board) and m == oct(0o2770) for p, m in chmodded)
    assert (str(db), -1, 987) in chowned
    assert any(p == str(db) and m == oct(0o660) for p, m in chmodded)
    # the missing -shm sidecar is skipped (does not exist), never chmodded
    assert not any(p.endswith("-shm") for p, _ in chmodded)


def test_board_acl_opens_traversal_parents(tmp_path, monkeypatch):
    """A rw ACL on the board DB is useless if /root/.hermes masks the mapped user to
    #effective:---. The board ACL helper must grant x on the parent chain too."""
    monkeypatch.setattr(
        "hermes_cli.config.load_config",
        lambda: {"kanban": {"worker_uid_map": {"engineering": "ocworker"}}},
        raising=False,
    )
    board = tmp_path / "root" / ".hermes" / "kanban" / "boards" / "orchestration"
    board.mkdir(parents=True)
    calls: list[list[str]] = []
    monkeypatch.setattr(kanban_db.shutil, "which", lambda name: "/usr/bin/setfacl" if name == "setfacl" else None)

    def fake_run(args, **kwargs):
        calls.append([str(a) for a in args])
        return mock.Mock(returncode=0)

    monkeypatch.setattr(kanban_db.subprocess, "run", fake_run)

    kanban_db._grant_worker_uid_board_access(board)

    traverse_spec = "u:ocworker:--x,m::--x"
    traverse_targets = [c[-1] for c in calls if c[:3] == ["setfacl", "-m", traverse_spec]]
    assert str(tmp_path / "root") in traverse_targets
    assert str(tmp_path / "root" / ".hermes") in traverse_targets
    assert str(tmp_path / "root" / ".hermes" / "kanban") in traverse_targets
    assert str(tmp_path / "root" / ".hermes" / "kanban" / "boards") in traverse_targets
    assert ["setfacl", "-R", "-m", "u:ocworker:rwX,m::rwX", str(board)] in calls
    assert ["setfacl", "-R", "-m", "d:u:ocworker:rwX,d:m::rwX", str(board)] in calls


def test_existing_board_parent_does_not_require_mkdir_permission(tmp_path, monkeypatch):
    """Dropped workers may have search-only access on parent dirs.

    Opening an already-existing board DB must not start by trying to create the
    board directory, because that can fail under intentional parent isolation.
    """
    board = tmp_path / "root" / ".hermes" / "kanban" / "boards" / "orchestration"
    board.mkdir(parents=True)
    db = board / "kanban.db"

    def fail_mkdir(_self, *args, **kwargs):
        raise AssertionError("mkdir should not be called for an existing board parent")

    monkeypatch.setattr(Path, "mkdir", fail_mkdir)

    kanban_db._ensure_db_parent_dir(db)


def test_default_board_parent_home_is_never_relaxed(tmp_path, monkeypatch):
    """The default board's db lives directly in HERMES_HOME; its parent must NOT
    be group-opened (only …/kanban/boards/<slug>/ dirs are)."""
    _reset_cache()
    monkeypatch.setattr(
        "hermes_cli.config.load_config",
        lambda: {"kanban": {"worker_uid_map": {"engineering": "ocworker"}}},
        raising=False,
    )
    monkeypatch.setattr("pwd.getpwnam", lambda u: mock.Mock(pw_gid=987), raising=False)

    home = tmp_path / ".hermes"
    home.mkdir()
    db = home / "kanban.db"
    db.write_bytes(b"x")

    chowned = []
    monkeypatch.setattr("os.chown", lambda p, u, g: chowned.append(str(p)))
    monkeypatch.setattr(Path, "chmod", lambda self, m: None)

    kanban_db._relax_kanban_perms_for_isolation(str(db))
    # the db file itself may be relaxed, but the HOME parent dir must NOT be chowned
    assert str(home) not in chowned


# ---------------------------------------------------------------------------
# Hardened deploy-approval board opt-out (durable fix for the UNSAFE_APPROVAL_DB
# collision: the gateway re-widened boards to 2770/0660 every 60s, undoing the
# pre-gate hardening eng_deploy.sh requires). A board carrying the marker file
# stays owner-only root and is NEVER widened, even under worker isolation.
# ---------------------------------------------------------------------------


def _make_board(tmp_path, slug="eng-release", hardened=False):
    board = tmp_path / "kanban" / "boards" / slug
    board.mkdir(parents=True)
    db = board / "kanban.db"
    db.write_bytes(b"x")
    if hardened:
        (board / kanban_db._HARDENED_BOARD_MARKER).write_text("")
    return board, db


def test_board_is_hardened_only_with_marker(tmp_path):
    board, db = _make_board(tmp_path, hardened=False)
    assert kanban_db._board_is_hardened(str(db)) is False
    (board / kanban_db._HARDENED_BOARD_MARKER).write_text("")
    assert kanban_db._board_is_hardened(str(db)) is True


def test_default_board_is_never_hardened(tmp_path):
    """The default board (db directly in HERMES_HOME, not under boards/) can never
    be classified hardened even if a stray marker exists next to it."""
    home = tmp_path / ".hermes"
    home.mkdir()
    db = home / "kanban.db"
    db.write_bytes(b"x")
    (home / kanban_db._HARDENED_BOARD_MARKER).write_text("")
    assert kanban_db._board_is_hardened(str(db)) is False


def test_hardened_board_relax_is_noop_even_under_isolation(tmp_path, monkeypatch):
    """With worker isolation configured, a NON-hardened board would be widened to
    2770/0660. A hardened board must short-circuit _relax with zero chown/chmod."""
    _reset_cache()
    monkeypatch.setattr(
        "hermes_cli.config.load_config",
        lambda: {"kanban": {"worker_uid_map": {"engineering": "ocworker"}}},
        raising=False,
    )
    monkeypatch.setattr("pwd.getpwnam", lambda u: mock.Mock(pw_gid=987), raising=False)
    assert kanban_db._kanban_worker_group_gid() == 987

    _board, db = _make_board(tmp_path, hardened=True)
    with mock.patch("os.chown") as chown, mock.patch("pathlib.Path.chmod") as chmod:
        kanban_db._relax_kanban_perms_for_isolation(str(db))
    chown.assert_not_called()
    chmod.assert_not_called()


def test_harden_board_dir_and_db_sets_owner_only(tmp_path, monkeypatch):
    """_harden_board_dir_and_db forces 0600 on the db and 0700 on the board dir."""
    board, db = _make_board(tmp_path, hardened=True)
    (board / "kanban.db-wal").write_bytes(b"y")

    chmodded: list[tuple[str, str]] = []
    monkeypatch.setattr(Path, "chmod", lambda self, m: chmodded.append((str(self), oct(m))))

    kanban_db._harden_board_dir_and_db(str(db))

    assert (str(db), oct(0o600)) in chmodded
    assert (str(board / "kanban.db-wal"), oct(0o600)) in chmodded
    assert (str(board), oct(0o700)) in chmodded
    # never a group-writable mode on a hardened board
    assert not any(m in (oct(0o2770), oct(0o660)) for _, m in chmodded)


def test_hardened_marker_not_owned_by_euid_is_rejected(tmp_path, monkeypatch):
    """A marker NOT owned by the checking process (e.g. dropped by a low-priv
    isolated worker in its own board) must not harden the board — otherwise a
    non-root worker could self-DoS its board (no un-harden path exists)."""
    _board, db = _make_board(tmp_path, hardened=True)  # marker owned by test euid
    assert kanban_db._board_is_hardened(str(db)) is True
    # Simulate the dispatcher's euid differing from the marker owner.
    monkeypatch.setattr(kanban_db.os, "geteuid", lambda: 0xDEADBEEF)
    assert kanban_db._board_is_hardened(str(db)) is False
