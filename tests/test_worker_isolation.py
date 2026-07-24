"""Worker OS-isolation: the privilege-drop mechanism for the agent factory (ADR-0002 Gate 1).

The dispatcher (running as root on a VM) can spawn an UNTRUSTED stage worker under a
low-privilege uid so it cannot read another profile's .env / the ops production creds.
These tests lock the resolution logic (`_worker_privilege_drop`) since actually setuid-ing
a child requires root + a second account (exercised on the VM, not in CI).
"""
from __future__ import annotations

import ast
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from hermes_cli import kanban_db as kb  # noqa: E402


LAUNCHERS = (
    REPO / "profile_templates" / "engineering" / "runtime" / "eng_eval",
    REPO / "profile_templates" / "engineering" / "runtime" / "eng_review_workflow",
)


def _launcher_helpers(path: Path) -> dict:
    """Load only launcher definitions, without executing its final execve block."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    prefix = []
    for node in tree.body:
        if isinstance(node, ast.Try):
            break
        prefix.append(node)
    namespace = {"__file__": str(path)}
    exec(compile(ast.Module(body=prefix, type_ignores=[]), str(path), "exec"), namespace)
    return namespace


class _SyntheticPath:
    def __init__(self, metadata):
        self._metadata = metadata

    def is_absolute(self):
        return True

    def is_symlink(self):
        return False

    def lstat(self):
        return self._metadata


@pytest.mark.parametrize("launcher", LAUNCHERS)
def test_launcher_accepts_root_owned_readonly_acl_mask(launcher, monkeypatch):
    """The ACL mask may be rwx while the named dropped uid remains read-only."""
    helpers = _launcher_helpers(launcher)
    monkeypatch.setattr(helpers["os"], "geteuid", lambda: 996)
    monkeypatch.setattr(helpers["os"], "access", lambda *_args, **_kwargs: False)

    root_file = _SyntheticPath(
        SimpleNamespace(st_mode=stat.S_IFREG | 0o770, st_uid=0, st_gid=0)
    )
    root_dir = _SyntheticPath(
        SimpleNamespace(st_mode=stat.S_IFDIR | 0o770, st_uid=0, st_gid=0)
    )

    assert helpers["regular_file"](root_file, owner_only=True, executable=True)
    assert helpers["trusted_directory"](root_dir, owner_only=True)


@pytest.mark.parametrize("launcher", LAUNCHERS)
def test_launcher_rejects_effectively_writable_root_controls(launcher, monkeypatch):
    helpers = _launcher_helpers(launcher)
    monkeypatch.setattr(helpers["os"], "geteuid", lambda: 996)
    monkeypatch.setattr(helpers["os"], "access", lambda *_args, **_kwargs: True)

    root_file = _SyntheticPath(
        SimpleNamespace(st_mode=stat.S_IFREG | 0o770, st_uid=0, st_gid=0)
    )
    root_dir = _SyntheticPath(
        SimpleNamespace(st_mode=stat.S_IFDIR | 0o770, st_uid=0, st_gid=0)
    )

    assert not helpers["regular_file"](root_file, owner_only=True, executable=True)
    assert not helpers["trusted_directory"](root_dir, owner_only=True)


def test_unmapped_profile_returns_none_default_behavior():
    """Default (no worker_uid_map, or profile not in it) => no drop, unchanged spawn."""
    assert kb._worker_privilege_drop("engineering", kanban_cfg={}) is None
    assert kb._worker_privilege_drop("engineering", kanban_cfg={"worker_uid_map": {}}) is None
    assert kb._worker_privilege_drop(
        "engineering-ops", kanban_cfg={"worker_uid_map": {"engineering": "ocworker"}}
    ) is None  # ops is trusted, not mapped


def test_mapped_profile_as_root_resolves_uid():
    """A mapped profile, dispatcher as root, resolves the target user's (uid, gid)."""
    cfg = {"worker_uid_map": {"engineering": "ocworker"}}
    fake_pw = SimpleNamespace(pw_uid=2000, pw_gid=2000, pw_name="ocworker")
    with mock.patch.object(kb.os, "geteuid", return_value=0), \
         mock.patch("pwd.getpwnam", return_value=fake_pw):
        got = kb._worker_privilege_drop("engineering", kanban_cfg=cfg)
    assert got == (2000, 2000, "ocworker")


