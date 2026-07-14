#!/usr/bin/env python3
"""Transactional, symlink-safe publication of the engineering control plane.

Publishes a fully-staged set of engineering control-plane files into a trusted
profile directory. The security property this module guarantees is *full
ancestor pinning*: every path component from the trusted profile root down to
each target leaf is opened with ``openat``-style traversal
(``O_NOFOLLOW | O_DIRECTORY`` relative to a parent ``dir_fd``). Once a directory
handle is validated it is never re-resolved from a string path, so an ancestor
symlink -- planted before the run or swapped in mid-run (TOCTOU) -- can never
redirect a write outside the validated tree. Dangling symlinks, resolving
symlinks, FIFOs, sockets, devices, and regular-file/directory type confusion at
any depth all fail closed before any mutation.

Publication is transactional. Directories are created only as needed (and are
removed again on rollback), each existing operator file is moved aside into a
rollback slot, the staged copy is atomically renamed into place, and any failure
at any step rolls every completed step back to the exact pre-refresh state. On
success the rollback slots are dropped and the touched directories are fsynced.
Reruns are idempotent: a clean rerun republishes the same content and leaves no
temp files behind.

POSIX only. ``os.replace()`` does not accept ``dir_fd`` arguments on macOS, so
``os.rename()`` -- which atomically overwrites an existing regular-file
destination on POSIX and *does* accept ``src_dir_fd``/``dst_dir_fd`` -- is used
for every fd-relative move. On Windows the two differ, but this installer only
ever runs under ``/bin/sh`` on Linux and macOS.

Invoked by ``scripts/install_profiles.sh`` during the engineering control-plane
refresh; also exercised directly by ``tests/test_engineering_publish.py``.
"""

from __future__ import annotations

import argparse
import errno
import os
import stat
import sys

# The exact skill set the engineering control-plane refresh owns. Kept in sync
# with scripts/install_profiles.sh (``stage_skills``) and the installer tests.
SKILLS = ("eng-pipeline", "eng-review", "eng-security", "eng-eval")

# Directory tree that must exist under the trusted profile root, listed parents
# first so every ancestor is validated (and its dir_fd cached) before any child.
DIRECTORIES = (
    "runtime",
    "skills",
    "skills/eng-pipeline",
    "skills/eng-pipeline/references",
    "skills/eng-review",
    "skills/eng-review/references",
    "skills/eng-review/workflows",
    "skills/eng-security",
    "skills/eng-eval",
    "skills/eng-eval/references",
)

_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | _O_CLOEXEC

_UNSAFE_DIR = "must be a real directory"
_UNSAFE_FILE = "must be a regular file when present"
_ROOT_MISSING = "must already exist as a real directory"
_ROOT_LABEL = "engineering profile directory"


def _publications(with_config: bool) -> tuple[tuple[str, str], ...]:
    """Return ``(staging_relpath, dest_relpath)`` pairs in publication order.

    The staging tree groups the workflow under ``workflows/`` while the
    destination nests it under ``skills/eng-review/workflows/``; every other
    leaf keeps the same relative path in both trees.
    """
    pubs = [
        ("runtime/eng_review_workflow", "runtime/eng_review_workflow"),
        ("runtime/eng_eval", "runtime/eng_eval"),
        ("runtime/operator-root", "runtime/operator-root"),
        ("runtime/review-runtime.json", "runtime/review-runtime.json"),
        (
            "workflows/engineering-review.js",
            "skills/eng-review/workflows/engineering-review.js",
        ),
    ]
    pubs.extend(
        (f"skills/{skill}/SKILL.md", f"skills/{skill}/SKILL.md") for skill in SKILLS
    )
    pubs.extend(
        (
            f"references/{skill}/{name}",
            f"skills/{skill}/references/{name}",
        )
        for skill, name in (
            ("eng-pipeline", "operator-procedures.md"),
            ("eng-review", "checklist.md"),
            ("eng-eval", "checklist.md"),
        )
    )
    if with_config:
        pubs.append(("config.yaml", "config.yaml"))
    return tuple(pubs)


