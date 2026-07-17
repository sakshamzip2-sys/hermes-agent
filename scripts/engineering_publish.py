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

Publication is transactional and crash recoverable. Before the first live-tree
mutation, a mode-0600 journal under the common trusted profiles parent records
the pinned profile/staging identities, fixed manifests, directory absence, and
old/staged file digests and modes. Atomic journal replacement is the durable
commit point. A pre-commit restart restores both the staged inputs and exact old
profile trees; a post-commit restart verifies the exact new trees and removes
validated backups. Recovery is idempotent and fails closed on ambiguous state.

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
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import sys
from typing import Any
from typing import NamedTuple

# Exact versioned surfaces owned by each explicit profile refresh. Files outside
# these manifests remain operator-owned and are never touched by publication.
PROFILE_SKILLS = {
    "engineering": (
        "eng-pipeline",
        "eng-plan",
        "eng-build",
        "eng-review",
        "eng-security",
        "eng-eval",
    ),
    "engineering-ops": ("eng-deploy", "eng-monitor", "eng-incident"),
}

_ENGINEERING_STATIC_PUBLICATIONS = (
    ("runtime/eng_review_workflow", "runtime/eng_review_workflow"),
    ("runtime/eng_eval", "runtime/eng_eval"),
    ("runtime/operator-root", "runtime/operator-root"),
    ("runtime/review-runtime.json", "runtime/review-runtime.json"),
    (
        "workflows/engineering-review.js",
        "skills/eng-review/workflows/engineering-review.js",
    ),
    (
        "references/eng-pipeline/operator-procedures.md",
        "skills/eng-pipeline/references/operator-procedures.md",
    ),
    (
        "references/eng-review/checklist.md",
        "skills/eng-review/references/checklist.md",
    ),
    (
        "references/eng-eval/checklist.md",
        "skills/eng-eval/references/checklist.md",
    ),
)

# Compatibility aliases for callers that inspect the engineering manifest.
SKILLS = PROFILE_SKILLS["engineering"]

_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | _O_CLOEXEC

_UNSAFE_DIR = "must be a real directory"
_UNSAFE_FILE = "must be a regular file when present"
_ROOT_MISSING = "must already exist as a real directory"
_AMBIGUOUS_ROLLBACK = "has an ambiguous target and rollback backup"
_UNSAFE_TRANSACTION = "transaction state is unsafe or does not match this refresh"
_JOURNAL_NAME = ".engineering-publish.transaction.json"
_JOURNAL_TEMP_NAME = ".engineering-publish.transaction.new"
_LOCK_NAME = ".engineering-publish.lock"
_LOCK_FD_ENV = "OC_ENGINEERING_REFRESH_LOCK_FD"
_JOURNAL_VERSION = 1
_MAX_JOURNAL_BYTES = 1024 * 1024
_TXID_RE = re.compile(r"[0-9a-f]{32}\Z")


def _validate_profile_kind(profile_kind: str) -> str:
    if profile_kind not in PROFILE_SKILLS:
        raise ValueError(f"unsupported profile kind: {profile_kind}")
    return profile_kind


def _publications(
    with_config: bool,
    profile_kind: str = "engineering",
) -> tuple[tuple[str, str], ...]:
    """Return ``(staging_relpath, dest_relpath)`` pairs in publication order.

    The staging tree groups the workflow under ``workflows/`` while the
    destination nests it under ``skills/eng-review/workflows/``; every other
    leaf keeps the same relative path in both trees.
    """
    profile_kind = _validate_profile_kind(profile_kind)
    if with_config and profile_kind != "engineering":
        raise ValueError("config publication is supported only for engineering")

    pubs = list(_ENGINEERING_STATIC_PUBLICATIONS if profile_kind == "engineering" else ())
    pubs.extend(
        (f"skills/{skill}/SKILL.md", f"skills/{skill}/SKILL.md")
        for skill in PROFILE_SKILLS[profile_kind]
    )
    if with_config:
        pubs.append(("config.yaml", "config.yaml"))
    return tuple(pubs)


def _directories(profile_kind: str = "engineering") -> tuple[str, ...]:
    """Return every destination ancestor, parents before children."""
    directories: set[str] = set()
    for _source, destination in _publications(False, profile_kind):
        parent = destination.rpartition("/")[0]
        while parent:
            directories.add(parent)
            parent = parent.rpartition("/")[0]
    return tuple(sorted(directories, key=lambda value: (value.count("/"), value)))


DIRECTORIES = _directories("engineering")


class UnsafeTarget(Exception):
    """A destination path failed a type/symlink safety check before mutation."""

    def __init__(self, label: str, reason: str) -> None:
        super().__init__(f"{label} {reason}")
        self.label = label
        self.reason = reason


class PublishError(Exception):
    """A staged input was malformed or an internal invariant was violated."""