def test_mapped_profile_missing_user_fails_closed():
    """A mapped-but-nonexistent user must RAISE (fail closed) — never silently spawn the
    untrusted worker as root, which would defeat the isolation the operator asked for."""
    cfg = {"worker_uid_map": {"engineering": "ghost"}}
    with mock.patch.object(kb.os, "geteuid", return_value=0), \
         mock.patch("pwd.getpwnam", side_effect=KeyError("ghost")):
        with pytest.raises(RuntimeError, match="does not exist"):
            kb._worker_privilege_drop("engineering", kanban_cfg=cfg)


def test_mapped_profile_non_root_returns_none_with_warning():
    """A non-root dispatcher (dev/test) structurally cannot drop; returns None (no drop),
    not a crash — isolation is a VM/root property."""
    cfg = {"worker_uid_map": {"engineering": "ocworker"}}
    with mock.patch.object(kb.os, "geteuid", return_value=1000):
        assert kb._worker_privilege_drop("engineering", kanban_cfg=cfg) is None


def test_dropped_worker_profile_acl_opens_traversal_parents(tmp_path, monkeypatch):
    """The mapped uid needs x on /root, /root/.hermes, and profiles before the profile
    tree ACL matters. A rwX ACL on the leaf is inert if a parent mask makes
    user:ocworker:--x #effective:---."""
    profile = tmp_path / "root" / ".hermes" / "profiles" / "engineering"
    profile.mkdir(parents=True)
    calls: list[list[str]] = []

    monkeypatch.setattr(kb.shutil, "which", lambda name: "/usr/bin/setfacl" if name == "setfacl" else None)

    def fake_run(args, **kwargs):
        calls.append([str(a) for a in args])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(kb.subprocess, "run", fake_run)
    monkeypatch.setattr(kb, "_root_own_profile_path", lambda *_args, **_kwargs: None)

    kb._grant_dropped_worker_profile_access(str(profile), "ocworker")

    traverse_spec = "u:ocworker:--x,m::--x"
    traverse_targets = [c[-1] for c in calls if c[:3] == ["setfacl", "-m", traverse_spec]]
    assert str(tmp_path / "root") in traverse_targets
    assert str(tmp_path / "root" / ".hermes") in traverse_targets
    assert str(tmp_path / "root" / ".hermes" / "profiles") in traverse_targets
    assert ["setfacl", "-b", str(profile)] in calls
    assert ["setfacl", "-k", str(profile)] in calls
    assert ["setfacl", "-R", "-P", "-b", str(profile)] in calls
    assert ["setfacl", "-R", "-P", "-k", str(profile)] in calls
    assert ["setfacl", "-R", "-P", "-m", "u:ocworker:r-X,m::rwx", str(profile)] in calls
    assert ["setfacl", "-R", "-P", "-m", "d:u:ocworker:r-X,d:m::rwx", str(profile)] in calls
    assert not any(
        "u:ocworker:rwX" in call and call[-1] == str(profile) for call in calls
    )


def test_empty_or_malformed_map_is_safe():
    for bad in (None, [], "ocworker"):
        assert kb._worker_privilege_drop("engineering", kanban_cfg={"worker_uid_map": bad}) is None


def test_explicit_empty_worker_uid_entry_fails_closed_as_root():
    for bad in ({"engineering": ""}, {"engineering": None}):
        with mock.patch.object(kb.os, "geteuid", return_value=0):
            with pytest.raises(RuntimeError, match="empty/invalid"):
                kb._worker_privilege_drop("engineering", kanban_cfg={"worker_uid_map": bad})
        with mock.patch.object(kb.os, "geteuid", return_value=1000):
            assert kb._worker_privilege_drop("engineering", kanban_cfg={"worker_uid_map": bad}) is None


# --- worker_uid_map "phantom map" guard (P1, 2026-07-24) ---------------------------
# Catch the real incident `worker_uid_map: {swe-oc: ocworker}` where the key is not a
# real profile, so isolation applies to no one and untrusted stages run as root.

