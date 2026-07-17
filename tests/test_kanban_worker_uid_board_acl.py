"""Regression tests for OS-isolation board-ACL grants (create_board).

The security finding these lock in: when ``kanban.worker_uid_map`` drops an
untrusted stage worker to a low-priv uid, that worker must still open its
board's ``kanban.db``. SQLite creates the db at mode 0600, so under a directory
default ACL the db's mask is born ``---`` and a named ``u:<worker>:rwx`` entry
is #effective:---. ``create_board`` must re-assert an effective mask via
``setfacl`` so the mapped worker can reach the board. When no map is set, it
must be a byte-for-byte no-op (no setfacl call at all).
"""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="Board ACL tests require POSIX setfacl"
)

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


def test_dropped_worker_profile_acl_is_read_only_except_runtime(tmp_path, monkeypatch):
    profile = tmp_path / "root" / ".hermes" / "profiles" / "engineering"
    for dirname in ("memories", "skills", "runtime", "sessions", "logs"):
        (profile / dirname).mkdir(parents=True, exist_ok=True)
    for relative in (
        ".env",
        "config.yaml",
        "SOUL.md",
        "memories/MEMORY.md",
        "skills/SKILL.md",
        "runtime/eng_eval",
    ):
        (profile / relative).write_text("control-plane\n", encoding="utf-8")

    calls: list[list[str]] = []
    monkeypatch.setattr(
        kanban_db.shutil,
        "which",
        lambda name: "/usr/bin/setfacl" if name == "setfacl" else None,
    )

    def fake_run(args, **kwargs):
        calls.append([str(arg) for arg in args])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(kanban_db.subprocess, "run", fake_run)
    hardened: list[tuple[str, bool, int | None]] = []
    monkeypatch.setattr(
        kanban_db,
        "_root_own_profile_path",
        lambda path, *, recursive=False, root_mode=None, must_be_dir=False: hardened.append(
            (str(path), recursive, root_mode)
        ),
    )

    kanban_db._grant_dropped_worker_profile_access(str(profile), "ocworker")

    profile_calls = [call for call in calls if call[-1] == str(profile)]
    assert ["setfacl", "-b", str(profile)] in profile_calls
    assert ["setfacl", "-k", str(profile)] in profile_calls
    assert ["setfacl", "-R", "-P", "-b", str(profile)] in profile_calls
    assert ["setfacl", "-R", "-P", "-k", str(profile)] in profile_calls
    assert [
        "setfacl", "-R", "-P", "-m", "u:ocworker:r-X,m::rwx", str(profile)
    ] in profile_calls
    assert [
        "setfacl", "-R", "-P", "-m", "d:u:ocworker:r-X,d:m::rwx", str(profile)
    ] in profile_calls
    assert not any(
        "u:ocworker:rwX" in call and call[-1] == str(profile) for call in calls
    ), "the profile root must never receive a recursive worker-write grant"

    for relative in ("memories", "skills", "runtime"):
        target = str(profile / relative)
        assert [
            "setfacl", "-R", "-P", "-m", "u:ocworker:r-X,m::rwx", target
        ] in calls
        assert [
            "setfacl", "-R", "-P", "-m", "d:u:ocworker:r-X,d:m::rwx", target
        ] in calls
        assert not any("u:ocworker:rwX" in call for call in calls if call[-1] == target)

    for relative in (".env", "config.yaml", "SOUL.md", "memories/MEMORY.md"):
        target = str(profile / relative)
        assert ["setfacl", "-m", "u:ocworker:r--,m::rwx", target] in calls

    for relative in ("sessions", "logs", "cache"):
        target = str(profile / relative)
        assert [
            "setfacl", "-R", "-P", "-m", "u:ocworker:rwX,m::rwx", target
        ] in calls
        assert [
            "setfacl", "-R", "-P", "-m", "d:u:ocworker:rwX,d:m::rwx", target
        ] in calls

    for suffix in ("", "-wal", "-shm"):
        target = str(profile / f"state.db{suffix}")
        assert ["setfacl", "-m", "u:ocworker:rw-,m::rwx", target] in calls
    assert not any(call[-1] == str(profile / "state.db-journal") for call in calls)
    assert (str(profile), False, 0o700) in hardened
    assert (str(profile), True, 0o700) in hardened
    for relative in ("sessions", "logs", "cache"):
        assert (str(profile / relative), False, None) in hardened
    for suffix in ("", "-wal", "-shm"):
        assert (str(profile / f"state.db{suffix}"), False, None) in hardened


