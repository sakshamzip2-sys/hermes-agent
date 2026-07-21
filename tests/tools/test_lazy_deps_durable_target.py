"""Tests for the durable lazy-install target (immutable Docker images).

These cover the mechanism that lets opt-in backends lazy-install on the
sealed-venv Docker image without being able to break the agent core:
installs are redirected to a writable dir on the data volume, and that dir
is appended to the END of ``sys.path`` so the core venv always wins name
collisions.

The headline invariant — *a package in the durable store can never shadow
a core module* — is proved with a REAL install into a temp target (no
mocked pip), exercising the actual ``--target`` + sys.path-append path.
That E2E test is guarded by network availability; everything else is pure
unit logic with no network.
"""

from __future__ import annotations

import errno
import os
import subprocess
import shutil
import sys
import sysconfig
import threading
import zipfile
from pathlib import Path

import pytest

from tools import lazy_deps as ld


def _write_dist_info(
    target: Path, *, name: str = "somepkg", version: str = "1.2.3"
) -> None:
    metadata = target / f"{name}-{version}.dist-info"
    metadata.mkdir(exist_ok=True)
    (metadata / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        encoding="utf-8",
    )
    (metadata / "RECORD").write_text(
        f"{metadata.name}/METADATA,,\n{metadata.name}/RECORD,,\n",
        encoding="utf-8",
    )


@pytest.fixture(autouse=True)
def _close_test_generation_leases():
    existing = set(ld._GENERATION_LEASES)
    yield
    for path in set(ld._GENERATION_LEASES) - existing:
        fd, slot = ld._GENERATION_LEASES.pop(path)
        try:
            if ld._fcntl is not None:
                ld._fcntl.flock(fd, ld._fcntl.LOCK_UN)
            elif ld._msvcrt is not None and slot is not None:
                os.lseek(fd, slot, os.SEEK_SET)
                ld._msvcrt.locking(fd, ld._msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)


# ---------------------------------------------------------------------------
# Target resolution + gating
# ---------------------------------------------------------------------------


class TestTargetResolution:
    def test_no_target_when_env_unset(self, monkeypatch):
        monkeypatch.delenv(ld._LAZY_TARGET_ENV, raising=False)
        assert ld._lazy_install_target() is None

    def test_no_target_when_env_blank(self, monkeypatch):
        monkeypatch.setenv(ld._LAZY_TARGET_ENV, "   ")
        assert ld._lazy_install_target() is None

    def test_target_resolved_when_set(self, monkeypatch, tmp_path):
        monkeypatch.setenv(ld._LAZY_TARGET_ENV, str(tmp_path / "lazy"))
        assert ld._lazy_install_target() == tmp_path / "lazy"

    def test_secure_path_rejects_windows_junction(self, monkeypatch, tmp_path):
        target = tmp_path / "junction"
        target.mkdir()
        monkeypatch.setattr(
            Path,
            "is_junction",
            lambda path: path == target,
            raising=False,
        )

        error = ld._validate_secure_absolute_path(
            target, final_kind="directory"
        )

        assert error is not None
        assert "junction" in error

    def test_native_windows_privileged_path_validation_fails_closed(
        self, monkeypatch, tmp_path
    ):
        target = tmp_path / "durable"
        target.mkdir()
        monkeypatch.setattr(
            ld,
            "_native_privileged_path_validation_available",
            lambda: False,
        )

        error = ld._validate_secure_absolute_path(
            target, final_kind="directory"
        )

        assert error is not None
        assert "Windows ACL validation is unavailable" in error