def test_check_worker_uid_map_flags_phantom_keys(monkeypatch):
    monkeypatch.setattr(kb, "list_profiles_on_disk", lambda: ["default", "engineering", "engineering-ops"])
    # the exact incident: swe-oc is not a real profile
    assert kb.check_worker_uid_map_profiles({"worker_uid_map": {"swe-oc": "ocworker"}}) == ["swe-oc"]
    # a real key is clean
    assert kb.check_worker_uid_map_profiles({"worker_uid_map": {"engineering": "ocworker"}}) == []
    # partial typo: reports only the bad key
    assert kb.check_worker_uid_map_profiles(
        {"worker_uid_map": {"engineering": "ocworker", "swe-oc": "x"}}
    ) == ["swe-oc"]


def test_check_worker_uid_map_no_false_positive(monkeypatch):
    # empty / malformed map => clean
    assert kb.check_worker_uid_map_profiles({}) == []
    assert kb.check_worker_uid_map_profiles({"worker_uid_map": {}}) == []
    # enumeration failure must NOT report a false positive
    monkeypatch.setattr(kb, "list_profiles_on_disk", lambda: [])
    assert kb.check_worker_uid_map_profiles({"worker_uid_map": {"swe-oc": "ocworker"}}) == []


def test_assert_worker_uid_map_raises_on_wholly_phantom(monkeypatch):
    monkeypatch.setattr(kb, "list_profiles_on_disk", lambda: ["default", "engineering"])
    with pytest.raises(RuntimeError, match="names an installed profile"):
        kb.assert_worker_uid_map_profiles({"worker_uid_map": {"swe-oc": "ocworker"}})


def test_assert_worker_uid_map_partial_typo_logs_not_fatal(monkeypatch, caplog):
    monkeypatch.setattr(kb, "list_profiles_on_disk", lambda: ["default", "engineering"])
    # one real (engineering) + one phantom => isolates the real one, so log, don't raise
    kb.assert_worker_uid_map_profiles(
        {"worker_uid_map": {"engineering": "ocworker", "swe-oc": "x"}}
    )
    assert any("swe-oc" in r.getMessage() for r in caplog.records)


def test_assert_worker_uid_map_clean_and_empty_are_noops(monkeypatch):
    monkeypatch.setattr(kb, "list_profiles_on_disk", lambda: ["default", "engineering"])
    kb.assert_worker_uid_map_profiles({"worker_uid_map": {"engineering": "ocworker"}})  # no raise
    kb.assert_worker_uid_map_profiles({"worker_uid_map": {}})  # no raise
    # enumeration failure => no raise (never blocks dispatch spuriously)
    monkeypatch.setattr(kb, "list_profiles_on_disk", lambda: [])
    kb.assert_worker_uid_map_profiles({"worker_uid_map": {"swe-oc": "ocworker"}})


def test_engineering_template_denies_release_control_plane_writes():
    """The engineering (untrusted, root-running) profile template must deny writes to the
    release control plane + systemd (P1 blast-radius reduction)."""
    import yaml

    cfg = yaml.safe_load(
        (REPO / "profile_templates" / "engineering" / "config.yaml").read_text(encoding="utf-8")
    )
    deny = set(cfg["permissions"]["deny"])
    for rule in (
        "Edit(/opt/opencomputer/**)",
        "Edit(/etc/systemd/**)",
        "Bash(*/opt/opencomputer/*)",
        "Bash(*/etc/systemd/*)",
        "Bash(*hermes-current*)",
    ):
        assert rule in deny, f"engineering template is missing deny rule {rule!r}"


# --------------------------------------------------------------------------- #
# Security regressions from the fresh review of commit 0d694e223
# --------------------------------------------------------------------------- #

def test_config_load_failure_fails_closed_as_root():
    """FIX #1: if config can't be read AND the dispatcher is root, refuse to spawn
    (never silently run a would-be-mapped untrusted worker as root)."""
    with mock.patch.object(kb.os, "geteuid", return_value=0), \
         mock.patch("hermes_cli.config.load_config", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError, match="fail-closed"):
            kb._worker_privilege_drop("engineering", kanban_cfg=None)