class RecoveryError(PublishError):
    """Rollback could not prove that the exact pre-refresh state was restored."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = tuple(errors)


class _FileState(NamedTuple):
    mode: int
    digest: bytes


class _JournalEntry(NamedTuple):
    parent_fd: int
    name: str
    backup: str
    original: _FileState | None
    label: str


def _state_record(state: _FileState | None) -> dict[str, int | str] | None:
    if state is None:
        return None
    return {"mode": state.mode, "sha256": state.digest.hex()}


def _record_state(value: object) -> _FileState | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"mode", "sha256"}:
        raise PublishError(_UNSAFE_TRANSACTION)
    mode = value["mode"]
    digest = value["sha256"]
    if (
        not isinstance(mode, int)
        or isinstance(mode, bool)
        or not 0 <= mode <= 0o7777
        or not isinstance(digest, str)
        or not re.fullmatch(r"[0-9a-f]{64}", digest)
    ):
        raise PublishError(_UNSAFE_TRANSACTION)
    return _FileState(mode, bytes.fromhex(digest))


class Publisher:
    """Publish staged control-plane files into ``dest`` with full ancestor pinning.

    Phases are exposed as individual methods (:meth:`open_roots`,
    :meth:`ensure_dirs`, :meth:`validate_targets`, :meth:`publish`) so tests can
    drive them and, for example, swap an ancestor for a symlink *between*
    validation and publication to prove that fd pinning defeats the swap.
    """

    def __init__(
        self,
        dest: str | os.PathLike[str],
        staging: str | os.PathLike[str],
        with_config: bool,
        profile_kind: str = "engineering",
    ) -> None:
        self.dest = os.fspath(dest)
        self.staging = os.fspath(staging)
        self.profile_kind = _validate_profile_kind(profile_kind)
        self.root_label = f"{self.profile_kind} profile directory"
        self.pubs = _publications(with_config, self.profile_kind)
        self.directories = _directories(self.profile_kind)
        self._dest_fds: dict[str, int] = {}
        self._staging_fds: dict[str, int] = {}
        self._open_fds: list[int] = []
        # Rollback state, appended to as we mutate so a failure can be undone.
        self._created_dirs: list[tuple[int, str]] = []
        self._journal: list[_JournalEntry] = []
        self._original_dirs: dict[str, int | None] = {}
        self._durable_entries: dict[str, dict[str, Any]] | None = None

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
        dest_absolute = os.path.abspath(self.dest)
        staging_absolute = os.path.abspath(self.staging)
        if os.path.dirname(staging_absolute) != dest_absolute:
            raise PublishError("staging directory must be inside the profile root")
        try:
            dest_fd = os.open(self.dest, _DIR_FLAGS)
        except FileNotFoundError:
            raise UnsafeTarget(self.root_label, _ROOT_MISSING) from None
        except OSError:
            raise UnsafeTarget(self.root_label, _UNSAFE_DIR) from None
        if not stat.S_ISDIR(os.fstat(dest_fd).st_mode):
            os.close(dest_fd)
            raise UnsafeTarget(self.root_label, _UNSAFE_DIR)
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

    def inspect_dirs(self) -> None:
        """Pin existing destination ancestors without creating anything."""
        self._original_dirs.clear()
        for relpath in self.directories:
            parent_rel, _, name = relpath.rpartition("/")
            parent_fd = self._dest_fds.get(parent_rel)
            if parent_fd is None:
                self._original_dirs[relpath] = None
                continue
            try:
                fd = self._open_child_dir(name, parent_fd, relpath)
            except FileNotFoundError:
                self._original_dirs[relpath] = None
                continue
            self._dest_fds[relpath] = fd
            self._original_dirs[relpath] = stat.S_IMODE(os.fstat(fd).st_mode)

    def ensure_dirs(self) -> None:
        """Ensure every directory in :data:`DIRECTORIES`, pinning each ancestor.

        Because the list is parents-first and each validated handle is cached,
        the only unvalidated component at each step is the leaf name; a symlink
        planted at any depth is caught when that depth's own entry is processed.
        """
        for relpath in self.directories:
            if relpath in self._dest_fds:
                continue
            created = False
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
                    created = True
                    self._created_dirs.append((parent_fd, name))
                    # Durably record the new entry in its parent directory.
                    self._fsync_dir(parent_fd)
                try:
                    fd = self._open_child_dir(name, parent_fd, relpath)
                except FileNotFoundError:
                    raise UnsafeTarget(relpath, _UNSAFE_DIR) from None
            if created:
                os.fchmod(fd, 0o755)
                self._fsync_dir(fd)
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

    def _file_state(self, name: str, parent_fd: int, label: str) -> _FileState:
        """Hash a pinned regular file and capture its permission bits."""
        try:
            fd = os.open(name, _FILE_FLAGS, dir_fd=parent_fd)
        except OSError:
            raise PublishError(f"could not inspect {label}") from None
        try:
            metadata = os.fstat(fd)
            if not stat.S_ISREG(metadata.st_mode):
                raise PublishError(f"could not inspect {label}")
            digest = hashlib.sha256()
            while chunk := os.read(fd, 1024 * 1024):
                digest.update(chunk)
            return _FileState(stat.S_IMODE(metadata.st_mode), digest.digest())
        finally:
            os.close(fd)

    def _verify_original(self, entry: _JournalEntry) -> None:
        """Prove a rollback restored the prior file, including its mode."""
        if entry.original is None:
            try:
                os.lstat(entry.name, dir_fd=entry.parent_fd)
            except FileNotFoundError:
                return
            raise PublishError(f"{entry.label} was present before rollback completed")
        if not self._require_regular_or_absent(
            entry.name,
            entry.parent_fd,
            entry.label,
        ):
            raise PublishError(f"{entry.label} was missing after rollback")
        if self._file_state(entry.name, entry.parent_fd, entry.label) != entry.original:
            raise PublishError(f"{entry.label} did not match its pre-refresh state")

    def _atomic_move(self, src_fd: int, src_name: str, dst_fd: int, dst_name: str) -> None:
        """Atomically move a staged file onto its pinned destination handle.

        Isolated so tests can inject a failure at this exact step without
        perturbing backup or rollback moves.
        """
        os.rename(src_name, dst_name, src_dir_fd=src_fd, dst_dir_fd=dst_fd)

    def _create_absence_marker(
        self,
        name: str,
        parent_fd: int,
        marker: bytes = b"",
    ) -> None:
        """Persist that a target did not exist before publication."""
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | _O_CLOEXEC
        fd = os.open(name, flags, 0o600, dir_fd=parent_fd)
        try:
            if marker:
                os.write(fd, marker)
            os.fsync(fd)
        finally:
            os.close(fd)
        self._fsync_dir(parent_fd)

    def _sweep_stale_rollback_slots(self) -> None:
        """Recover from a previous interrupted run before publishing.

        A signal that lands between the backup rename and the publish rename can
        strand the operator's original file in a pid-scoped
        ``.<name>.rollback.<oldpid>`` slot. If the target is missing and there
        is exactly one regular backup, it is restored. A target and backup
        together are ambiguous: either commit cleanup or rollback was
        interrupted, so both are preserved and publication fails closed.
        """
        for _src_rel, dest_rel in self.pubs:
            parent_rel, _, name = dest_rel.rpartition("/")
            parent_fd = self._dest_fds.get(parent_rel)
            if parent_fd is None:
                continue
            prefix = f".{name}.rollback."
            entries = sorted(
                entry for entry in os.listdir(parent_fd) if entry.startswith(prefix)
            )
            if len(entries) > 1:
                raise UnsafeTarget(dest_rel, _AMBIGUOUS_ROLLBACK)
            for entry in entries:
                try:
                    metadata = os.lstat(entry, dir_fd=parent_fd)
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(metadata.st_mode):
                    # A planted non-regular node under a rollback name is unsafe.
                    raise UnsafeTarget(dest_rel, _UNSAFE_FILE)
                if self._require_regular_or_absent(name, parent_fd, dest_rel):
                    raise UnsafeTarget(dest_rel, _AMBIGUOUS_ROLLBACK)
                if entry.endswith(".absent"):
                    os.unlink(entry, dir_fd=parent_fd)
                else:
                    os.rename(entry, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                self._fsync_dir(parent_fd)

    def publish(self, *, retain_rollback: bool = False) -> None:
        """Publish every staged file, optionally retaining rollback state.

        Single-profile callers keep the historical behaviour and commit before
        returning. A multi-profile coordinator passes ``retain_rollback=True``
        so no profile discards its backups until every profile has published.
        """
        pid = os.getpid()
        if self._durable_entries is None:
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
            original = self._file_state(dst_name, dst_fd, dest_rel) if target_exists else None
            durable = (
                self._durable_entries.get(dest_rel)
                if self._durable_entries is not None
                else None
            )
            marker = b""
            if durable is not None:
                expected_original = _record_state(durable["original"])
                expected_staged = _record_state(durable["staged"])
                if original != expected_original:
                    raise PublishError(_UNSAFE_TRANSACTION)
                if self._file_state(src_name, src_fd, src_rel) != expected_staged:
                    raise PublishError(_UNSAFE_TRANSACTION)
                backup = durable["backup"]
                marker = durable["marker"].encode("ascii")
                if self._require_regular_or_absent(backup, dst_fd, dest_rel):
                    raise UnsafeTarget(dest_rel, _AMBIGUOUS_ROLLBACK)
            else:
                backup = f".{dst_name}.rollback.{pid}"
                if not target_exists:
                    backup += ".absent"
            entry = _JournalEntry(dst_fd, dst_name, backup, original, dest_rel)
            # Journal before the first mutation. An interrupt immediately after
            # this append is harmless: rollback verifies the untouched target.
            self._journal.append(entry)
            if target_exists:
                os.rename(dst_name, backup, src_dir_fd=dst_fd, dst_dir_fd=dst_fd)
            else:
                self._create_absence_marker(backup, dst_fd, marker)
            self._atomic_move(src_fd, src_name, dst_fd, dst_name)
            self._fsync_file(dst_name, dst_fd)
            self._fsync_dir(dst_fd)

        if not retain_rollback:
            self.commit()

    def commit(self) -> None:
        """Commit a successful publication by dropping its rollback slots."""
        journal = self._seal_commit()
        self._cleanup_commit(journal)
        self._journal.clear()

    def _seal_commit(self) -> tuple[_JournalEntry, ...]:
        """Snapshot rollback state without changing rollback capability."""
        return tuple(self._journal)

    def _cleanup_commit(self, journal: tuple[_JournalEntry, ...]) -> None:
        """Best-effort cleanup after the transaction's logical commit point."""
        for entry in journal:
            try:
                os.unlink(entry.backup, dir_fd=entry.parent_fd)
            except OSError:
                # Publication is already committed. A surviving regular
                # rollback slot preserves the original. The next run fails
                # closed until an operator resolves the ambiguous pair.
                pass
        for dst_fd in {entry.parent_fd for entry in journal}:
            self._fsync_dir(dst_fd)

    def prepare(self) -> None:
        """Pin and validate all destination and staging paths before publishing."""
        self.open_roots()
        self.ensure_dirs()
        self.validate_targets()

    # -- durability + rollback --------------------------------------------

    def _fsync_file(self, name: str, parent_fd: int) -> None:
        try:
            fd = os.open(name, _FILE_FLAGS, dir_fd=parent_fd)
        except OSError:
            if self._durable_entries is not None:
                raise
            return
        try:
            os.fsync(fd)
        except OSError:
            if self._durable_entries is not None:
                raise
        finally:
            os.close(fd)

    def _fsync_dir(self, fd: int) -> None:
        try:
            os.fsync(fd)
        except OSError:
            if self._durable_entries is not None:
                raise

    def rollback(self) -> None:
        """Restore and verify the exact pre-refresh tree or raise RecoveryError."""
        errors: list[str] = []
        failed_entries: list[_JournalEntry] = []
        for entry in reversed(self._journal):
            try:
                if entry.original is not None:
                    backup_exists = self._require_regular_or_absent(
                        entry.backup,
                        entry.parent_fd,
                        entry.label,
                    )
                    if backup_exists:
                        os.rename(
                            entry.backup,
                            entry.name,
                            src_dir_fd=entry.parent_fd,
                            dst_dir_fd=entry.parent_fd,
                        )
                else:
                    try:
                        os.unlink(entry.name, dir_fd=entry.parent_fd)
                    except FileNotFoundError:
                        pass
                    try:
                        os.unlink(entry.backup, dir_fd=entry.parent_fd)
                    except FileNotFoundError:
                        pass
                self._fsync_dir(entry.parent_fd)
                self._verify_original(entry)
            except (OSError, PublishError, UnsafeTarget) as exc:
                errors.append(f"{entry.label}: {exc}")
                failed_entries.append(entry)
        self._journal = list(reversed(failed_entries))

        failed_dirs: list[tuple[int, str]] = []
        for parent_fd, name in reversed(self._created_dirs):
            try:
                os.rmdir(name, dir_fd=parent_fd)
                self._fsync_dir(parent_fd)
            except OSError as exc:
                errors.append(f"created directory {name}: {exc}")
                failed_dirs.append((parent_fd, name))
        self._created_dirs = list(reversed(failed_dirs))
        if errors:
            raise RecoveryError(errors)

    def close(self) -> None:
        for fd in self._open_fds:
            try:
                os.close(fd)
            except OSError:
                pass
        self._open_fds.clear()
        self._dest_fds.clear()
        self._staging_fds.clear()
        self._original_dirs.clear()

    def run(self) -> int:
        """Execute all phases, printing a stable error and rolling back on failure."""
        return run_transaction((self,))


