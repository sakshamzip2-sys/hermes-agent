"""Regression tests for OS-isolation board-ACL grants (create_board).

The security finding these lock in: when ``kanban.worker_uid_map`` drops an
untrusted stage worker to a low-priv uid, that worker must still open its
board's ``kanban.db``. SQLite creates the db at mode 0600, so under a directory
default ACL the db's mask is born ``---`` and a named ``u:<worker>:rwx`` entry
is #effective:---. ``create_board`` must re-assert an effective mask via
``setfacl`` so the mapped worker can reach the board. When no map is set, it
must be a byte-for-byte no-op (no setfacl call at all).
"""

import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hermes_cli import kanban_db


def _patch_config(monkeypatch, kanban_cfg):
    monkeypatch.setattr(
        "hermes_cli.config.load_config", lambda: {"kanban": kanban_cfg}, raising=False
    )


def test_no_map_makes_no_setfacl_call(monkeypatch):
    """Empty/absent worker_uid_map → the ACL grant is a strict no-op."""
    _patch_config(monkeypatch, {})
    with mock.patch("subprocess.run") as run, mock.patch("shutil.which", return_value="/usr/bin/setfacl"):
        kanban_db._grant_worker_uid_board_access(Path("/tmp/does-not-matter"))
    run.assert_not_called()


def test_mapped_user_gets_access_and_default_acls(monkeypatch):
    """A mapped user → setfacl applies BOTH an access grant with an explicit
    ``m::rwX`` mask and a default ACL, on the board path."""
    _patch_config(monkeypatch, {"worker_uid_map": {"engineering": "ocworker"}})
    board = Path("/root/.hermes/kanban/boards/eng-123")
    with mock.patch("subprocess.run") as run, mock.patch("shutil.which", return_value="/usr/bin/setfacl"):
        kanban_db._grant_worker_uid_board_access(board)

    calls = [c.args[0] for c in run.call_args_list]
    assert calls, "expected setfacl to be invoked for a mapped user"
    for argv in calls:
        assert argv[0] == "setfacl"

    board_calls = [argv for argv in calls if argv[-1] == str(board)]
    traverse_calls = [argv for argv in calls if argv[-1] != str(board)]
    assert board_calls, "expected recursive ACLs on the board path"
    assert traverse_calls, "expected execute-only traversal ACLs on board parent dirs"

    for argv in board_calls:
        assert "-R" in argv
    for argv in traverse_calls:
        assert "-R" not in argv
        assert "u:ocworker:--x,m::--x" in argv

    joined = [" ".join(a) for a in board_calls]
    # the load-bearing bit: the access ACL must carry an explicit effective mask,
    # otherwise the sqlite-0600 db file's mask stays --- and the grant is inert.
    assert any("u:ocworker:rwX" in j and "m::rwX" in j for j in joined)
    # and a default ACL so later-created sidecar/workspace files inherit access.
    assert any(j.startswith("setfacl -R -m d:u:ocworker:rwX") or "d:u:ocworker:rwX" in j for j in joined)


def test_missing_setfacl_is_safe(monkeypatch):
    """No setfacl binary → warn and return, never raise."""
    _patch_config(monkeypatch, {"worker_uid_map": {"engineering": "ocworker"}})
    with mock.patch("shutil.which", return_value=None), mock.patch("subprocess.run") as run:
        kanban_db._grant_worker_uid_board_access(Path("/root/.hermes/kanban/boards/eng-9"))
    run.assert_not_called()


def test_config_load_failure_is_swallowed(monkeypatch):
    """A broken config must not break board creation (fail-open on the ACL grant —
    the security fail-CLOSED lives in the spawn path, not here)."""
    def _boom():
        raise RuntimeError("config unreadable")

    monkeypatch.setattr("hermes_cli.config.load_config", _boom, raising=False)
    with mock.patch("subprocess.run") as run:
        kanban_db._grant_worker_uid_board_access(Path("/tmp/x"))
    run.assert_not_called()