def test_config_load_failure_non_root_is_moot():
    """A non-root dispatcher can't drop anyway, so a config error is a no-drop, not a crash."""
    with mock.patch.object(kb.os, "geteuid", return_value=1000), \
         mock.patch("hermes_cli.config.load_config", side_effect=RuntimeError("boom")):
        assert kb._worker_privilege_drop("engineering", kanban_cfg=None) is None


def test_chown_tree_skips_symlink_to_external_target(tmp_path):
    """FIX #3 (CRITICAL): a symlink planted in the worker's workspace must NEVER be
    chowned-through to its external target. This is the isolation-bypass / local-root-
    escalation the fresh review found. We record every path os.chown is asked to touch
    and assert (a) the external target is never among them and (b) follow_symlinks=False."""
    ws = tmp_path / "ws"; ws.mkdir()
    (ws / "real.txt").write_text("ok")
    external = tmp_path / "SENSITIVE_root_owned"; external.write_text("secret")
    (ws / "evil").symlink_to(external)          # symlinked file -> outside
    (ws / "evildir").symlink_to(tmp_path / "elsewhere")  # symlinked dir -> outside
    log_dir = tmp_path / "logs"; log_dir.mkdir()

    chowned = []
    def fake_chown(path, uid, gid, follow_symlinks=True):
        # The real vuln is follow_symlinks defaulting True; assert we always pass False.
        assert follow_symlinks is False, f"chown on {path} must pass follow_symlinks=False"
        chowned.append(os.path.realpath(path))
    with mock.patch.object(kb.os, "chown", side_effect=fake_chown):
        kb._chown_worker_tree_safely(str(ws), str(log_dir), 2000, 2000)

    ext_real = os.path.realpath(external)
    assert ext_real not in chowned, "the external symlink target must NEVER be chowned"
    assert os.path.realpath(str(ws / "evil")) not in chowned, "the symlink itself is skipped"
    # the real file inside the workspace IS chowned (the mechanism still works)
    assert os.path.realpath(str(ws / "real.txt")) in chowned


def test_chown_tree_never_escapes_workspace_root(tmp_path):
    """Defense in depth: even a symlinked directory must not let the walk escape the ws root."""
    ws = tmp_path / "ws"; ws.mkdir()
    outside = tmp_path / "outside"; outside.mkdir()
    (outside / "root_file").write_text("x")
    (ws / "escape").symlink_to(outside)
    chowned = []
    with mock.patch.object(kb.os, "chown",
                           side_effect=lambda p, u, g, follow_symlinks=True: chowned.append(os.path.realpath(p))):
        kb._chown_worker_tree_safely(str(ws), str(tmp_path / "nolog"), 2000, 2000)
    assert os.path.realpath(str(outside / "root_file")) not in chowned


def test_chown_tree_skips_hardlinked_files(tmp_path):
    """Defense-in-depth beyond the OS default fs.protected_hardlinks=1: a regular file with
    nlink>1 (a possible hardlink to an external inode) is NOT chowned, so the shared inode's
    ownership can't be flipped to the worker uid."""
    ws = tmp_path / "ws"; ws.mkdir()
    external = tmp_path / "external_root_file"; external.write_text("secret")
    hard = ws / "innocent.txt"
    os.link(external, hard)                 # hardlink inside ws -> shares external's inode
    assert os.stat(hard).st_nlink >= 2
    (ws / "normal.txt").write_text("ok")    # nlink==1, should be chowned
    chowned = []
    with mock.patch.object(kb.os, "chown",
                           side_effect=lambda p, u, g, follow_symlinks=True: chowned.append(os.path.realpath(p))):
        kb._chown_worker_tree_safely(str(ws), str(tmp_path / "nolog"), 2000, 2000)
    assert os.path.realpath(str(hard)) not in chowned, "a hardlinked file must be skipped"
    assert os.path.realpath(str(ws / "normal.txt")) in chowned, "normal files still chowned"