class TestGatingWithTarget:
    """``HERMES_DISABLE_LAZY_INSTALLS=1`` must STOP blocking once a durable
    target is configured — the redirect is the safe path — but the config
    kill switch still wins in every mode."""

    def test_disable_env_blocks_without_target(self, monkeypatch):
        monkeypatch.setenv("HERMES_DISABLE_LAZY_INSTALLS", "1")
        monkeypatch.delenv(ld._LAZY_TARGET_ENV, raising=False)
        # config unreadable → fails open on the config check, but the sealed
        # env var with no target still blocks.
        monkeypatch.setattr(
            "hermes_cli.config.load_config", lambda: {}, raising=False
        )
        assert ld._allow_lazy_installs() is False

    def test_disable_env_allows_with_target(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HERMES_DISABLE_LAZY_INSTALLS", "1")
        monkeypatch.setenv(ld._LAZY_TARGET_ENV, str(tmp_path))
        monkeypatch.setattr(
            "hermes_cli.config.load_config", lambda: {}, raising=False
        )
        assert ld._allow_lazy_installs() is True

    def test_config_killswitch_wins_even_with_target(self, monkeypatch, tmp_path):
        # Explicit opt-out must disable installs even when a target exists.
        monkeypatch.setenv("HERMES_DISABLE_LAZY_INSTALLS", "1")
        monkeypatch.setenv(ld._LAZY_TARGET_ENV, str(tmp_path))
        monkeypatch.setattr(
            "hermes_cli.config.load_config",
            lambda: {"security": {"allow_lazy_installs": False}},
            raising=False,
        )
        assert ld._allow_lazy_installs() is False

    def test_normal_mode_unaffected(self, monkeypatch):
        # No sealed env, no target → default allow (unchanged behaviour).
        monkeypatch.delenv("HERMES_DISABLE_LAZY_INSTALLS", raising=False)
        monkeypatch.delenv(ld._LAZY_TARGET_ENV, raising=False)
        monkeypatch.setattr(
            "hermes_cli.config.load_config", lambda: {}, raising=False
        )
        assert ld._allow_lazy_installs() is True


# ---------------------------------------------------------------------------
# ABI stamp / durable-store rebuild safety
# ---------------------------------------------------------------------------


class TestAbiStamp:
    def test_filesystem_roots_are_classified_as_unsafe(self):
        assert ld._is_filesystem_root(Path(Path.cwd().anchor))

    def test_secure_path_validation_without_posix_uid(self, tmp_path, monkeypatch):
        target = tmp_path / "lazy"
        target.mkdir()
        monkeypatch.delattr(ld.os, "geteuid", raising=False)
        monkeypatch.delattr(ld.os, "fchmod", raising=False)

        assert ld._ensure_target_ready(target) is None
        assert (target / ld._TARGET_STAMP_NAME).is_file()

    def test_creates_dir_and_stamp(self, tmp_path):
        target = tmp_path / "lazy"
        err = ld._ensure_target_ready(target)
        assert err is None
        assert target.is_dir()
        stamp = target / ld._TARGET_STAMP_NAME
        assert stamp.read_text().strip() == ld._python_abi_tag()

    def test_matching_stamp_preserves_contents(self, tmp_path, monkeypatch):
        target = tmp_path / "lazy"
        ld._ensure_target_ready(target)
        stamp = target / ld._TARGET_STAMP_NAME
        # Drop a fake installed package.
        (target / "somepkg").mkdir()
        (target / "somepkg" / "__init__.py").write_text("x = 1\n")
        real_open = ld.os.open

        def reject_stamp_reopen(path, *args, **kwargs):
            if Path(path) == stamp:
                pytest.fail("matching ABI marker must not be truncated or rewritten")
            return real_open(path, *args, **kwargs)

        monkeypatch.setattr(ld.os, "open", reject_stamp_reopen)
        # Re-run with the SAME abi → contents must survive.
        err = ld._ensure_target_ready(target)
        assert err is None
        assert (target / "somepkg" / "__init__.py").exists()

    def test_interrupted_stamp_publication_retries_cleanly(
        self, tmp_path, monkeypatch
    ):
        target = tmp_path / "lazy"
        real_write = ld.os.write
        failed = False

        def fail_first_stamp_write(fd, payload):
            nonlocal failed
            if not failed and payload == ld._python_abi_tag().encode("utf-8"):
                failed = True
                real_write(fd, payload[:1])
                raise OSError("injected stamp write failure")
            return real_write(fd, payload)

        monkeypatch.setattr(ld.os, "write", fail_first_stamp_write)
        err = ld._ensure_target_ready(target)
        assert err is not None
        assert not (target / ld._TARGET_STAMP_NAME).exists()
        assert (target / ld._TARGET_STAMP_PENDING_NAME).exists()

        monkeypatch.setattr(ld.os, "write", real_write)
        assert ld._ensure_target_ready(target) is None
        assert not (target / ld._TARGET_STAMP_PENDING_NAME).exists()
        assert (target / ld._TARGET_STAMP_NAME).read_text(encoding="utf-8") == (
            ld._python_abi_tag()
        )

    def test_interrupted_abi_rewrite_retries_with_existing_old_stamp(
        self, tmp_path
    ):
        target = tmp_path / "lazy"
        assert ld._ensure_target_ready(target) is None
        stamp = target / ld._TARGET_STAMP_NAME
        stamp.write_text("2.7:old-abi-tag", encoding="utf-8")
        pending = target / ld._TARGET_STAMP_PENDING_NAME
        pending.write_text("3.11:partial", encoding="utf-8")
        pending.chmod(0o600)

        assert ld._ensure_target_ready(target) is None

        assert not pending.exists()
        assert stamp.read_text(encoding="utf-8") == ld._python_abi_tag()
        assert ld._active_payload_path(target) != target

    def test_pending_stamp_never_authorizes_deleting_other_data(self, tmp_path):
        target = tmp_path / "shared-data"
        target.mkdir()
        pending = target / ld._TARGET_STAMP_PENDING_NAME
        pending.write_text("partial", encoding="utf-8")
        pending.chmod(0o600)
        sentinel = target / "operator-data"
        sentinel.write_text("preserve\n", encoding="utf-8")

        err = ld._ensure_target_ready(target)

        assert err is not None
        assert "non-empty, uninitialized" in err
        assert pending.read_text(encoding="utf-8") == "partial"
        assert sentinel.read_text(encoding="utf-8") == "preserve\n"

    def test_nonempty_unstamped_target_is_refused_without_changes(self, tmp_path):
        target = tmp_path / "shared-data"
        target.mkdir()
        sentinel = target / "keep.txt"
        sentinel.write_text("operator data\n", encoding="utf-8")

        err = ld._ensure_target_ready(target)

        assert err is not None
        assert "non-empty, uninitialized" in err
        assert sentinel.read_text(encoding="utf-8") == "operator data\n"
        assert not (target / ld._TARGET_STAMP_NAME).exists()

    def test_malformed_stamp_is_refused_without_changes(self, tmp_path):
        target = tmp_path / "shared-data"
        target.mkdir()
        stamp = target / ld._TARGET_STAMP_NAME
        stamp.write_text("not-a-valid-abi-stamp\n", encoding="utf-8")
        sentinel = target / "keep.txt"
        sentinel.write_text("operator data\n", encoding="utf-8")

        err = ld._ensure_target_ready(target)

        assert err is not None
        assert "invalid ABI stamp" in err
        assert sentinel.read_text(encoding="utf-8") == "operator data\n"
        assert stamp.read_text(encoding="utf-8") == "not-a-valid-abi-stamp\n"

    def test_mismatched_stamp_publishes_empty_generation_without_deleting_readers(
        self, tmp_path
    ):
        target = tmp_path / "lazy"
        ld._ensure_target_ready(target)
        (target / "stalepkg").mkdir()
        (target / "stalepkg" / "mod.py").write_text("x = 1\n")
        # Simulate an image rebuild onto a different interpreter ABI.
        (target / ld._TARGET_STAMP_NAME).write_text("2.7:old-abi-tag")
        err = ld._ensure_target_ready(target)
        assert err is None
        assert (target / "stalepkg").exists()
        payload = ld._active_payload_path(target)
        assert payload != target
        assert not [item for item in payload.iterdir() if not item.name.startswith(".")]
        assert (target / ld._TARGET_STAMP_NAME).read_text().strip() == ld._python_abi_tag()

    def test_abi_migration_preserves_generation_with_live_reader(self, tmp_path):
        target = tmp_path / "lazy"
        assert ld._ensure_target_ready(target) is None
        stage = ld._prepare_install_generation(target)
        (stage / "working_backend.py").write_text(
            "WORKING = True\n", encoding="utf-8"
        )
        previous = ld._publish_active_generation(target, stage)
        saved = list(sys.path)
        try:
            ld._activate_target_on_syspath(target)
            (target / ld._TARGET_STAMP_NAME).write_text(
                "2.7:old-abi-tag", encoding="utf-8"
            )

            assert ld._ensure_target_ready(target) is None

            current = ld._active_payload_path(target)
            assert current != previous
            assert previous.is_dir()
            assert (previous / "working_backend.py").is_file()
            assert not [
                item for item in current.iterdir() if not item.name.startswith(".")
            ]
        finally:
            sys.path[:] = saved

    def test_readonly_target_reports_error(self, tmp_path):
        # A path under a non-writable parent should surface a clean error,
        # not raise.
        ro_parent = tmp_path / "ro"
        ro_parent.mkdir()
        os.chmod(ro_parent, 0o500)
        try:
            err = ld._ensure_target_ready(ro_parent / "lazy")
            assert err is not None
            assert "not writable" in err
        finally:
            os.chmod(ro_parent, 0o700)  # let pytest clean up

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="Symlinks require elevated privileges on Windows",
    )
    def test_symlink_target_is_rejected_without_touching_destination(self, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        sentinel = outside / "keep"
        sentinel.write_text("unchanged\n", encoding="utf-8")
        target = tmp_path / "lazy"
        target.symlink_to(outside, target_is_directory=True)

        err = ld._ensure_target_ready(target)

        assert err is not None
        assert "symlink" in err
        assert sentinel.read_text(encoding="utf-8") == "unchanged\n"
        assert not (outside / ld._TARGET_STAMP_NAME).exists()

    def test_failed_abi_stamp_publication_keeps_old_stamp_and_blocks_activation(
        self, tmp_path, monkeypatch
    ):
        target = tmp_path / "lazy"
        target.mkdir()
        stamp = target / ld._TARGET_STAMP_NAME
        stamp.write_text("2.7:stale", encoding="utf-8")
        stale = target / "stale_backend"
        stale.mkdir()
        (stale / "__init__.py").write_text("STALE = True\n", encoding="utf-8")

        monkeypatch.setattr(
            ld,
            "_publish_abi_stamp",
            lambda *_args: (_ for _ in ()).throw(
                OSError("injected ABI stamp publication failure")
            ),
        )
        err = ld._ensure_target_ready(target)

        assert err is not None
        assert "stamp publication failure" in err
        assert stamp.read_text(encoding="utf-8") == "2.7:stale"
        assert stale.exists()

        activated = []
        monkeypatch.setenv(ld._LAZY_TARGET_ENV, str(target))
        monkeypatch.setattr(
            ld, "_activate_target_on_syspath", lambda path: activated.append(path)
        )
        ld.activate_durable_lazy_target()
        assert activated == []


# ---------------------------------------------------------------------------
# sys.path append ordering (the core-wins invariant, unit level)
# ---------------------------------------------------------------------------


class TestSysPathAppend:
    def test_startup_sanitizes_wrong_abi_target(self, tmp_path, monkeypatch):
        target = tmp_path / "lazy"
        target.mkdir()
        stale = target / "stale_backend.py"
        stale.write_text("RAISED = True\n", encoding="utf-8")
        (target / ld._TARGET_STAMP_NAME).write_text(
            "2.7:stale", encoding="utf-8"
        )
        activated = []
        monkeypatch.setenv(ld._LAZY_TARGET_ENV, str(target))
        monkeypatch.setattr(
            ld, "_activate_target_on_syspath", lambda path: activated.append(path)
        )

        ld.activate_durable_lazy_target()

        assert stale.exists()
        assert (target / ld._TARGET_STAMP_NAME).read_text(encoding="utf-8") == (
            ld._python_abi_tag()
        )
        assert ld._active_payload_path(target) != target
        assert activated == [target]

    def test_startup_refuses_unstamped_nonempty_target(
        self, tmp_path, monkeypatch
    ):
        target = tmp_path / "shared-data"
        target.mkdir()
        sentinel = target / "keep.txt"
        sentinel.write_text("operator data\n", encoding="utf-8")
        activated = []
        monkeypatch.setenv(ld._LAZY_TARGET_ENV, str(target))
        monkeypatch.setattr(
            ld, "_activate_target_on_syspath", lambda path: activated.append(path)
        )

        ld.activate_durable_lazy_target()

        assert sentinel.read_text(encoding="utf-8") == "operator data\n"
        assert not (target / ld._TARGET_STAMP_NAME).exists()
        assert activated == []

    def test_startup_preserves_matching_abi_target(self, tmp_path, monkeypatch):
        target = tmp_path / "lazy"
        target.mkdir()
        package = target / "installed_backend.py"
        package.write_text("READY = True\n", encoding="utf-8")
        (target / ld._TARGET_STAMP_NAME).write_text(
            ld._python_abi_tag(), encoding="utf-8"
        )
        activated = []
        monkeypatch.setenv(ld._LAZY_TARGET_ENV, str(target))
        monkeypatch.setattr(
            ld, "_activate_target_on_syspath", lambda path: activated.append(path)
        )

        ld.activate_durable_lazy_target()

        assert package.exists()
        assert activated == [target]

    def test_startup_sanitizes_interrupted_install_before_activation(
        self, tmp_path, monkeypatch
    ):
        target = tmp_path / "lazy"
        assert ld._ensure_target_ready(target) is None
        installing = target / ld._TARGET_INSTALLING_NAME
        installing.write_text("123\n", encoding="ascii")
        installing.chmod(0o600)
        partial = target / "partial_backend.py"
        partial.write_text("BROKEN = True\n", encoding="utf-8")
        activated = []
        monkeypatch.setenv(ld._LAZY_TARGET_ENV, str(target))
        monkeypatch.setattr(
            ld, "_activate_target_on_syspath", lambda path: activated.append(path)
        )

        ld.activate_durable_lazy_target()

        assert not installing.exists()
        assert not partial.exists()
        assert activated == [target]

    def test_legacy_install_marker_never_deletes_generation_store(
        self, tmp_path
    ):
        target = tmp_path / "lazy"
        assert ld._ensure_target_ready(target) is None
        stage = ld._prepare_install_generation(target)
        (stage / "working_backend.py").write_text(
            "WORKING = True\n", encoding="utf-8"
        )
        generation = ld._publish_active_generation(target, stage)
        saved = list(sys.path)
        try:
            ld._activate_target_on_syspath(target)
            installing = target / ld._TARGET_INSTALLING_NAME
            installing.write_text("legacy\n", encoding="ascii")
            installing.chmod(0o600)

            err = ld._ensure_target_ready(target)

            assert err is not None
            assert "legacy install marker beside generation metadata" in err
            assert generation.is_dir()
            assert (generation / "working_backend.py").is_file()
            assert (target / ld._TARGET_ACTIVE_NAME).is_file()
        finally:
            sys.path[:] = saved

    def test_target_appended_not_prepended(self, tmp_path, monkeypatch):
        target = tmp_path / "lazy"
        target.mkdir()
        saved = list(sys.path)
        try:
            ld._activate_target_on_syspath(target)
            assert str(target) in sys.path
            # Must be at/after every pre-existing entry — i.e. core wins.
            idx = sys.path.index(str(target))
            assert idx >= len(saved), (
                "durable target must be appended after all core entries"
            )
        finally:
            sys.path[:] = saved

    def test_activation_idempotent(self, tmp_path, monkeypatch):
        target = tmp_path / "lazy"
        target.mkdir()
        saved = list(sys.path)
        try:
            ld._activate_target_on_syspath(target)
            ld._activate_target_on_syspath(target)
            assert sys.path.count(str(target)) == 1
        finally:
            sys.path[:] = saved

    def test_activation_does_not_execute_pth_files(self, tmp_path):
        target = tmp_path / "lazy"
        target.mkdir()
        pth = target / "untrusted.pth"
        sentinel = "_HERMES_LAZY_PTH_EXECUTED"
        pth.write_text(
            f"import sys; sys.{sentinel} = True\n",
            encoding="utf-8",
        )
        saved = list(sys.path)
        try:
            ld._activate_target_on_syspath(target)
            assert not hasattr(sys, sentinel)
            assert sys.path[-1] == str(target)
        finally:
            sys.path[:] = saved
            if hasattr(sys, sentinel):
                delattr(sys, sentinel)


# ---------------------------------------------------------------------------
# Install path: arg construction (network-free) + a real install (opt-in).
# ---------------------------------------------------------------------------


class TestInstallArgConstruction:
    """Verify the durable-target install builds the right pip/uv command
    WITHOUT hitting the network, by stubbing the subprocess layer. This is
    the CI-safe coverage of the install path; the genuine PyPI install below
    is opt-in only."""

    @pytest.mark.skipif(
        ld._fcntl is None,
        reason="POSIX flock serialization proof",
    )
    def test_durable_install_lock_serializes_callers(self, tmp_path):
        target = tmp_path / "lazy-packages"
        contender_started = threading.Event()
        contender_acquired = threading.Event()

        def contend() -> None:
            contender_started.set()
            with ld._durable_target_install_lock(target):
                contender_acquired.set()

        with ld._durable_target_install_lock(target):
            thread = threading.Thread(target=contend)
            thread.start()
            assert contender_started.wait(timeout=2)
            assert not contender_acquired.wait(timeout=0.2)

        thread.join(timeout=2)
        assert not thread.is_alive()
        assert contender_acquired.is_set()

    def test_windows_lock_retries_until_acquired(self, tmp_path, monkeypatch):
        class FakeMsvcrt:
            LK_NBLCK = 1
            LK_UNLCK = 2

            def __init__(self):
                self.lock_attempts = 0
                self.unlocked = False

            def locking(self, _fd, mode, _length):
                if mode == self.LK_NBLCK:
                    self.lock_attempts += 1
                    if self.lock_attempts < 3:
                        raise OSError(errno.EACCES, "busy")
                elif mode == self.LK_UNLCK:
                    self.unlocked = True

        fake = FakeMsvcrt()
        monkeypatch.setattr(ld, "_fcntl", None)
        monkeypatch.setattr(ld, "_msvcrt", fake)
        monkeypatch.setattr(ld.time, "sleep", lambda _seconds: None)

        with ld._durable_target_install_lock(tmp_path / "lazy"):
            pass

        assert fake.lock_attempts == 3
        assert fake.unlocked

    def test_windows_generation_slots_block_gc_until_reader_exits(
        self, tmp_path, monkeypatch
    ):
        class FakeMsvcrt:
            LK_NBLCK = 1
            LK_UNLCK = 2

            def __init__(self):
                self.locked = set()

            def locking(self, fd, mode, length):
                start = os.lseek(fd, 0, os.SEEK_CUR)
                slots = set(range(start, start + length))
                if mode == self.LK_NBLCK:
                    if self.locked & slots:
                        raise OSError(errno.EACCES, "busy")
                    self.locked.update(slots)
                elif mode == self.LK_UNLCK:
                    self.locked.difference_update(slots)

        target = tmp_path / "lazy"
        assert ld._ensure_target_ready(target) is None
        stage = ld._prepare_install_generation(target)
        generation = ld._publish_active_generation(target, stage)
        fake = FakeMsvcrt()
        monkeypatch.setattr(ld, "_fcntl", None)
        monkeypatch.setattr(ld, "_msvcrt", fake)

        ld._acquire_generation_lease(generation)
        key = generation.resolve(strict=False)
        reader_fd, slot = ld._GENERATION_LEASES.pop(key)
        assert slot is not None
        gc_fd = os.open(generation / ld._GENERATION_LEASE_NAME, os.O_RDWR)
        try:
            assert not ld._try_exclusive_generation_lease(gc_fd)
            os.lseek(reader_fd, slot, os.SEEK_SET)
            fake.locking(reader_fd, fake.LK_UNLCK, 1)
            os.close(reader_fd)
            assert ld._try_exclusive_generation_lease(gc_fd)
            ld._unlock_exclusive_generation_lease(gc_fd)
        finally:
            os.close(gc_fd)

    def test_windows_emulated_generation_publish_and_activation(
        self, tmp_path, monkeypatch
    ):
        class FakeMsvcrt:
            LK_NBLCK = 1
            LK_UNLCK = 2

            def __init__(self):
                self.locked = set()

            def locking(self, fd, mode, length):
                start = os.lseek(fd, 0, os.SEEK_CUR)
                slots = set(range(start, start + length))
                if mode == self.LK_NBLCK:
                    if self.locked & slots:
                        raise OSError(errno.EACCES, "busy")
                    self.locked.update(slots)
                elif mode == self.LK_UNLCK:
                    self.locked.difference_update(slots)

        fake = FakeMsvcrt()
        monkeypatch.delattr(ld.os, "geteuid", raising=False)
        monkeypatch.delattr(ld.os, "fchmod", raising=False)
        monkeypatch.setattr(ld, "_fcntl", None)
        monkeypatch.setattr(ld, "_msvcrt", fake)
        target = tmp_path / "lazy"
        saved = list(sys.path)
        try:
            assert ld._ensure_target_ready(target) is None
            stage = ld._prepare_install_generation(target)
            (stage / "windows_backend.py").write_text(
                "READY = True\n", encoding="utf-8"
            )
            generation = ld._publish_active_generation(target, stage)

            assert ld._active_payload_path(target) == generation
            ld._activate_target_on_syspath(target)
            assert sys.path[-1] == str(generation)
            fd, slot = ld._GENERATION_LEASES.pop(
                generation.resolve(strict=False)
            )
            assert slot is not None
            os.lseek(fd, slot, os.SEEK_SET)
            fake.locking(fd, fake.LK_UNLCK, 1)
            os.close(fd)
        finally:
            sys.path[:] = saved

    def test_windows_gc_closes_exclusive_lease_before_deleting(
        self, tmp_path, monkeypatch
    ):
        class FakeMsvcrt:
            LK_NBLCK = 1
            LK_UNLCK = 2

            def __init__(self):
                self.locked: dict[int, set[int]] = {}
                self.exclusive_fd: int | None = None

            def locking(self, fd, mode, length):
                start = os.lseek(fd, 0, os.SEEK_CUR)
                slots = set(range(start, start + length))
                held = self.locked.setdefault(fd, set())
                if mode == self.LK_NBLCK:
                    if held & slots:
                        raise OSError(errno.EACCES, "busy")
                    held.update(slots)
                    if length == ld._WINDOWS_LEASE_SLOTS:
                        self.exclusive_fd = fd
                elif mode == self.LK_UNLCK:
                    held.difference_update(slots)

        target = tmp_path / "lazy"
        assert ld._ensure_target_ready(target) is None
        first_stage = ld._prepare_install_generation(target)
        first = ld._publish_active_generation(target, first_stage)
        second_stage = ld._prepare_install_generation(target)
        second = ld._publish_active_generation(target, second_stage)
        fake = FakeMsvcrt()
        closed: set[int] = set()
        real_close = ld.os.close
        real_rmtree = ld.shutil.rmtree

        def record_close(fd):
            closed.add(fd)
            real_close(fd)

        def windows_rmtree(path, *args, **kwargs):
            if Path(path) == first:
                assert fake.exclusive_fd in closed
            return real_rmtree(path, *args, **kwargs)

        monkeypatch.setattr(ld, "_fcntl", None)
        monkeypatch.setattr(ld, "_msvcrt", fake)
        monkeypatch.setattr(ld.os, "close", record_close)
        monkeypatch.setattr(ld.shutil, "rmtree", windows_rmtree)

        with ld._durable_target_install_lock(target):
            ld._prune_unreferenced_generations(target)

        assert not first.exists()
        assert second.exists()

    def test_lock_descriptor_closes_when_unlock_fails(
        self, tmp_path, monkeypatch
    ):
        class FailingUnlock:
            LOCK_EX = 1
            LOCK_UN = 2

            @staticmethod
            def flock(_fd, operation):
                if operation == FailingUnlock.LOCK_UN:
                    raise OSError("injected unlock failure")

        closed = []
        real_close = ld.os.close

        def record_close(fd):
            closed.append(fd)
            real_close(fd)

        monkeypatch.setattr(ld, "_fcntl", FailingUnlock)
        monkeypatch.setattr(ld, "_msvcrt", None)
        monkeypatch.setattr(ld.os, "close", record_close)

        with pytest.raises(OSError, match="unlock failure"):
            with ld._durable_target_install_lock(tmp_path / "lazy"):
                pass

        assert len(closed) == 1

    def test_retired_target_refuses_recreation(self, tmp_path):
        target = tmp_path / "lazy"
        with ld._durable_target_install_lock(target):
            pass
        retired = ld._target_retired_path(target)
        retired.write_text("retired\n", encoding="ascii")
        retired.chmod(0o600)

        with pytest.raises(RuntimeError, match="has been retired"):
            with ld._durable_target_install_lock(target):
                raise AssertionError("retired target unexpectedly acquired")

    @pytest.mark.skipif(
        ld._fcntl is None,
        reason="POSIX waiter and retirement serialization proof",
    )
    def test_waiting_installer_cannot_resurrect_retired_target(self, tmp_path):
        target = tmp_path / "lazy"
        waiter_started = threading.Event()
        waiter_errors = []

        def wait_for_store() -> None:
            waiter_started.set()
            try:
                with ld._durable_target_install_lock(target):
                    raise AssertionError("retired target unexpectedly acquired")
            except RuntimeError as exc:
                waiter_errors.append(str(exc))

        with ld._durable_target_install_lock(target):
            lock_inode = ld._target_lock_path(target).stat().st_ino
            waiter = threading.Thread(target=wait_for_store)
            waiter.start()
            assert waiter_started.wait(timeout=2)
            retired = ld._target_retired_path(target)
            retired.write_text("retired\n", encoding="ascii")
            retired.chmod(0o600)
            ld.shutil.rmtree(target)

        waiter.join(timeout=2)
        assert not waiter.is_alive()
        assert waiter_errors == [
            f"durable install target has been retired: {target}"
        ]
        assert not target.exists()
        assert ld._target_lock_path(target).stat().st_ino == lock_inode

    def test_core_constraints_exclude_durable_target_distributions(
        self, tmp_path
    ):
        target = tmp_path / "lazy-packages"
        target.mkdir()
        metadata = target / "target_only-1.0.dist-info"
        metadata.mkdir()
        (metadata / "METADATA").write_text(
            "Metadata-Version: 2.1\nName: target-only\nVersion: 1.0\n",
            encoding="utf-8",
        )
        saved = list(sys.path)
        constraints = None
        try:
            sys.path.append(str(target))
            constraints = ld._core_constraints_file(target)
            assert constraints is not None
            assert "target-only==" not in constraints.read_text(
                encoding="utf-8"
            ).lower()
        finally:
            sys.path[:] = saved
            if constraints is not None:
                constraints.unlink(missing_ok=True)

    @pytest.mark.parametrize(
        "distributions",
        [
            [(None, "1.0")],
            [("demo_pkg", "1.0"), ("demo-pkg", "1.0")],
            [("demo_pkg", "1.0"), ("demo-pkg", "2.0")],
        ],
    )
    def test_core_constraints_reject_incomplete_or_duplicate_metadata(
        self, monkeypatch, distributions
    ):
        import importlib.metadata

        class Distribution:
            def __init__(self, name, version):
                self.metadata = {"Name": name} if name is not None else {}
                self.version = version

        monkeypatch.setattr(
            importlib.metadata,
            "distributions",
            lambda **_kwargs: [
                Distribution(name, version)
                for name, version in distributions
            ],
        )

        assert ld._core_constraints_file() is None

    def test_staged_distribution_cleanup_removes_old_version_files(
        self, tmp_path
    ):
        stage = tmp_path / "stage"
        package = stage / "somepkg"
        package.mkdir(parents=True)
        module = package / "__init__.py"
        module.write_text("VERSION = '1.0.0'\n", encoding="utf-8")
        _write_dist_info(stage, version="1.0.0")
        metadata = stage / "somepkg-1.0.0.dist-info"
        (metadata / "RECORD").write_text(
            "somepkg/__init__.py,,\n"
            "somepkg-1.0.0.dist-info/METADATA,,\n"
            "somepkg-1.0.0.dist-info/RECORD,,\n",
            encoding="utf-8",
        )

        ld._remove_staged_distributions(stage, ("somepkg==1.2.3",))

        assert not package.exists()
        assert not metadata.exists()

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="Symlinks require elevated privileges on Windows",
    )
    def test_staged_distribution_cleanup_unlinks_recorded_symlink(
        self, tmp_path
    ):
        stage = tmp_path / "stage"
        stage.mkdir()
        retained = stage / "retained.py"
        retained.write_text("SAFE = True\n", encoding="utf-8")
        link = stage / "recorded-link.py"
        link.symlink_to(retained)
        _write_dist_info(stage)
        metadata = stage / "somepkg-1.2.3.dist-info"
        with (metadata / "RECORD").open("a", encoding="utf-8") as handle:
            handle.write("recorded-link.py,,\n")

        ld._remove_staged_distributions(stage, ("somepkg==1.2.3",))

        assert not link.exists()
        assert retained.read_text(encoding="utf-8") == "SAFE = True\n"

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="Symlinks require elevated privileges on Windows",
    )
    def test_staged_validation_rejects_recorded_symlink(self, tmp_path):
        target = tmp_path / "target.py"
        target.write_text("SAFE = True\n", encoding="utf-8")
        link = tmp_path / "recorded-link.py"
        link.symlink_to(target)
        _write_dist_info(tmp_path)
        metadata = tmp_path / "somepkg-1.2.3.dist-info"
        with (metadata / "RECORD").open("a", encoding="utf-8") as handle:
            handle.write("recorded-link.py,,\n")

        with pytest.raises(RuntimeError, match="unsafe recorded file"):
            ld._validate_staged_distribution_files(tmp_path)

    def test_staged_validation_and_cleanup_reject_recorded_junction(
        self, tmp_path, monkeypatch
    ):
        recorded = tmp_path / "recorded"
        recorded.mkdir()
        _write_dist_info(tmp_path)
        metadata = tmp_path / "somepkg-1.2.3.dist-info"
        with (metadata / "RECORD").open("a", encoding="utf-8") as handle:
            handle.write("recorded,,\n")
        monkeypatch.setattr(
            Path,
            "is_junction",
            lambda path: path == recorded,
            raising=False,
        )

        with pytest.raises(RuntimeError, match="unsafe recorded file"):
            ld._validate_staged_distribution_files(tmp_path)
        with pytest.raises(RuntimeError, match="unsafe reparse point"):
            ld._remove_staged_distributions(
                tmp_path, ("somepkg==1.2.3",)
            )

    def test_payload_copy_rejects_nested_junction(
        self, tmp_path, monkeypatch
    ):
        source = tmp_path / "source"
        nested = source / "package" / "junction"
        nested.mkdir(parents=True)
        destination = tmp_path / "destination"
        destination.mkdir()
        monkeypatch.setattr(
            Path,
            "is_junction",
            lambda path: path == nested,
            raising=False,
        )

        with pytest.raises(RuntimeError, match="reparse point"):
            ld._copy_payload(source, destination)
        assert not any(destination.iterdir())

    @pytest.mark.parametrize(
        "relative",
        ["../outside", "D:outside", "\\outside", "nested\\outside"],
    )
    def test_staged_record_paths_reject_cross_platform_escapes(
        self, tmp_path, relative
    ):
        with pytest.raises(RuntimeError, match="unsafe staged"):
            ld._staged_record_path(tmp_path, relative)

    def test_staged_validation_rejects_duplicate_metadata(
        self, tmp_path
    ):
        _write_dist_info(tmp_path, version="1.2.3")
        _write_dist_info(tmp_path, version="1.2.4")

        assert not ld._specs_satisfied_in_path(
            ("somepkg>=1.2",), tmp_path
        )

    def test_staged_validation_rejects_duplicate_transitive_metadata(
        self, tmp_path
    ):
        _write_dist_info(tmp_path, name="somepkg", version="1.2.3")
        _write_dist_info(tmp_path, name="dep_pkg", version="4.5.6")
        _write_dist_info(tmp_path, name="dep-pkg", version="4.5.6")

        with pytest.raises(RuntimeError, match="metadata is duplicated"):
            ld._validate_staged_distribution_files(tmp_path)

    def test_ensure_passes_complete_feature_specs_to_staged_validation(
        self, monkeypatch
    ):
        feature = "test-complete-specs"
        complete = ("somepkg==1.2.3", "otherpkg==4.5.6")
        missing_calls = 0
        captured = {}
        monkeypatch.setitem(ld.LAZY_DEPS, feature, complete)

        def feature_missing(_feature):
            nonlocal missing_calls
            missing_calls += 1
            return ("otherpkg==4.5.6",) if missing_calls == 1 else ()

        def install(specs, *, required_specs=None, timeout=300):
            captured.update(
                specs=specs,
                required_specs=required_specs,
                timeout=timeout,
            )
            return ld._InstallResult(True, "ok", "")

        monkeypatch.setattr(ld, "feature_missing", feature_missing)
        monkeypatch.setattr(ld, "_unsupported_feature_reason", lambda _feature: None)
        monkeypatch.setattr(ld, "_allow_lazy_installs", lambda: True)
        monkeypatch.setattr(ld, "_venv_pip_install", install)

        ld.ensure(feature, prompt=False)

        assert captured["specs"] == ("otherpkg==4.5.6",)
        assert captured["required_specs"] == complete

    def test_waiting_installer_rechecks_satisfied_specs(
        self, tmp_path, monkeypatch
    ):
        target = tmp_path / "lazy-packages"
        monkeypatch.setenv(ld._LAZY_TARGET_ENV, str(target))
        monkeypatch.setattr(ld, "_is_satisfied", lambda _spec: True)
        monkeypatch.setattr(
            ld,
            "_venv_pip_install_locked",
            lambda *_args, **_kwargs: pytest.fail(
                "satisfied specs must not be reinstalled after waiting"
            ),
        )
        activated = []
        monkeypatch.setattr(
            ld, "_activate_target_on_syspath", lambda path: activated.append(path)
        )

        result = ld._venv_pip_install(("somepkg==1.2.3",))

        assert result.success
        assert activated == [target]

    def test_failed_install_preserves_published_packages(self, tmp_path, monkeypatch):
        target = tmp_path / "lazy-packages"
        monkeypatch.setenv(ld._LAZY_TARGET_ENV, str(target))
        monkeypatch.setattr(ld, "_is_satisfied", lambda _spec: False)
        assert ld._ensure_target_ready(target) is None
        existing = target / "working_backend.py"
        existing.write_text("WORKING = True\n", encoding="utf-8")
        saved = list(sys.path)

        def fail_after_partial_write(
            _specs, *, target, timeout, constraint_excludes
        ):
            del timeout
            assert constraint_excludes
            assert target is not None
            (target / "partial-package.py").write_text(
                "BROKEN = True\n", encoding="utf-8"
            )
            assert str(target) not in sys.path
            return ld._InstallResult(False, "", "injected install failure")

        monkeypatch.setattr(
            ld, "_venv_pip_install_locked", fail_after_partial_write
        )
        try:
            result = ld._venv_pip_install(("somepkg==1.2.3",))

            assert not result.success
            assert existing.read_text(encoding="utf-8") == "WORKING = True\n"
            assert ld._active_payload_path(target) == target
            assert not list(tmp_path.glob(f".{target.name}.install-*"))
        finally:
            sys.path[:] = saved

    def test_staged_version_mismatch_is_not_published(
        self, tmp_path, monkeypatch
    ):
        target = tmp_path / "lazy-packages"
        monkeypatch.setenv(ld._LAZY_TARGET_ENV, str(target))
        monkeypatch.setattr(ld, "_is_satisfied", lambda _spec: False)
        assert ld._ensure_target_ready(target) is None

        def install_stale_version(
            _specs, *, target, timeout, constraint_excludes
        ):
            del timeout, constraint_excludes
            _write_dist_info(target, version="1.0.0")
            return ld._InstallResult(True, "ok", "")

        monkeypatch.setattr(
            ld, "_venv_pip_install_locked", install_stale_version
        )

        result = ld._venv_pip_install(("somepkg==1.2.3",))

        assert not result.success
        assert "do not satisfy" in result.stderr
        assert ld._active_payload_path(target) == target
        generations = target / ld._TARGET_GENERATIONS_NAME
        assert not generations.exists() or not list(generations.iterdir())

    def test_success_atomically_publishes_complete_generation(
        self, tmp_path, monkeypatch
    ):
        target = tmp_path / "lazy-packages"
        monkeypatch.setenv(ld._LAZY_TARGET_ENV, str(target))
        monkeypatch.setattr(ld, "_is_satisfied", lambda _spec: False)
        assert ld._ensure_target_ready(target) is None
        (target / "working_backend.py").write_text(
            "WORKING = True\n", encoding="utf-8"
        )
        saved = list(sys.path)

        def publish_new_package(
            _specs, *, target, timeout, constraint_excludes
        ):
            del timeout
            assert constraint_excludes
            (target / "new_backend.py").write_text(
                "READY = True\n", encoding="utf-8"
            )
            _write_dist_info(target)
            assert str(target) not in sys.path
            return ld._InstallResult(True, "ok", "")

        monkeypatch.setattr(
            ld, "_venv_pip_install_locked", publish_new_package
        )
        try:
            result = ld._venv_pip_install(("somepkg==1.2.3",))

            assert result.success
            payload = ld._active_payload_path(target)
            assert payload != target
            assert payload.parent == target / ld._TARGET_GENERATIONS_NAME
            assert (payload / "working_backend.py").is_file()
            assert (payload / "new_backend.py").is_file()
            assert sys.path[-1] == str(payload)
        finally:
            sys.path[:] = saved

    def test_live_process_generation_count_is_hard_bounded(
        self, tmp_path, monkeypatch
    ):
        target = tmp_path / "lazy-packages"
        monkeypatch.setenv(ld._LAZY_TARGET_ENV, str(target))
        monkeypatch.setattr(ld, "_is_satisfied", lambda _spec: False)
        installs = 0
        saved = list(sys.path)

        def publish_numbered_package(
            _specs, *, target, timeout, constraint_excludes
        ):
            nonlocal installs
            del timeout, constraint_excludes
            installs += 1
            (target / f"backend_{installs}.py").write_text(
                f"NUMBER = {installs}\n", encoding="utf-8"
            )
            _write_dist_info(target)
            return ld._InstallResult(True, "ok", "")

        monkeypatch.setattr(
            ld, "_venv_pip_install_locked", publish_numbered_package
        )
        try:
            for _ in range(ld._MAX_GENERATIONS):
                assert ld._venv_pip_install(("somepkg==1.2.3",)).success
            blocked = ld._venv_pip_install(("somepkg==1.2.3",))

            assert not blocked.success
            assert "restart the gateway" in blocked.stderr
            assert installs == ld._MAX_GENERATIONS
            assert ld._generation_count(target) == ld._MAX_GENERATIONS
        finally:
            sys.path[:] = saved

    @pytest.mark.skipif(
        ld._fcntl is None,
        reason="POSIX generation lease lifecycle proof",
    )
    def test_generation_gc_preserves_leased_then_removes_after_exit(
        self, tmp_path
    ):
        target = tmp_path / "lazy-packages"
        saved = list(sys.path)
        try:
            assert ld._ensure_target_ready(target) is None
            first_stage = ld._prepare_install_generation(target)
            (first_stage / "first.py").write_text(
                "FIRST = True\n", encoding="utf-8"
            )
            first = ld._publish_active_generation(target, first_stage)
            ld._activate_target_on_syspath(target)

            second_stage = ld._prepare_install_generation(target)
            (second_stage / "second.py").write_text(
                "SECOND = True\n", encoding="utf-8"
            )
            second = ld._publish_active_generation(target, second_stage)
            ld._activate_target_on_syspath(target)

            ld._prune_unreferenced_generations(target)
            assert first.is_dir()
            assert second.is_dir()

            first_key = first.resolve(strict=False)
            first_fd, first_slot = ld._GENERATION_LEASES.pop(first_key)
            assert first_slot is None
            ld._fcntl.flock(first_fd, ld._fcntl.LOCK_UN)
            os.close(first_fd)
            ld._prune_unreferenced_generations(target)

            assert not first.exists()
            assert second.is_dir()
            assert ld._active_payload_path(target) == second
        finally:
            sys.path[:] = saved

    def test_pointer_publication_failure_keeps_previous_generation_active(
        self, tmp_path, monkeypatch
    ):
        target = tmp_path / "lazy-packages"
        monkeypatch.setenv(ld._LAZY_TARGET_ENV, str(target))
        monkeypatch.setattr(ld, "_is_satisfied", lambda _spec: False)
        assert ld._ensure_target_ready(target) is None
        existing = target / "working_backend.py"
        existing.write_text("WORKING = True\n", encoding="utf-8")
        saved = list(sys.path)

        def complete_stage(_specs, *, target, timeout, constraint_excludes):
            del timeout, constraint_excludes
            (target / "new_backend.py").write_text(
                "READY = True\n", encoding="utf-8"
            )
            _write_dist_info(target)
            return ld._InstallResult(True, "ok", "")

        real_replace = ld.os.replace

        def fail_pointer_replace(source, destination):
            if Path(destination).name == ld._TARGET_ACTIVE_NAME:
                raise OSError("injected pointer publication failure")
            return real_replace(source, destination)

        monkeypatch.setattr(ld, "_venv_pip_install_locked", complete_stage)
        monkeypatch.setattr(ld.os, "replace", fail_pointer_replace)
        try:
            result = ld._venv_pip_install(("somepkg==1.2.3",))

            assert not result.success
            assert "pointer publication failure" in result.stderr
            assert ld._active_payload_path(target) == target
            assert existing.read_text(encoding="utf-8") == "WORKING = True\n"
            assert str(target) in sys.path
            generations = target / ld._TARGET_GENERATIONS_NAME
            assert not generations.exists() or not list(generations.iterdir())
        finally:
            sys.path[:] = saved

    def test_target_and_constraint_args_passed(self, tmp_path, monkeypatch):
        target = tmp_path / "lazy-packages"
        monkeypatch.setenv(ld._LAZY_TARGET_ENV, str(target))
        # No uv on PATH → force the pip tier so we assert one known command.
        monkeypatch.setattr(ld.shutil, "which", lambda _: None)

        captured = {}

        def fake_run(cmd, *a, **k):
            # The pip --version probe must look healthy so we reach install.
            if "--version" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "pip 24.0", "")
            captured["cmd"] = cmd
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        monkeypatch.setattr(ld.subprocess, "run", fake_run)
        monkeypatch.setattr(ld, "_specs_satisfied_in_path", lambda *_args: True)
        # Avoid mutating the real interpreter's sys.path on success.
        monkeypatch.setattr(ld, "_activate_target_on_syspath", lambda _t: None)

        result = ld._venv_pip_install(("somepkg==1.2.3",))
        assert result.success
        cmd = captured["cmd"]
        # --target points at an unpublished sibling staging generation.
        assert "--target" in cmd
        install_target = Path(cmd[cmd.index("--target") + 1])
        assert install_target.parent == target.parent
        assert install_target.name.startswith(f".{target.name}.install-")
        assert ld._active_payload_path(target).parent == (
            target / ld._TARGET_GENERATIONS_NAME
        )
        # ...a --constraint file pins shared deps to core...
        assert "--constraint" in cmd
        assert "--upgrade" in cmd
        # ...and the spec is last.
        assert cmd[-1] == "somepkg==1.2.3"

    def test_no_target_args_in_venv_scoped_mode(self, monkeypatch):
        # Env unset → plain venv-scoped install, no --target / --constraint.
        monkeypatch.delenv(ld._LAZY_TARGET_ENV, raising=False)
        monkeypatch.setattr(ld.shutil, "which", lambda _: None)
        captured = {}

        def fake_run(cmd, *a, **k):
            if "--version" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "pip 24.0", "")
            captured["cmd"] = cmd
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        monkeypatch.setattr(ld.subprocess, "run", fake_run)
        result = ld._venv_pip_install(("somepkg==1.2.3",))
        assert result.success
        assert "--target" not in captured["cmd"]
        assert "--constraint" not in captured["cmd"]

    def test_configured_absolute_uv_is_used_when_path_has_no_uv(
        self, tmp_path, monkeypatch
    ):
        target = tmp_path / "lazy-packages"
        uv = tmp_path / "trusted-uv"
        uv.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        uv.chmod(0o700)
        monkeypatch.setenv(ld._LAZY_TARGET_ENV, str(target))
        monkeypatch.setenv(ld._LAZY_UV_ENV, str(uv))
        monkeypatch.setattr(ld.shutil, "which", lambda _: None)
        captured = {}

        def fake_run(cmd, *args, **kwargs):
            captured["cmd"] = cmd
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        monkeypatch.setattr(ld.subprocess, "run", fake_run)
        monkeypatch.setattr(ld, "_specs_satisfied_in_path", lambda *_args: True)
        monkeypatch.setattr(ld, "_activate_target_on_syspath", lambda _target: None)

        result = ld._venv_pip_install(("somepkg==1.2.3",))
        assert result.success
        assert captured["cmd"][0] == str(uv)
        assert "--target" in captured["cmd"]

    def test_invalid_configured_uv_fails_closed_without_pip_fallback(
        self, tmp_path, monkeypatch
    ):
        target = tmp_path / "lazy-packages"
        monkeypatch.setenv(ld._LAZY_TARGET_ENV, str(target))
        monkeypatch.setenv(ld._LAZY_UV_ENV, "relative-uv")
        monkeypatch.setattr(ld, "_is_satisfied", lambda _spec: False)
        commands = []
        monkeypatch.setattr(
            ld.subprocess,
            "run",
            lambda command, **_kwargs: commands.append(command),
        )

        result = ld._venv_pip_install(("somepkg==1.2.3",))

        assert not result.success
        assert "installer is unavailable or unsafe" in result.stderr
        assert commands == []

    def test_missing_core_constraints_fails_closed(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(ld, "_core_constraints_file", lambda *_args: None)
        commands = []
        monkeypatch.setattr(
            ld.subprocess,
            "run",
            lambda command, **_kwargs: commands.append(command),
        )

        result = ld._venv_pip_install_locked(
            ("somepkg==1.2.3",),
            target=tmp_path,
            timeout=30,
        )

        assert not result.success
        assert "sealed-core dependency constraints" in result.stderr
        assert commands == []

    def test_real_uv_installs_local_wheel_into_staging(
        self, tmp_path, monkeypatch
    ):
        uv = Path("/root/.local/uv-runner/bin/uv")
        if not uv.is_file():
            discovered = shutil.which("uv")
            if discovered is None:
                pytest.fail("uv is required for the default local-wheel gate")
            # NOTE(merge): _validate_secure_absolute_path (correctly) refuses
            # symlinked or group-writable components. Homebrew's uv lives at
            # /opt/homebrew/bin/uv -> ../Cellar/... where Cellar is group-
            # writable, so the discovered path can never pass on macOS. Copy
            # the binary into a private, owner-only path so the test exercises
            # the real install flow without weakening the validator.
            private_uv = Path(os.path.realpath(tmp_path)) / "uv-trusted"
            shutil.copy2(Path(discovered).resolve(strict=True), private_uv)
            private_uv.chmod(0o755)
            uv = private_uv
        wheel = tmp_path / "oc_lazy_fixture-1.2.3-py3-none-any.whl"
        dist_info = "oc_lazy_fixture-1.2.3.dist-info"
        files = {
            "oc_lazy_fixture/__init__.py": b"VERSION = '1.2.3'\n",
            f"{dist_info}/METADATA": (
                b"Metadata-Version: 2.1\n"
                b"Name: oc-lazy-fixture\n"
                b"Version: 1.2.3\n"
            ),
            f"{dist_info}/WHEEL": (
                b"Wheel-Version: 1.0\n"
                b"Generator: hermes-test\n"
                b"Root-Is-Purelib: true\n"
                b"Tag: py3-none-any\n"
            ),
        }
        record = "".join(f"{name},,\n" for name in files)
        record += f"{dist_info}/RECORD,,\n"
        with zipfile.ZipFile(wheel, "w") as archive:
            for name, content in files.items():
                archive.writestr(name, content)
            archive.writestr(f"{dist_info}/RECORD", record)
        target = tmp_path / "lazy-packages"
        saved = list(sys.path)
        monkeypatch.setenv(ld._LAZY_UV_ENV, str(uv))
        monkeypatch.setenv(ld._LAZY_TARGET_ENV, str(target))
        monkeypatch.setenv("UV_OFFLINE", "1")
        monkeypatch.setenv("UV_NO_INDEX", "1")
        monkeypatch.setenv("UV_FIND_LINKS", str(tmp_path))
        try:
            exact_stage = tmp_path / "exact-wheel-stage"
            exact_stage.mkdir()
            exact_result = ld._venv_pip_install_locked(
                (str(wheel),),
                target=exact_stage,
                timeout=60,
                constraint_excludes=(exact_stage,),
            )
            assert exact_result.success, exact_result.stderr
            exact_import = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    (
                        "import pathlib, sys\n"
                        "root = pathlib.Path(sys.argv[1]).resolve()\n"
                        "sys.path.insert(0, str(root))\n"
                        "import oc_lazy_fixture\n"
                        "source = pathlib.Path(oc_lazy_fixture.__file__).resolve()\n"
                        "assert source.is_relative_to(root)\n"
                        "assert oc_lazy_fixture.VERSION == '1.2.3'\n"
                    ),
                    str(exact_stage),
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            assert exact_import.returncode == 0, exact_import.stderr

            result = ld._venv_pip_install(
                ("oc-lazy-fixture==1.2.3",), timeout=60
            )

            assert result.success, result.stderr
            payload = ld._active_payload_path(target)
            assert payload.parent == target / ld._TARGET_GENERATIONS_NAME
            assert (payload / "oc_lazy_fixture" / "__init__.py").is_file()
            assert sys.path[-1] == str(payload)
            ld._validate_staged_distribution_files(payload)
            published_import = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    (
                        "import pathlib, sys\n"
                        "root = pathlib.Path(sys.argv[1]).resolve()\n"
                        "sys.path.insert(0, str(root))\n"
                        "import oc_lazy_fixture\n"
                        "source = pathlib.Path(oc_lazy_fixture.__file__).resolve()\n"
                        "assert source.is_relative_to(root)\n"
                        "assert oc_lazy_fixture.VERSION == '1.2.3'\n"
                    ),
                    str(payload),
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            assert published_import.returncode == 0, published_import.stderr
        finally:
            sys.path[:] = saved

    @pytest.mark.parametrize(
        "unsafe_kind",
        [
            pytest.param(
                "symlink",
                marks=pytest.mark.skipif(
                    sys.platform == "win32",
                    reason="Symlinks require elevated privileges on Windows",
                ),
            ),
            pytest.param(
                "writable-parent",
                marks=pytest.mark.skipif(
                    sys.platform == "win32",
                    reason="POSIX mode bits do not model Windows ACLs",
                ),
            ),
        ],
    )
    def test_configured_uv_rejects_replaceable_paths(
        self, tmp_path, monkeypatch, unsafe_kind
    ):
        trusted = tmp_path / "trusted-uv"
        trusted.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        trusted.chmod(0o700)
        if unsafe_kind == "symlink":
            configured = tmp_path / "uv-link"
            configured.symlink_to(trusted)
        else:
            writable = tmp_path / "writable"
            writable.mkdir()
            writable.chmod(0o777)
            configured = writable / "uv"
            configured.write_bytes(trusted.read_bytes())
            configured.chmod(0o700)
        monkeypatch.setenv(ld._LAZY_UV_ENV, str(configured))

        try:
            assert ld._lazy_uv_bin() is None
        finally:
            if unsafe_kind == "writable-parent":
                configured.parent.chmod(0o700)

    def test_durable_target_never_runs_ensurepip_without_an_installer(
        self, tmp_path, monkeypatch
    ):
        target = tmp_path / "lazy-packages"
        monkeypatch.setenv(ld._LAZY_TARGET_ENV, str(target))
        monkeypatch.delenv(ld._LAZY_UV_ENV, raising=False)
        monkeypatch.setattr(ld.shutil, "which", lambda _: None)
        commands = []

        def fake_run(cmd, *args, **kwargs):
            commands.append(cmd)
            if cmd[-1] == "--version":
                return subprocess.CompletedProcess(cmd, 1, "", "pip unavailable")
            raise AssertionError(f"unexpected mutation command: {cmd}")

        monkeypatch.setattr(ld.subprocess, "run", fake_run)
        result = ld._venv_pip_install(("somepkg==1.2.3",))

        assert not result.success
        assert "refusing ensurepip" in result.stderr
        assert commands == [[sys.executable, "-m", "pip", "--version"]]


@pytest.mark.skipif(
    os.environ.get("HERMES_RUN_NETWORK_TESTS") != "1",
    reason="opt-in real-install test (set HERMES_RUN_NETWORK_TESTS=1); CI runs "
    "the network-free arg-construction + synthetic-shadow tests instead",
)
class TestRealInstallCoreWins:
    """Genuine PyPI install into a durable target (opt-in). Proves the wire
    end to end: the package lands in the target, not the core venv, and is
    importable via the appended sys.path entry. Skipped by default so the
    unit-test shard never depends on PyPI reachability/egress."""

    def test_install_lands_in_target_and_imports(self, tmp_path, monkeypatch):
        target = tmp_path / "lazy-packages"
        monkeypatch.setenv(ld._LAZY_TARGET_ENV, str(target))
        # 'isodate' is tiny, pure-python, and not shipped in the core venv,
        # so a successful import must resolve to the durable target.
        result = ld._venv_pip_install(("isodate==0.7.2",))
        assert result.success, f"install failed: {result.stderr}"
        # Landed in the durable target, not the core venv.
        payload = ld._active_payload_path(target)
        installed = list(payload.glob("isodate*"))
        assert installed, f"isodate not found under target {payload}: {list(payload.iterdir())}"
        # Importable now that the target is on sys.path.
        import importlib
        importlib.invalidate_caches()
        mod = importlib.import_module("isodate")
        assert mod.__file__ is not None
        assert Path(mod.__file__).is_relative_to(target)


class TestCoreNeverShadowed:
    """The headline invariant — a package in the durable store can never
    shadow a core module — proved WITHOUT a network install by synthesizing
    a shadow copy of a core package directly on disk in the target. This is
    deterministic (no PyPI) and a stronger check: we control exactly what
    the shadow contains, so a sentinel attribute proves which copy won.
    """

    def test_synthetic_shadow_does_not_win(self, tmp_path, monkeypatch):
        # 'packaging' is always present in the venv (transitive of the build
        # toolchain). Resolve the core copy's location first.
        import importlib.util
        core_spec = importlib.util.find_spec("packaging")
        assert core_spec is not None and core_spec.origin
        core_path = Path(core_spec.origin).parent

        # Plant a fake 'packaging' in the durable target with a sentinel that
        # the real core copy does NOT have.
        target = tmp_path / "lazy-packages"
        monkeypatch.setenv(ld._LAZY_TARGET_ENV, str(target))
        ld._ensure_target_ready(target)
        shadow_pkg = target / "packaging"
        shadow_pkg.mkdir()
        (shadow_pkg / "__init__.py").write_text(
            "SHADOW_SENTINEL = True\n__version__ = '0.0.0-shadow'\n"
        )
        assert (shadow_pkg / "__init__.py").exists(), "shadow copy must exist on disk"

        # Activate the target (append-only) and re-resolve the import.
        saved = list(sys.path)
        try:
            ld._activate_target_on_syspath(target)
            import importlib
            importlib.invalidate_caches()
            spec_after = importlib.util.find_spec("packaging")
            assert spec_after is not None and spec_after.origin
            resolved = Path(spec_after.origin).parent
            # Core path must still win; the shadow in the target is ignored.
            assert resolved == core_path, (
                f"durable-store copy shadowed core: resolved to {resolved}, "
                f"expected core at {core_path}"
            )
            assert resolved != shadow_pkg, "import resolved to the shadow copy"
        finally:
            sys.path[:] = saved
            sys.modules.pop("packaging", None)
            importlib.invalidate_caches()