def test_dropped_worker_profile_acl_fails_closed_without_setfacl(tmp_path, monkeypatch):
    profile = tmp_path / "profiles" / "engineering"
    profile.mkdir(parents=True)
    monkeypatch.setattr(kanban_db.shutil, "which", lambda _name: None)

    with pytest.raises(RuntimeError, match="setfacl.*unavailable"):
        kanban_db._grant_dropped_worker_profile_access(str(profile), "ocworker")


def test_dropped_worker_profile_acl_fails_closed_on_acl_error(tmp_path, monkeypatch):
    profile = tmp_path / "profiles" / "engineering"
    profile.mkdir(parents=True)
    monkeypatch.setattr(
        kanban_db.shutil,
        "which",
        lambda name: "/usr/bin/setfacl" if name == "setfacl" else None,
    )
    monkeypatch.setattr(
        kanban_db.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stderr=b"denied"),
    )
    monkeypatch.setattr(kanban_db, "_root_own_profile_path", lambda *_args, **_kwargs: None)

    with pytest.raises(RuntimeError, match="setfacl failed.*denied"):
        kanban_db._grant_dropped_worker_profile_access(str(profile), "ocworker")


@pytest.mark.skipif(
    os.name != "posix" or not hasattr(os, "geteuid") or os.geteuid() != 0,
    reason="requires POSIX root",
)
def test_root_own_profile_path_rejects_symlink_and_hardlink(tmp_path):
    external = tmp_path / "external"
    external.write_text("secret", encoding="utf-8")
    symlink = tmp_path / "symlink"
    symlink.symlink_to(external)
    hardlink = tmp_path / "hardlink"
    os.link(external, hardlink)

    with pytest.raises(RuntimeError, match="symlink"):
        kanban_db._root_own_profile_path(symlink)
    with pytest.raises(RuntimeError, match="multiple links"):
        kanban_db._root_own_profile_path(hardlink)


@pytest.mark.skipif(
    os.name != "posix" or not hasattr(os, "geteuid") or os.geteuid() != 0,
    reason="requires Linux root",
)
def test_root_own_profile_tree_rejects_nested_links_and_path_race(tmp_path, monkeypatch):
    import pwd

    stale = pwd.getpwnam("nobody")
    tree = tmp_path / "tree"
    tree.mkdir()
    external = tmp_path / "external"
    external.write_text("secret", encoding="utf-8")
    os.chown(external, stale.pw_uid, stale.pw_gid)
    os.link(external, tree / "hardlink")

    with pytest.raises(RuntimeError, match="multiple links"):
        kanban_db._root_own_profile_path(tree, recursive=True)
    assert external.stat().st_uid == stale.pw_uid

    (tree / "hardlink").unlink()
    (tree / "symlink").symlink_to(external)
    with pytest.raises(RuntimeError, match="symlink"):
        kanban_db._root_own_profile_path(tree, recursive=True)
    (tree / "symlink").unlink()

    real_parent = tmp_path / "real-parent"
    real_parent.mkdir()
    (real_parent / "protected").mkdir()
    linked_parent = tmp_path / "linked-parent"
    linked_parent.symlink_to(real_parent, target_is_directory=True)
    with pytest.raises(RuntimeError, match="symlink in protected path"):
        kanban_db._root_own_profile_path(linked_parent / "protected", recursive=True)

    target = tree / "raced"
    target.write_text("first", encoding="utf-8")
    replacement = tmp_path / "replacement"
    replacement.write_text("second", encoding="utf-8")
    real_open = os.open
    swapped = False

    def racing_open(path, flags, *args, **kwargs):
        nonlocal swapped
        if not swapped and path == target.name and kwargs.get("dir_fd") is not None:
            os.replace(replacement, target)
            swapped = True
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(kanban_db.os, "open", racing_open)
    monkeypatch.setattr(
        kanban_db.os,
        "supports_dir_fd",
        set(os.supports_dir_fd) | {racing_open},
    )
    with pytest.raises(RuntimeError, match="changed during ownership repair"):
        kanban_db._root_own_profile_path(target)


@pytest.mark.skipif(
    os.name != "posix"
    or not hasattr(os, "geteuid")
    or os.geteuid() != 0  # windows-footgun: ok - guarded POSIX integration test
    or shutil.which("setfacl") is None,
    reason="requires Linux root with setfacl",
)
def test_state_sidecar_link_is_rejected_before_sqlite_open(tmp_path, monkeypatch):
    profile = tmp_path / "profiles" / "engineering"
    profile.mkdir(parents=True)
    external = tmp_path / "external-wal"
    external.write_text("external", encoding="utf-8")
    (profile / "state.db-wal").symlink_to(external)
    connect = mock.Mock(side_effect=AssertionError("SQLite must not open before link validation"))
    monkeypatch.setattr(kanban_db.sqlite3, "connect", connect)

    with pytest.raises(RuntimeError, match="symlink"):
        kanban_db._grant_dropped_worker_profile_access(str(profile), "nobody")
    connect.assert_not_called()