class _DurableTransaction:
    """Crash-recoverable coordinator journal anchored in the profiles parent."""

    def __init__(self, publishers: tuple[Publisher, ...]) -> None:
        parents = {os.path.dirname(os.path.abspath(item.dest)) for item in publishers}
        if len(parents) != 1:
            raise PublishError("profile destinations must share a trusted parent")
        self.publishers = publishers
        self.parent_path = parents.pop()
        try:
            self.parent_fd = os.open(self.parent_path, _DIR_FLAGS)
        except OSError:
            raise PublishError(_UNSAFE_TRANSACTION) from None
        metadata = os.fstat(self.parent_fd)
        expected_owner = 0 if os.geteuid() == 0 else os.geteuid()  # windows-footgun: ok - POSIX publisher
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_mode & 0o022
            or metadata.st_uid != expected_owner
        ):
            os.close(self.parent_fd)
            raise PublishError(_UNSAFE_TRANSACTION)
        self.parent_identity = (metadata.st_dev, metadata.st_ino)
        self.parent_owner = metadata.st_uid
        self.lock_fd = self._acquire_lock()
        self.journal: dict[str, Any] | None = None

    def close(self) -> None:
        try:
            os.close(self.lock_fd)
        except OSError:
            pass
        try:
            os.close(self.parent_fd)
        except OSError:
            pass

    def _validate_lock(self, fd: int) -> None:
        try:
            linked = os.lstat(_LOCK_NAME, dir_fd=self.parent_fd)
            opened = os.fstat(fd)
        except OSError:
            raise PublishError(_UNSAFE_TRANSACTION) from None
        if (
            not stat.S_ISREG(linked.st_mode)
            or not stat.S_ISREG(opened.st_mode)
            or linked.st_nlink != 1
            or opened.st_nlink != 1
            or (linked.st_dev, linked.st_ino) != (opened.st_dev, opened.st_ino)
            or linked.st_uid not in {0, self.parent_owner, os.geteuid()}  # windows-footgun: ok - POSIX publisher
            or stat.S_IMODE(linked.st_mode) != 0o600
        ):
            raise PublishError(_UNSAFE_TRANSACTION)

    def _acquire_lock(self) -> int:
        inherited = os.environ.get(_LOCK_FD_ENV)
        if inherited:
            try:
                fd = int(inherited)
                if fd < 0:
                    raise ValueError
                self._validate_lock(fd)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except (OSError, ValueError, PublishError):
                raise PublishError(_UNSAFE_TRANSACTION) from None
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | _O_CLOEXEC
        try:
            fd = os.open(_LOCK_NAME, flags, 0o600, dir_fd=self.parent_fd)
            self._validate_lock(fd)
            fcntl.flock(fd, fcntl.LOCK_EX)
            return fd
        except (OSError, PublishError):
            if "fd" in locals():
                os.close(fd)
            raise PublishError(_UNSAFE_TRANSACTION) from None

    def _controlled_owner(self, uid: int) -> bool:
        return uid in {0, self.parent_owner, os.geteuid()}  # windows-footgun: ok - POSIX publisher

    def _validate_controlled_dir(self, metadata: os.stat_result) -> None:
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_mode & 0o022
            or not self._controlled_owner(metadata.st_uid)
        ):
            raise PublishError(_UNSAFE_TRANSACTION)

    def _validate_controlled_file(self, metadata: os.stat_result) -> None:
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1
            or not self._controlled_owner(metadata.st_uid)
        ):
            raise PublishError(_UNSAFE_TRANSACTION)

    def _read_file(self, name: str) -> dict[str, Any] | None:
        try:
            before = os.lstat(name, dir_fd=self.parent_fd)
        except FileNotFoundError:
            return None
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or before.st_mode & 0o077
            or before.st_uid not in {0, self.parent_owner, os.geteuid()}  # windows-footgun: ok - POSIX publisher
        ):
            raise PublishError(_UNSAFE_TRANSACTION)
        try:
            fd = os.open(name, _FILE_FLAGS, dir_fd=self.parent_fd)
        except OSError:
            raise PublishError(_UNSAFE_TRANSACTION) from None
        try:
            current = os.fstat(fd)
            if (current.st_dev, current.st_ino) != (before.st_dev, before.st_ino):
                raise PublishError(_UNSAFE_TRANSACTION)
            chunks = bytearray()
            while chunk := os.read(fd, 64 * 1024):
                chunks.extend(chunk)
                if len(chunks) > _MAX_JOURNAL_BYTES:
                    raise PublishError(_UNSAFE_TRANSACTION)
        finally:
            os.close(fd)
        try:
            value = json.loads(chunks)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise PublishError(_UNSAFE_TRANSACTION) from None
        if not isinstance(value, dict):
            raise PublishError(_UNSAFE_TRANSACTION)
        return value

    def _write(self, journal: dict[str, Any]) -> None:
        payload = json.dumps(
            journal,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        if len(payload) > _MAX_JOURNAL_BYTES:
            raise PublishError(_UNSAFE_TRANSACTION)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | _O_CLOEXEC
        try:
            fd = os.open(_JOURNAL_TEMP_NAME, flags, 0o600, dir_fd=self.parent_fd)
        except OSError:
            raise PublishError(_UNSAFE_TRANSACTION) from None
        try:
            offset = 0
            while offset < len(payload):
                offset += os.write(fd, payload[offset:])
            os.fsync(fd)
        finally:
            os.close(fd)
        os.rename(
            _JOURNAL_TEMP_NAME,
            _JOURNAL_NAME,
            src_dir_fd=self.parent_fd,
            dst_dir_fd=self.parent_fd,
        )
        self.journal = journal
        os.fsync(self.parent_fd)

    def _profile_static(self, publisher: Publisher) -> tuple[str, os.stat_result, str, os.stat_result]:
        destination = os.path.basename(os.path.abspath(publisher.dest))
        staging = os.path.basename(os.path.abspath(publisher.staging))
        if destination in {"", ".", ".."} or staging in {"", ".", ".."}:
            raise PublishError(_UNSAFE_TRANSACTION)
        root_meta = os.fstat(publisher._dest_fds[""])
        staging_meta = os.fstat(publisher._staging_fds[""])
        self._validate_controlled_dir(root_meta)
        self._validate_controlled_dir(staging_meta)
        try:
            linked = os.stat(destination, dir_fd=self.parent_fd, follow_symlinks=False)
        except OSError:
            raise PublishError(_UNSAFE_TRANSACTION) from None
        if (
            not stat.S_ISDIR(linked.st_mode)
            or (linked.st_dev, linked.st_ino) != (root_meta.st_dev, root_meta.st_ino)
        ):
            raise PublishError(_UNSAFE_TRANSACTION)
        return destination, root_meta, staging, staging_meta

    def build(self) -> dict[str, Any]:
        transaction_id = secrets.token_hex(16)
        profiles: list[dict[str, Any]] = []
        for profile_index, publisher in enumerate(self.publishers):
            destination, root_meta, staging, staging_meta = self._profile_static(publisher)
            directories = [
                {"path": relpath, "original_mode": publisher._original_dirs[relpath]}
                for relpath in publisher.directories
            ]
            publications: list[dict[str, Any]] = []
            for entry_index, (src_rel, dest_rel) in enumerate(publisher.pubs):
                src_parent_rel, _, src_name = src_rel.rpartition("/")
                src_fd = publisher._staging_dir_fd(src_parent_rel)
                if not publisher._require_regular_or_absent(src_name, src_fd, src_rel):
                    raise PublishError("staged publication is missing")
                self._validate_controlled_file(os.lstat(src_name, dir_fd=src_fd))
                staged = publisher._file_state(src_name, src_fd, src_rel)

                dst_parent_rel, _, dst_name = dest_rel.rpartition("/")
                dst_fd = publisher._dest_fds.get(dst_parent_rel)
                original = None
                if dst_fd is not None and publisher._require_regular_or_absent(
                    dst_name,
                    dst_fd,
                    dest_rel,
                ):
                    self._validate_controlled_file(os.lstat(dst_name, dir_fd=dst_fd))
                    original = publisher._file_state(dst_name, dst_fd, dest_rel)
                backup = (
                    f".{dst_name}.rollback.{transaction_id}."
                    f"{profile_index}.{entry_index}"
                )
                marker = f"{transaction_id}:{profile_index}:{entry_index}\n"
                if original is None:
                    backup += ".absent"
                publications.append(
                    {
                        "source": src_rel,
                        "destination": dest_rel,
                        "backup": backup,
                        "marker": marker,
                        "original": _state_record(original),
                        "staged": _state_record(staged),
                    }
                )
            profiles.append(
                {
                    "kind": publisher.profile_kind,
                    "destination": destination,
                    "destination_dev": root_meta.st_dev,
                    "destination_ino": root_meta.st_ino,
                    "staging": staging,
                    "staging_dev": staging_meta.st_dev,
                    "staging_ino": staging_meta.st_ino,
                    "directories": directories,
                    "publications": publications,
                }
            )
        journal = {
            "version": _JOURNAL_VERSION,
            "transaction_id": transaction_id,
            "phase": "publishing",
            "parent_dev": self.parent_identity[0],
            "parent_ino": self.parent_identity[1],
            "profiles": profiles,
        }
        self.validate(journal)
        return journal

    def validate(self, journal: dict[str, Any]) -> None:
        if set(journal) != {
            "version",
            "transaction_id",
            "phase",
            "parent_dev",
            "parent_ino",
            "profiles",
        }:
            raise PublishError(_UNSAFE_TRANSACTION)
        transaction_id = journal["transaction_id"]
        if (
            type(journal["version"]) is not int
            or journal["version"] != _JOURNAL_VERSION
            or not isinstance(transaction_id, str)
            or _TXID_RE.fullmatch(transaction_id) is None
            or not isinstance(journal["phase"], str)
            or journal["phase"] not in {"publishing", "committed"}
            or type(journal["parent_dev"]) is not int
            or type(journal["parent_ino"]) is not int
            or (journal["parent_dev"], journal["parent_ino"]) != self.parent_identity
            or not isinstance(journal["profiles"], list)
            or len(journal["profiles"]) != len(self.publishers)
        ):
            raise PublishError(_UNSAFE_TRANSACTION)

        for profile_index, (publisher, profile) in enumerate(
            zip(self.publishers, journal["profiles"], strict=True)
        ):
            if not isinstance(profile, dict) or set(profile) != {
                "kind",
                "destination",
                "destination_dev",
                "destination_ino",
                "staging",
                "staging_dev",
                "staging_ino",
                "directories",
                "publications",
            }:
                raise PublishError(_UNSAFE_TRANSACTION)
            destination, root_meta, staging, staging_meta = self._profile_static(publisher)
            for src_rel, _dest_rel in publisher.pubs:
                publisher._staging_dir_fd(src_rel.rpartition("/")[0])
            for fd in {*publisher._dest_fds.values(), *publisher._staging_fds.values()}:
                self._validate_controlled_dir(os.fstat(fd))
            if (
                profile["kind"] != publisher.profile_kind
                or profile["destination"] != destination
                or type(profile["destination_dev"]) is not int
                or type(profile["destination_ino"]) is not int
                or (profile["destination_dev"], profile["destination_ino"])
                != (root_meta.st_dev, root_meta.st_ino)
                or profile["staging"] != staging
                or type(profile["staging_dev"]) is not int
                or type(profile["staging_ino"]) is not int
                or (profile["staging_dev"], profile["staging_ino"])
                != (staging_meta.st_dev, staging_meta.st_ino)
                or not isinstance(profile["directories"], list)
                or len(profile["directories"]) != len(publisher.directories)
                or not isinstance(profile["publications"], list)
                or len(profile["publications"]) != len(publisher.pubs)
            ):
                raise PublishError(_UNSAFE_TRANSACTION)
            for relpath, directory in zip(
                publisher.directories,
                profile["directories"],
                strict=True,
            ):
                if (
                    not isinstance(directory, dict)
                    or set(directory) != {"path", "original_mode"}
                    or directory["path"] != relpath
                    or (
                        directory["original_mode"] is not None
                        and (
                            not isinstance(directory["original_mode"], int)
                            or isinstance(directory["original_mode"], bool)
                            or not 0 <= directory["original_mode"] <= 0o7777
                        )
                    )
                ):
                    raise PublishError(_UNSAFE_TRANSACTION)
            for entry_index, ((src_rel, dest_rel), entry) in enumerate(
                zip(publisher.pubs, profile["publications"], strict=True)
            ):
                dst_name = dest_rel.rpartition("/")[2]
                original = _record_state(entry.get("original") if isinstance(entry, dict) else object())
                expected_backup = (
                    f".{dst_name}.rollback.{transaction_id}."
                    f"{profile_index}.{entry_index}"
                )
                if original is None:
                    expected_backup += ".absent"
                if (
                    not isinstance(entry, dict)
                    or set(entry) != {
                        "source",
                        "destination",
                        "backup",
                        "marker",
                        "original",
                        "staged",
                    }
                    or entry["source"] != src_rel
                    or entry["destination"] != dest_rel
                    or entry["backup"] != expected_backup
                    or entry["marker"] != f"{transaction_id}:{profile_index}:{entry_index}\n"
                    or _record_state(entry["staged"]) is None
                ):
                    raise PublishError(_UNSAFE_TRANSACTION)

    def load(self) -> dict[str, Any] | None:
        current = self._read_file(_JOURNAL_NAME)
        pending = self._read_file(_JOURNAL_TEMP_NAME)
        if current is None and pending is None:
            return None
        if current is None:
            self.validate(pending)
            os.rename(
                _JOURNAL_TEMP_NAME,
                _JOURNAL_NAME,
                src_dir_fd=self.parent_fd,
                dst_dir_fd=self.parent_fd,
            )
            os.fsync(self.parent_fd)
            current = pending
        else:
            self.validate(current)
            if pending is not None:
                self.validate(pending)
                if (
                    pending["transaction_id"] != current["transaction_id"]
                    or pending["profiles"] != current["profiles"]
                ):
                    raise PublishError(_UNSAFE_TRANSACTION)
        self.journal = current
        return current

    def bind(self, journal: dict[str, Any]) -> None:
        self.validate(journal)
        for publisher, profile in zip(
            self.publishers,
            journal["profiles"],
            strict=True,
        ):
            publisher._durable_entries = {
                entry["destination"]: entry for entry in profile["publications"]
            }

    def _present_state(
        self,
        publisher: Publisher,
        name: str,
        parent_fd: int | None,
        label: str,
    ) -> _FileState | None:
        if parent_fd is None:
            return None
        if not publisher._require_regular_or_absent(name, parent_fd, label):
            return None
        return publisher._file_state(name, parent_fd, label)

    def _backup_state(
        self,
        publisher: Publisher,
        name: str,
        parent_fd: int | None,
        label: str,
    ) -> _FileState | None:
        if parent_fd is None:
            return None
        try:
            metadata = os.lstat(name, dir_fd=parent_fd)
        except FileNotFoundError:
            return None
        try:
            self._validate_controlled_file(metadata)
        except PublishError:
            raise UnsafeTarget(label, _UNSAFE_FILE) from None
        return publisher._file_state(name, parent_fd, label)

    def _remove_journal_files(self) -> None:
        pending = self._read_file(_JOURNAL_TEMP_NAME)
        if pending is not None:
            self.validate(pending)
            if self.journal is None or (
                pending["transaction_id"] != self.journal["transaction_id"]
                or pending["profiles"] != self.journal["profiles"]
            ):
                raise PublishError(_UNSAFE_TRANSACTION)
            os.unlink(_JOURNAL_TEMP_NAME, dir_fd=self.parent_fd)
            os.fsync(self.parent_fd)
        current = self._read_file(_JOURNAL_NAME)
        if current is None or self.journal is None:
            raise PublishError(_UNSAFE_TRANSACTION)
        self.validate(current)
        if current != self.journal:
            raise PublishError(_UNSAFE_TRANSACTION)
        os.unlink(_JOURNAL_NAME, dir_fd=self.parent_fd)
        os.fsync(self.parent_fd)
        self.journal = None

    def recover_precommit(self, journal: dict[str, Any]) -> None:
        self.bind(journal)
        for publisher, profile in reversed(
            tuple(zip(self.publishers, journal["profiles"], strict=True))
        ):
            for entry in reversed(profile["publications"]):
                src_rel = entry["source"]
                dest_rel = entry["destination"]
                src_parent_rel, _, src_name = src_rel.rpartition("/")
                dst_parent_rel, _, dst_name = dest_rel.rpartition("/")
                src_fd = publisher._staging_dir_fd(src_parent_rel)
                dst_fd = publisher._dest_fds.get(dst_parent_rel)
                staged = _record_state(entry["staged"])
                original = _record_state(entry["original"])
                source_state = self._present_state(publisher, src_name, src_fd, src_rel)
                target_state = self._present_state(publisher, dst_name, dst_fd, dest_rel)
                backup_state = self._backup_state(
                    publisher,
                    entry["backup"],
                    dst_fd,
                    dest_rel,
                )

                if backup_state is None:
                    if source_state != staged or target_state != original:
                        raise PublishError(_UNSAFE_TRANSACTION)
                    continue

                expected_backup = original
                if original is None:
                    marker = entry["marker"].encode("ascii")
                    expected_backup = _FileState(0o600, hashlib.sha256(marker).digest())
                if backup_state != expected_backup or dst_fd is None:
                    raise PublishError(_UNSAFE_TRANSACTION)
                if source_state is None:
                    if target_state != staged:
                        raise PublishError(_UNSAFE_TRANSACTION)
                    os.rename(
                        dst_name,
                        src_name,
                        src_dir_fd=dst_fd,
                        dst_dir_fd=src_fd,
                    )
                    publisher._fsync_dir(dst_fd)
                    publisher._fsync_dir(src_fd)
                elif source_state != staged or target_state is not None:
                    raise PublishError(_UNSAFE_TRANSACTION)

                if original is None:
                    os.unlink(entry["backup"], dir_fd=dst_fd)
                else:
                    os.rename(
                        entry["backup"],
                        dst_name,
                        src_dir_fd=dst_fd,
                        dst_dir_fd=dst_fd,
                    )
                publisher._fsync_dir(dst_fd)

            directory_records = dict(
                (item["path"], item["original_mode"])
                for item in profile["directories"]
            )
            for relpath in reversed(publisher.directories):
                original_mode = directory_records[relpath]
                parent_rel, _, name = relpath.rpartition("/")
                parent_fd = publisher._dest_fds.get(parent_rel)
                current_fd = publisher._dest_fds.get(relpath)
                if original_mode is None:
                    if current_fd is None:
                        continue
                    if parent_fd is None:
                        raise PublishError(_UNSAFE_TRANSACTION)
                    try:
                        os.rmdir(name, dir_fd=parent_fd)
                    except OSError:
                        raise PublishError(_UNSAFE_TRANSACTION) from None
                    publisher._fsync_dir(parent_fd)
                elif (
                    current_fd is None
                    or stat.S_IMODE(os.fstat(current_fd).st_mode) != original_mode
                ):
                    raise PublishError(_UNSAFE_TRANSACTION)
        self._remove_journal_files()

    def recover_committed(self, journal: dict[str, Any]) -> None:
        self.bind(journal)
        for publisher, profile in zip(
            self.publishers,
            journal["profiles"],
            strict=True,
        ):
            for directory in profile["directories"]:
                current_fd = publisher._dest_fds.get(directory["path"])
                expected_mode = directory["original_mode"]
                if expected_mode is None:
                    expected_mode = 0o755
                if (
                    current_fd is None
                    or stat.S_IMODE(os.fstat(current_fd).st_mode) != expected_mode
                ):
                    raise PublishError(_UNSAFE_TRANSACTION)
            for entry in profile["publications"]:
                src_rel = entry["source"]
                dest_rel = entry["destination"]
                src_parent_rel, _, src_name = src_rel.rpartition("/")
                dst_parent_rel, _, dst_name = dest_rel.rpartition("/")
                src_fd = publisher._staging_dir_fd(src_parent_rel)
                dst_fd = publisher._dest_fds.get(dst_parent_rel)
                staged = _record_state(entry["staged"])
                original = _record_state(entry["original"])
                if (
                    self._present_state(publisher, src_name, src_fd, src_rel) is not None
                    or self._present_state(publisher, dst_name, dst_fd, dest_rel) != staged
                    or dst_fd is None
                ):
                    raise PublishError(_UNSAFE_TRANSACTION)
                backup_state = self._backup_state(
                    publisher,
                    entry["backup"],
                    dst_fd,
                    dest_rel,
                )
                if backup_state is not None:
                    expected_backup = original
                    if original is None:
                        marker = entry["marker"].encode("ascii")
                        expected_backup = _FileState(
                            0o600,
                            hashlib.sha256(marker).digest(),
                        )
                    if backup_state != expected_backup:
                        raise PublishError(_UNSAFE_TRANSACTION)
                    os.unlink(entry["backup"], dir_fd=dst_fd)
                    publisher._fsync_dir(dst_fd)
        self._remove_journal_files()

    def mark_committed(self) -> dict[str, Any]:
        if self.journal is None:
            raise PublishError(_UNSAFE_TRANSACTION)
        committed = dict(self.journal)
        committed["phase"] = "committed"
        self._write(committed)
        return committed


def run_transaction(publishers: tuple[Publisher, ...]) -> int:
    """Publish profiles with a durable, common-parent transaction journal."""
    if not publishers:
        raise ValueError("at least one publisher is required")
    transaction: _DurableTransaction | None = None
    journal: dict[str, Any] | None = None
    committed = False

    def commit_may_be_durable() -> bool:
        return committed or bool(
            transaction is not None
            and transaction.journal is not None
            and transaction.journal.get("phase") == "committed"
        )

    try:
        transaction = _DurableTransaction(publishers)
        for publisher in publishers:
            publisher.open_roots()
            publisher.inspect_dirs()

        existing = transaction.load()
        if existing is not None:
            journal = existing
            if existing["phase"] == "committed":
                transaction.recover_committed(existing)
                return 0
            transaction.recover_precommit(existing)
            journal = None
            for publisher in publishers:
                publisher.close()
                publisher.open_roots()
                publisher.inspect_dirs()

        # Recover only the former pid-scoped format before creating a new
        # journal. Durable transaction backups are handled exclusively above.
        for publisher in publishers:
            publisher._sweep_stale_rollback_slots()
        for publisher in publishers:
            publisher.close()
            publisher.open_roots()
            publisher.inspect_dirs()

        journal = transaction.build()
        transaction._write(journal)
        transaction.bind(journal)
        for publisher in publishers:
            publisher.ensure_dirs()
            publisher.validate_targets()
        for publisher in publishers:
            publisher.publish(retain_rollback=True)
        journal = transaction.mark_committed()
        committed = True
        transaction.recover_committed(journal)
    except UnsafeTarget as exc:
        if commit_may_be_durable():
            sys.stderr.write(
                "error: engineering control-plane transaction committed; "
                "cleanup requires operator recovery\n"
            )
            return 1
        if transaction is not None and journal is not None:
            try:
                transaction.recover_precommit(journal)
            except (OSError, PublishError, UnsafeTarget):
                sys.stderr.write(
                    "error: failed to publish engineering control plane; "
                    "recovery incomplete; rollback state was preserved for operator recovery\n"
                )
                return 1
        sys.stderr.write(
            "error: engineering control-plane destination is unsafe: "
            f"{exc.label} {exc.reason}\n"
        )
        return 1
    except (OSError, PublishError):
        if commit_may_be_durable():
            sys.stderr.write(
                "error: engineering control-plane transaction committed; "
                "cleanup requires operator recovery\n"
            )
            return 1
        if transaction is not None and journal is not None:
            try:
                transaction.recover_precommit(journal)
            except (OSError, PublishError, UnsafeTarget):
                sys.stderr.write(
                    "error: failed to publish engineering control plane; "
                    "recovery incomplete; rollback state was preserved for operator recovery\n"
                )
                return 1
        sys.stderr.write(
            "error: failed to publish engineering control plane; "
            "rolled back to the pre-refresh state\n"
        )
        return 1
    except BaseException as exc:
        if commit_may_be_durable() or transaction is None or journal is None:
            raise
        try:
            transaction.recover_precommit(journal)
        except (OSError, PublishError, UnsafeTarget) as recovery_exc:
            raise RecoveryError(["durable transaction recovery failed"]) from recovery_exc
        raise
    finally:
        for publisher in publishers:
            publisher.close()
        if transaction is not None:
            transaction.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Publish the engineering control plane transactionally.",
    )
    parser.add_argument("dest", help="trusted engineering profile root")
    parser.add_argument("staging", help="staging directory holding validated outputs")
    parser.add_argument(
        "--profile-kind",
        choices=tuple(PROFILE_SKILLS),
        default="engineering",
        help="controlled profile manifest to publish",
    )
    parser.add_argument(
        "--with-config",
        action="store_true",
        help="also publish the migrated config.yaml",
    )
    parser.add_argument(
        "--paired-ops-dest",
        help="trusted engineering-ops profile root for a two-profile transaction",
    )
    parser.add_argument(
        "--paired-ops-staging",
        help="engineering-ops staging directory for a two-profile transaction",
    )
    args = parser.parse_args(argv)
    publisher = Publisher(
        args.dest,
        args.staging,
        args.with_config,
        profile_kind=args.profile_kind,
    )
    paired = (args.paired_ops_dest, args.paired_ops_staging)
    if any(paired):
        if not all(paired):
            parser.error("both --paired-ops-dest and --paired-ops-staging are required")
        if args.profile_kind != "engineering":
            parser.error("paired publication requires --profile-kind engineering")
        operations = Publisher(
            args.paired_ops_dest,
            args.paired_ops_staging,
            False,
            profile_kind="engineering-ops",
        )
        return run_transaction((publisher, operations))
    return publisher.run()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(errno.EINTR) from None