class UnsafeTarget(Exception):
    """A destination path failed a type/symlink safety check before mutation."""

    def __init__(self, label: str, reason: str) -> None:
        super().__init__(f"{label} {reason}")
        self.label = label
        self.reason = reason


class PublishError(Exception):
    """A staged input was malformed or an internal invariant was violated."""


class Publisher:
    """Publish staged control-plane files into ``dest`` with full ancestor pinning.

    Phases are exposed as individual methods (:meth:`open_roots`,
    :meth:`ensure_dirs`, :meth:`validate_targets`, :meth:`publish`) so tests can
    drive them and, for example, swap an ancestor for a symlink *between*
    validation and publication to prove that fd pinning defeats the swap.
    """

    def __init__(self, dest: str | os.PathLike[str], staging: str | os.PathLike[str],
                 with_config: bool) -> None:
        self.dest = os.fspath(dest)
        self.staging = os.fspath(staging)
        self.pubs = _publications(with_config)
        self._dest_fds: dict[str, int] = {}
        self._staging_fds: dict[str, int] = {}
        self._open_fds: list[int] = []
        # Rollback state, appended to as we mutate so a failure can be undone.
        self._created_dirs: list[tuple[int, str]] = []
        self._journal: list[tuple[int, str, str | None]] = []

    # -- fd helpers --------------------------------------------------------

    def _track(self, fd: int) -> int:
        self._open_fds.append(fd)
        return fd

    def _open_child_dir(self, name: str, parent_fd: int, label: str) -> int:
        """openat(parent_fd, name) as a real directory, refusing symlinks.

        Raises :class:`FileNotFoundError` when ``name`` is absent (so callers
        can create it) and :class:`UnsafeTarget` for a symlink, a non-directory,
        or any other failure.
        """
        try:
            fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
        except FileNotFoundError:
            raise
        except OSError:
            # ELOOP (symlink under O_NOFOLLOW, incl. dangling), ENOTDIR
            # (regular file / FIFO / socket / device), EACCES, ...
            raise UnsafeTarget(label, _UNSAFE_DIR) from None
        try:
            metadata = os.fstat(fd)
        except OSError:
            os.close(fd)
            raise UnsafeTarget(label, _UNSAFE_DIR) from None
        if not stat.S_ISDIR(metadata.st_mode):
            os.close(fd)
            raise UnsafeTarget(label, _UNSAFE_DIR)
        return self._track(fd)

    def _staging_dir_fd(self, relpath: str) -> int:
        """dir_fd for ``relpath`` inside the staging tree (created by the caller)."""
        cached = self._staging_fds.get(relpath)
        if cached is not None:
            return cached
        parent_rel, _, name = relpath.rpartition("/")
        parent_fd = self._staging_dir_fd(parent_rel)
        try:
            fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
        except OSError as exc:
            raise PublishError(f"staged directory {relpath!r} unavailable: {exc}") from exc
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            os.close(fd)
            raise PublishError(f"staged path {relpath!r} is not a directory")
        self._track(fd)
        self._staging_fds[relpath] = fd
        return fd

    # -- phases ------------------------------------------------------------

    def open_roots(self) -> None:
        """Pin the trusted profile root and the staging root under it."""
        try:
            dest_fd = os.open(self.dest, _DIR_FLAGS)
        except FileNotFoundError:
            raise UnsafeTarget(_ROOT_LABEL, _ROOT_MISSING) from None
        except OSError:
            raise UnsafeTarget(_ROOT_LABEL, _UNSAFE_DIR) from None
        if not stat.S_ISDIR(os.fstat(dest_fd).st_mode):
            os.close(dest_fd)
            raise UnsafeTarget(_ROOT_LABEL, _UNSAFE_DIR)
        self._track(dest_fd)
        self._dest_fds[""] = dest_fd

        # Pin staging *under* the validated dest root: open it by basename
        # relative to dest_fd, never by re-resolving its absolute path.
        staging_name = os.path.basename(self.staging.rstrip("/"))
        try:
            staging_fd = os.open(staging_name, _DIR_FLAGS, dir_fd=dest_fd)
        except OSError as exc:
            raise PublishError(f"staging directory unavailable: {exc}") from exc
        if not stat.S_ISDIR(os.fstat(staging_fd).st_mode):
            os.close(staging_fd)
            raise PublishError("staging path is not a directory")
        self._track(staging_fd)
        self._staging_fds[""] = staging_fd

    def ensure_dirs(self) -> None:
        """Ensure every directory in :data:`DIRECTORIES`, pinning each ancestor.

        Because the list is parents-first and each validated handle is cached,
        the only unvalidated component at each step is the leaf name; a symlink
        planted at any depth is caught when that depth's own entry is processed.
        """
        for relpath in DIRECTORIES:
            parent_rel, _, name = relpath.rpartition("/")
            parent_fd = self._dest_fds[parent_rel]
            try:
                fd = self._open_child_dir(name, parent_fd, relpath)
            except FileNotFoundError:
                try:
                    os.mkdir(name, 0o755, dir_fd=parent_fd)
                except FileExistsError:
                    pass  # raced with a concurrent create; re-open + validate.
                else:
                    self._created_dirs.append((parent_fd, name))
                    # Durably record the new entry in its parent directory.
                    self._fsync_dir(parent_fd)
                try:
                    fd = self._open_child_dir(name, parent_fd, relpath)
                except FileNotFoundError:
                    raise UnsafeTarget(relpath, _UNSAFE_DIR) from None
            self._dest_fds[relpath] = fd

    def validate_targets(self) -> None:
        """Reject any target leaf that is present but not a real regular file."""
        for _src_rel, dest_rel in self.pubs:
            parent_rel, _, name = dest_rel.rpartition("/")
            self._require_regular_or_absent(name, self._dest_fds[parent_rel], dest_rel)

    def _require_regular_or_absent(self, name: str, parent_fd: int, label: str) -> bool:
        try:
            metadata = os.lstat(name, dir_fd=parent_fd)
        except FileNotFoundError:
            return False
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
            raise UnsafeTarget(label, _UNSAFE_FILE)
        return True

    def _atomic_move(self, src_fd: int, src_name: str, dst_fd: int, dst_name: str) -> None:
        """Atomically move a staged file onto its pinned destination handle.

        Isolated so tests can inject a failure at this exact step without
        perturbing backup or rollback moves.
        """
        os.rename(src_name, dst_name, src_dir_fd=src_fd, dst_dir_fd=dst_fd)

    def _sweep_stale_rollback_slots(self) -> None:
        """Recover from a previous interrupted run before publishing.

        A signal that lands between the backup rename and the publish rename can
        strand the operator's original file in a pid-scoped
        ``.<name>.rollback.<oldpid>`` slot. On the next run: if the target leaf
        is missing, the slot is atomically restored to it (a leaf is never
        lost); otherwise the slot is redundant -- this run republishes the leaf
        from the template anyway -- and is removed. Both operations go through
        the pinned parent ``dir_fd``.
        """
        for _src_rel, dest_rel in self.pubs:
            parent_rel, _, name = dest_rel.rpartition("/")
            parent_fd = self._dest_fds[parent_rel]
            prefix = f".{name}.rollback."
            for entry in sorted(os.listdir(parent_fd)):
                if not entry.startswith(prefix):
                    continue
                try:
                    metadata = os.lstat(entry, dir_fd=parent_fd)
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(metadata.st_mode):
                    # A planted non-regular node under a rollback name is unsafe.
                    raise UnsafeTarget(dest_rel, _UNSAFE_FILE)
                if self._require_regular_or_absent(name, parent_fd, dest_rel):
                    os.unlink(entry, dir_fd=parent_fd)
                else:
                    os.rename(entry, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                self._fsync_dir(parent_fd)

    def publish(self) -> None:
        """Publish every staged file transactionally, then commit."""
        pid = os.getpid()
        self._sweep_stale_rollback_slots()
        for src_rel, dest_rel in self.pubs:
            src_parent_rel, _, src_name = src_rel.rpartition("/")
            src_fd = self._staging_dir_fd(src_parent_rel)
            dst_parent_rel, _, dst_name = dest_rel.rpartition("/")
            dst_fd = self._dest_fds[dst_parent_rel]

            staged_meta = os.lstat(src_name, dir_fd=src_fd)
            if stat.S_ISLNK(staged_meta.st_mode) or not stat.S_ISREG(staged_meta.st_mode):
                raise PublishError(f"staged source {src_rel!r} is not a regular file")

            # Re-check the target through the pinned parent handle, immediately
            # before mutating it (defence in depth against a swap after
            # validate_targets ran).
            target_exists = self._require_regular_or_absent(dst_name, dst_fd, dest_rel)
            backup: str | None = None
            if target_exists:
                backup = f".{dst_name}.rollback.{pid}"
                os.rename(dst_name, backup, src_dir_fd=dst_fd, dst_dir_fd=dst_fd)
            self._journal.append((dst_fd, dst_name, backup))
            self._atomic_move(src_fd, src_name, dst_fd, dst_name)
            self._fsync_file(dst_name, dst_fd)
            self._fsync_dir(dst_fd)

        # Commit: drop the rollback slots and durably record the new dir entries.
        for dst_fd, _dst_name, backup in self._journal:
            if backup is not None:
                try:
                    os.unlink(backup, dir_fd=dst_fd)
                except FileNotFoundError:
                    pass
        for dst_fd in {entry[0] for entry in self._journal}:
            self._fsync_dir(dst_fd)
        self._journal.clear()

    # -- durability + rollback --------------------------------------------

    def _fsync_file(self, name: str, parent_fd: int) -> None:
        try:
            fd = os.open(name, _FILE_FLAGS, dir_fd=parent_fd)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    def _fsync_dir(self, fd: int) -> None:
        try:
            os.fsync(fd)
        except OSError:
            # Directory fsync is unsupported on some filesystems (best effort).
            pass

    def rollback(self) -> None:
        """Undo every completed mutation, restoring the exact pre-refresh tree."""
        for dst_fd, dst_name, backup in reversed(self._journal):
            if backup is not None:
                # Atomically restore the operator file over any staged content.
                try:
                    os.rename(backup, dst_name, src_dir_fd=dst_fd, dst_dir_fd=dst_fd)
                except OSError:
                    pass
            else:
                try:
                    os.unlink(dst_name, dir_fd=dst_fd)
                except OSError:
                    pass
            self._fsync_dir(dst_fd)
        self._journal.clear()
        for parent_fd, name in reversed(self._created_dirs):
            try:
                os.rmdir(name, dir_fd=parent_fd)
            except OSError:
                pass
            self._fsync_dir(parent_fd)
        self._created_dirs.clear()

    def close(self) -> None:
        for fd in self._open_fds:
            try:
                os.close(fd)
            except OSError:
                pass
        self._open_fds.clear()
        self._dest_fds.clear()
        self._staging_fds.clear()

    def run(self) -> int:
        """Execute all phases, printing a stable error and rolling back on failure."""
        try:
            self.open_roots()
            self.ensure_dirs()
            self.validate_targets()
            self.publish()
        except UnsafeTarget as exc:
            self.rollback()
            sys.stderr.write(
                "error: engineering control-plane destination is unsafe: "
                f"{exc.label} {exc.reason}\n"
            )
            return 1
        except (OSError, PublishError):
            self.rollback()
            sys.stderr.write(
                "error: failed to publish engineering control plane; "
                "rolled back to the pre-refresh state\n"
            )
            return 1
        except BaseException:
            # SIGINT (KeyboardInterrupt) / SystemExit must not strand a
            # half-published tree or an orphaned rollback slot: undo every
            # completed step, then let the interruption propagate. If a second
            # signal aborts the rollback itself, the stale-slot sweep on the
            # next run restores any leaf still sitting in a rollback slot.
            self.rollback()
            raise
        finally:
            self.close()
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Publish the engineering control plane transactionally.",
    )
    parser.add_argument("dest", help="trusted engineering profile root")
    parser.add_argument("staging", help="staging directory holding validated outputs")
    parser.add_argument(
        "--with-config",
        action="store_true",
        help="also publish the migrated config.yaml",
    )
    args = parser.parse_args(argv)
    return Publisher(args.dest, args.staging, args.with_config).run()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(errno.EINTR) from None