def test_dropped_worker_profile_acl_fails_closed_without_wal(tmp_path, monkeypatch):
    profile = tmp_path / "profiles" / "engineering"
    profile.mkdir(parents=True)
    monkeypatch.setattr(
        kanban_db.shutil,
        "which",
        lambda name: "/usr/bin/setfacl" if name == "setfacl" else None,
    )
    monkeypatch.setattr(
        kanban_db.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stderr=b""),
    )
    monkeypatch.setattr(kanban_db, "_root_own_profile_path", lambda *_args, **_kwargs: None)

    class DeleteJournalConnection:
        def execute(self, _sql):
            return SimpleNamespace(fetchone=lambda: ("delete",))

        def close(self):
            pass

    monkeypatch.setattr(
        kanban_db.sqlite3,
        "connect",
        lambda _path: DeleteJournalConnection(),
    )

    with pytest.raises(RuntimeError, match="requires WAL-capable storage"):
        kanban_db._grant_dropped_worker_profile_access(str(profile), "ocworker")


@pytest.mark.skipif(
    os.name != "posix"
    or not hasattr(os, "geteuid")
    or os.geteuid() != 0  # windows-footgun: ok - guarded POSIX integration test
    or shutil.which("setfacl") is None
    or shutil.which("setpriv") is None,
    reason="requires Linux root with setfacl and setpriv",
)
def test_dropped_worker_profile_acl_enforces_protected_and_runtime_access(monkeypatch):
    import pwd

    worker = pwd.getpwnam("nobody")
    if worker.pw_uid == 0:
        pytest.skip("nobody unexpectedly resolves to root")

    stale_worker = None
    for candidate in ("daemon", "www-data", "systemd-network"):
        try:
            account = pwd.getpwnam(candidate)
        except KeyError:
            continue
        if account.pw_uid not in (0, worker.pw_uid):
            stale_worker = account
            break
    if stale_worker is None:
        pytest.skip("requires a second non-root account for stale ACL coverage")

    base = Path(tempfile.mkdtemp(prefix="kanban-profile-acl-", dir="/tmp"))
    profile = base / "profiles" / "engineering"
    try:
        profile.mkdir(parents=True, mode=0o700)
        os.chmod(base, 0o755)
        os.chmod(profile.parent, 0o755)
        for dirname in ("memories", "skills", "runtime", "sessions", "logs"):
            (profile / dirname).mkdir(mode=0o700)
        runtime_template = (
            Path(__file__).resolve().parents[1]
            / "profile_templates"
            / "engineering"
            / "runtime"
        )
        protected = {
            ".env": "secret\n",
            "config.yaml": "model: protected\n",
            "SOUL.md": "identity\n",
            "memories/MEMORY.md": "memory\n",
            "skills/SKILL.md": "skill\n",
            "runtime/eng_eval": (runtime_template / "eng_eval").read_text(encoding="utf-8"),
            "runtime/eng_review_workflow": (runtime_template / "eng_review_workflow").read_text(
                encoding="utf-8"
            ),
        }
        for relative, content in protected.items():
            path = profile / relative
            path.write_text(content, encoding="utf-8")
            path.chmod(0o700 if relative.startswith("runtime/") else 0o600)

        conn = sqlite3.connect(profile / "state.db")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE seeded (value INTEGER)")
        conn.commit()
        conn.close()

        # Simulate an upgrade from a previously mapped worker: it owns the
        # profile controls and also retains recursive/default write ACLs.
        for path in (
            profile,
            profile / "memories",
            profile / "skills",
            profile / "runtime",
            *(profile / relative for relative in protected),
        ):
            os.chown(path, stale_worker.pw_uid, stale_worker.pw_gid)
        subprocess.run(
            ["setfacl", "-R", "-m", f"u:{stale_worker.pw_name}:rwX,m::rwx", str(profile)],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["setfacl", "-R", "-m", f"d:u:{stale_worker.pw_name}:rwX,d:m::rwx", str(profile)],
            check=True,
            capture_output=True,
        )

        real_run = subprocess.run

        def profile_only_setfacl(args, **kwargs):
            target = Path(args[-1])
            try:
                target.relative_to(profile)
            except ValueError:
                return subprocess.CompletedProcess(args, 0, b"", b"")
            return real_run(args, **kwargs)

        monkeypatch.setattr(kanban_db.subprocess, "run", profile_only_setfacl)
        kanban_db._grant_dropped_worker_profile_access(str(profile), worker.pw_name)

        for path in (
            profile,
            profile / "memories",
            profile / "skills",
            profile / "runtime",
            *(profile / relative for relative in protected),
            profile / "state.db",
            profile / "state.db-wal",
            profile / "state.db-shm",
        ):
            assert path.stat().st_uid == 0, f"{path} must be root-owned after migration"
        acl_dump = real_run(
            ["getfacl", "-R", "-cp", str(profile)],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        assert f"user:{stale_worker.pw_name}:" not in acl_dump

        future_memory = profile / "memories" / "future"
        future_memory.mkdir()
        (future_memory / "entry.md").write_text("future\n", encoding="utf-8")

        worker_script = r'''
import ast
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

profile = Path(sys.argv[1])
result = {}
protected = [
    profile / ".env",
    profile / "config.yaml",
    profile / "SOUL.md",
    profile / "memories" / "MEMORY.md",
    profile / "memories" / "future" / "entry.md",
    profile / "skills" / "SKILL.md",
    profile / "runtime" / "eng_eval",
    profile / "runtime" / "eng_review_workflow",
]
result["readable"] = all(path.read_text(encoding="utf-8") for path in protected)
blocked = []
for path in protected:
    try:
        with path.open("a", encoding="utf-8") as handle:
            handle.write("tampered\n")
    except PermissionError:
        blocked.append(str(path.relative_to(profile)))
result["blocked"] = blocked

for launcher_name in ("eng_eval", "eng_review_workflow"):
    launcher = profile / "runtime" / launcher_name
    tree = ast.parse(launcher.read_text(encoding="utf-8"), filename=str(launcher))
    definitions = []
    for node in tree.body:
        if isinstance(node, ast.Try):
            break
        definitions.append(node)
    namespace = {"__file__": str(launcher)}
    exec(
        compile(ast.Module(body=definitions, type_ignores=[]), str(launcher), "exec"),
        namespace,
    )
    result[f"{launcher_name}_trusted"] = bool(
        namespace["regular_file"](launcher, owner_only=True, executable=True)
        and namespace["trusted_directory"](launcher.parent, owner_only=True)
        and namespace["trusted_directory"](profile, owner_only=True)
    )

for dirname in ("memories", "skills", "runtime"):
    try:
        (profile / dirname / "worker-created").write_text("tampered", encoding="utf-8")
    except PermissionError:
        result[f"{dirname}_create_blocked"] = True

fd, replacement = tempfile.mkstemp(prefix="acl-replacement-", dir="/tmp")
os.close(fd)
try:
    os.replace(replacement, profile / "config.yaml")
except PermissionError:
    result["replace_blocked"] = True
finally:
    try:
        os.unlink(replacement)
    except FileNotFoundError:
        pass

(profile / "sessions" / "worker.json").write_text("session", encoding="utf-8")
(profile / "logs" / "worker.log").write_text("log", encoding="utf-8")
conn = sqlite3.connect(profile / "state.db")
conn.execute("INSERT INTO seeded VALUES (42)")
conn.commit()
result["state_rows"] = conn.execute("SELECT value FROM seeded").fetchall()
conn.close()
print(json.dumps(result, sort_keys=True))
'''
        completed = real_run(
            [
                "setpriv",
                f"--reuid={worker.pw_uid}",
                f"--regid={worker.pw_gid}",
                "--clear-groups",
                "/usr/bin/python3",
                "-c",
                worker_script,
                str(profile),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        assert completed.returncode == 0, completed.stderr
        result = json.loads(completed.stdout)
        assert result["readable"] is True
        assert set(result["blocked"]) == {
            ".env",
            "config.yaml",
            "SOUL.md",
            "memories/MEMORY.md",
            "memories/future/entry.md",
            "skills/SKILL.md",
            "runtime/eng_eval",
            "runtime/eng_review_workflow",
        }
        assert result["memories_create_blocked"] is True
        assert result["skills_create_blocked"] is True
        assert result["runtime_create_blocked"] is True
        assert result["replace_blocked"] is True
        assert result["eng_eval_trusted"] is True
        assert result["eng_review_workflow_trusted"] is True
        assert result["state_rows"] == [[42]]
        assert (profile / "sessions" / "worker.json").read_text() == "session"
        assert (profile / "logs" / "worker.log").read_text() == "log"

        stale_attempt = real_run(
            [
                "setpriv",
                f"--reuid={stale_worker.pw_uid}",
                f"--regid={stale_worker.pw_gid}",
                "--clear-groups",
                sys.executable,
                "-c",
                "from pathlib import Path; "
                "Path(__import__('sys').argv[1]).open('a').write('tampered')",
                str(profile / "SOUL.md"),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        assert stale_attempt.returncode != 0
    finally:
        shutil.rmtree(base, ignore_errors=True)
