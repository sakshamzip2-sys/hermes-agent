"""Regression tests for #34107 — Docker UID/GID handling in ensure_hermes_home.

When OpenComputer runs in Docker with ``HERMES_UID=1000`` / ``HERMES_GID=911``,
the entrypoint chowns the top-level ``HERMES_HOME`` once at startup. But
subdirectories created at runtime by ``ensure_hermes_home()`` — especially
for profile namespaces under ``profiles/<name>/`` spawned by kanban
workers — were landing as ``root:root`` and blocking subsequent
uid-mapped worker invocations with ``PermissionError [Errno 13]``.

The fix is a ``_chown_to_hermes_uid`` helper that reads the env vars and
applies chown after ``mkdir``, invoked from ``_secure_dir`` (which already
runs after every directory creation in the home-init path).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest


# ---------------------------------------------------------------------------
# _resolve_hermes_uid_gid
# ---------------------------------------------------------------------------


class TestResolveHermesUidGid:
    def test_returns_parsed_values_when_both_set(self, monkeypatch):
        monkeypatch.setenv("HERMES_UID", "1000")
        monkeypatch.setenv("HERMES_GID", "911")
        from hermes_cli.config import _resolve_hermes_uid_gid
        uid, gid = _resolve_hermes_uid_gid()
        assert uid == 1000
        assert gid == 911

    def test_returns_none_when_unset(self, monkeypatch):
        monkeypatch.delenv("HERMES_UID", raising=False)
        monkeypatch.delenv("HERMES_GID", raising=False)
        from hermes_cli.config import _resolve_hermes_uid_gid
        uid, gid = _resolve_hermes_uid_gid()
        assert uid is None
        assert gid is None

    def test_uid_only_returns_gid_none(self, monkeypatch):
        monkeypatch.setenv("HERMES_UID", "1000")
        monkeypatch.delenv("HERMES_GID", raising=False)
        from hermes_cli.config import _resolve_hermes_uid_gid
        uid, gid = _resolve_hermes_uid_gid()
        assert uid == 1000
        assert gid is None

    def test_invalid_uid_returns_none_for_that_field(self, monkeypatch):
        monkeypatch.setenv("HERMES_UID", "not-a-number")
        monkeypatch.setenv("HERMES_GID", "911")
        from hermes_cli.config import _resolve_hermes_uid_gid
        uid, gid = _resolve_hermes_uid_gid()
        assert uid is None
        assert gid == 911

    def test_empty_string_treated_as_unset(self, monkeypatch):
        monkeypatch.setenv("HERMES_UID", "")
        monkeypatch.setenv("HERMES_GID", "")
        from hermes_cli.config import _resolve_hermes_uid_gid
        uid, gid = _resolve_hermes_uid_gid()
        assert uid is None
        assert gid is None

    def test_whitespace_padded_values(self, monkeypatch):
        monkeypatch.setenv("HERMES_UID", " 1000 ")
        monkeypatch.setenv("HERMES_GID", "  911")
        from hermes_cli.config import _resolve_hermes_uid_gid
        uid, gid = _resolve_hermes_uid_gid()
        assert uid == 1000
        assert gid == 911

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows-specific")
    def test_windows_returns_none_none(self, monkeypatch):
        monkeypatch.setenv("HERMES_UID", "1000")
        monkeypatch.setenv("HERMES_GID", "911")
        from hermes_cli.config import _resolve_hermes_uid_gid
        uid, gid = _resolve_hermes_uid_gid()
        assert uid is None
        assert gid is None


# ---------------------------------------------------------------------------
# _chown_to_hermes_uid
# ---------------------------------------------------------------------------


class TestChownToHermesUid:
    def test_calls_os_chown_when_both_set(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_UID", "1000")
        monkeypatch.setenv("HERMES_GID", "911")
        from hermes_cli import config as cfg

        d = tmp_path / "subdir"
        d.mkdir()

        with patch.object(cfg.os, "chown") as mock_chown:
            cfg._chown_to_hermes_uid(d)
        mock_chown.assert_called_once_with(d, 1000, 911, follow_symlinks=False)

    def test_uses_minus_one_for_missing_field(self, tmp_path, monkeypatch):
        """When only one env var is set, the other field passes -1 to
        os.chown which means 'do not change' on POSIX."""
        monkeypatch.setenv("HERMES_UID", "1000")
        monkeypatch.delenv("HERMES_GID", raising=False)
        from hermes_cli import config as cfg

        d = tmp_path / "subdir"
        d.mkdir()

        with patch.object(cfg.os, "chown") as mock_chown:
            cfg._chown_to_hermes_uid(d)
        mock_chown.assert_called_once_with(d, 1000, -1, follow_symlinks=False)

    def test_no_op_when_neither_set(self, tmp_path, monkeypatch):
        monkeypatch.delenv("HERMES_UID", raising=False)
        monkeypatch.delenv("HERMES_GID", raising=False)
        from hermes_cli import config as cfg

        d = tmp_path / "subdir"
        d.mkdir()

        with patch.object(cfg.os, "chown") as mock_chown:
            cfg._chown_to_hermes_uid(d)
        mock_chown.assert_not_called()

    def test_eperm_is_silently_swallowed(self, tmp_path, monkeypatch):
        """When running as non-root, os.chown raises EPERM. That's fine —
        the entrypoint's startup chown -R will pick it up on restart, and
        in most cases the dir was already correctly-owned by the calling
        user anyway."""
        monkeypatch.setenv("HERMES_UID", "1000")
        monkeypatch.setenv("HERMES_GID", "911")
        from hermes_cli import config as cfg

        d = tmp_path / "subdir"
        d.mkdir()

        def _raises_eperm(*args, **kwargs):
            raise PermissionError("operation not permitted")

        with patch.object(cfg.os, "chown", side_effect=_raises_eperm):
            # Must not raise — the catch is non-fatal.
            cfg._chown_to_hermes_uid(d)

    def test_attributeerror_swallowed_for_windows_compat(self, tmp_path, monkeypatch):
        """os.chown doesn't exist on Windows. Catching AttributeError keeps
        the helper portable."""
        monkeypatch.setenv("HERMES_UID", "1000")
        monkeypatch.setenv("HERMES_GID", "911")
        from hermes_cli import config as cfg

        d = tmp_path / "subdir"
        d.mkdir()

        with patch.object(cfg.os, "chown", side_effect=AttributeError("no chown on this platform")):
            cfg._chown_to_hermes_uid(d)  # must not raise


# ---------------------------------------------------------------------------
# End-to-end: _secure_dir now also chowns
# ---------------------------------------------------------------------------


class TestSecureDirChown:
    @pytest.mark.skipif(sys.platform == "win32", reason="chown is no-op on Windows")
    def test_secure_dir_invokes_chown_when_env_set(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_UID", "1000")
        monkeypatch.setenv("HERMES_GID", "911")
        from hermes_cli import config as cfg

        d = tmp_path / "subdir"
        d.mkdir()

        with patch.object(cfg.os, "chown") as mock_chown:
            cfg._secure_dir(d)
        mock_chown.assert_called_once_with(d, 1000, 911, follow_symlinks=False)

    @pytest.mark.skipif(sys.platform == "win32", reason="chown is no-op on Windows")
    def test_secure_dir_no_chown_when_env_unset(self, tmp_path, monkeypatch):
        monkeypatch.delenv("HERMES_UID", raising=False)
        monkeypatch.delenv("HERMES_GID", raising=False)
        from hermes_cli import config as cfg

        d = tmp_path / "subdir"
        d.mkdir()

        with patch.object(cfg.os, "chown") as mock_chown:
            cfg._secure_dir(d)
        mock_chown.assert_not_called()


# ---------------------------------------------------------------------------
# Security regression: symlink-following chown/chmod local privilege
# escalation. A follow-up security audit of the analogous fix in
# hermes_cli/kanban_db.py found this same vulnerability class here, live and
# unpatched — planting a symlink at one of ensure_hermes_home()'s fixed
# subdir names (created at runtime by uid-dropped kanban workers, per
# _secure_dir's own docstring) got chmod'd and chowned THROUGH to the
# symlink's external target. These tests plant a REAL symlink and assert the
# external target is provably untouched, not just that a mock was/wasn't
# called — the previous test-coverage gap (kanban_db.py's O_NOFOLLOW fix had
# zero dedicated regression test) is exactly what this section closes.
# ---------------------------------------------------------------------------


class TestSecureDirSymlinkAttack:
    @pytest.mark.skipif(sys.platform == "win32", reason="symlinks/chown semantics differ on Windows")
    def test_chown_does_not_follow_symlink_to_external_target(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_UID", "1000")
        monkeypatch.setenv("HERMES_GID", "911")
        from hermes_cli import config as cfg

        external_target = tmp_path / "external_sensitive_dir"
        external_target.mkdir()
        before_mode = external_target.stat().st_mode

        attacker_symlink = tmp_path / "profile_home_logs"
        attacker_symlink.symlink_to(external_target)

        with patch.object(cfg.os, "chown") as mock_chown:
            cfg._chown_to_hermes_uid(attacker_symlink)
        mock_chown.assert_not_called()
        assert external_target.stat().st_mode == before_mode

    @pytest.mark.skipif(sys.platform == "win32", reason="symlinks/chown semantics differ on Windows")
    def test_secure_dir_does_not_chmod_or_chown_through_symlink(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_UID", "1000")
        monkeypatch.setenv("HERMES_GID", "911")
        from hermes_cli import config as cfg

        external_target = tmp_path / "external_sensitive_dir"
        external_target.mkdir(mode=0o755)
        os.chmod(external_target, 0o755)  # mkdir(mode=) is umask-affected; force it
        before_mode = external_target.stat().st_mode

        attacker_symlink = tmp_path / "profile_home_logs"
        attacker_symlink.symlink_to(external_target)

        with patch.object(cfg.os, "chown") as mock_chown, patch.object(cfg.os, "chmod") as mock_chmod:
            cfg._secure_dir(attacker_symlink)
        mock_chown.assert_not_called()
        mock_chmod.assert_not_called()
        assert external_target.stat().st_mode == before_mode
        assert attacker_symlink.is_symlink()  # the symlink itself is left alone too

    @pytest.mark.skipif(sys.platform == "win32", reason="symlinks/chown semantics differ on Windows")
    def test_secure_dir_real_directory_still_secured(self, tmp_path, monkeypatch):
        """Guard rail: the symlink defense must not break the normal case."""
        monkeypatch.delenv("HERMES_UID", raising=False)
        monkeypatch.delenv("HERMES_GID", raising=False)
        from hermes_cli import config as cfg

        d = tmp_path / "real_subdir"
        d.mkdir(mode=0o755)
        os.chmod(d, 0o755)

        cfg._secure_dir(d)
        assert not d.is_symlink()
        assert d.stat().st_mode & 0o777 == 0o700