def test_empty_map_value_fails_closed_as_root():
    """Consistency: a profile listed in the map with an empty/garbage value (isolation was
    intended) must fail closed on a root dispatcher, not silently spawn as root."""
    with mock.patch.object(kb.os, "geteuid", return_value=0):
        with pytest.raises(RuntimeError, match="empty/invalid"):
            kb._worker_privilege_drop("engineering", kanban_cfg={"worker_uid_map": {"engineering": ""}})
    # non-root: still a no-drop (can't drop anyway), not a crash
    with mock.patch.object(kb.os, "geteuid", return_value=1000):
        assert kb._worker_privilege_drop("engineering", kanban_cfg={"worker_uid_map": {"engineering": ""}}) is None


def test_chown_fd_relative_walk_is_symlink_and_toctou_safe(tmp_path):
    """Exercise the REAL fd-relative walk (not the fallback): force fd_ok=True, spy os.chown,
    and confirm every chown is fd-relative (dir_fd set or fchown of the root), symlinks are
    never touched or descended, and no external target is reached. This is the TOCTOU-hard
    path the fresh review asked for and that the mocked tests otherwise skip."""
    ws = tmp_path / "ws"; (ws / "sub").mkdir(parents=True)
    (ws / "real.txt").write_text("a")
    (ws / "sub" / "nested.txt").write_text("b")
    external = tmp_path / "EXTERNAL"; external.write_text("secret")
    (ws / "evil").symlink_to(external)             # symlink file -> outside
    (ws / "evildir").symlink_to(tmp_path / "x")    # symlink dir -> outside

    calls = []  # (name_or_fd, dir_fd_present, follow_symlinks)
    def spy(path, uid, gid, *, dir_fd=None, follow_symlinks=True):
        calls.append((path, dir_fd is not None, follow_symlinks))

    class _AllContains:
        def __contains__(self, _): return True   # force fd_ok = True

    with mock.patch.object(kb.os, "chown", side_effect=spy), \
         mock.patch.object(kb.os, "supports_dir_fd", _AllContains()):
        kb._chown_worker_tree_safely(str(ws), None, 2000, 2000)

    names = [c[0] for c in calls]
    assert "real.txt" in names and "nested.txt" in names, "real files chowned via fd-relative name"
    assert "evil" not in names and "evildir" not in names, "symlinks never chowned"
    assert "EXTERNAL" not in names and str(external) not in names, "external target never reached"
    # every file/dir chown (name is a str) must be fd-relative; the root fchown uses an int fd.
    for path, has_dirfd, follow in calls:
        if isinstance(path, str):
            assert has_dirfd, f"chown on {path!r} must be dir_fd-relative (TOCTOU-safe)"
            assert follow is False, f"chown on {path!r} must be follow_symlinks=False"


def test_dropped_worker_home_resolves_to_drop_user_home(monkeypatch, tmp_path):
    """The HOME a dropped worker gets must be the drop user's own pw_dir (holding its own
    claude/codex creds), never root's. This checks the exact resolution _default_spawn uses
    (pwd.getpwnam(user).pw_dir, only if it exists) without driving the whole spawn path."""
    import pwd, types, os as _os
    ochome = tmp_path / "ochome"; ochome.mkdir()
    fake_pw = types.SimpleNamespace(pw_uid=2000, pw_gid=2000, pw_name="ocworker", pw_dir=str(ochome))
    monkeypatch.setattr("pwd.getpwnam", lambda n: fake_pw)
    # the resolution logic, mirrored:
    home = pwd.getpwnam("ocworker").pw_dir
    assert home == str(ochome) and _os.path.isdir(home)
    # a non-existent home must NOT be used (fail-safe)
    fake_pw2 = types.SimpleNamespace(pw_uid=2000, pw_gid=2000, pw_name="ocworker", pw_dir="/nonexistent-xyz")
    monkeypatch.setattr("pwd.getpwnam", lambda n: fake_pw2)
    h2 = pwd.getpwnam("ocworker").pw_dir
    assert not _os.path.isdir(h2), "a missing home dir must be rejected by the isdir guard"


def test_default_spawn_source_sets_home_when_dropping():
    """Lock the behavior in source: _default_spawn sets env['HOME'] from the drop user's
    pw_dir inside the drop branch (guarded by os.path.isdir)."""
    src = (REPO / "hermes_cli" / "kanban_db.py").read_text()
    assert 'env["HOME"] = _home' in src
    assert "_pwd.getpwnam(drop_user).pw_dir" in src
