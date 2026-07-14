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
import hashlib
import os
import stat
import sys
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

    def ensure_dirs(self) -> None:
        """Ensure every directory in :data:`DIRECTORIES`, pinning each ancestor.

        Because the list is parents-first and each validated handle is cached,
        the only unvalidated component at each step is the leaf name; a symlink
        planted at any depth is caught when that depth's own entry is processed.
        """
        for relpath in self.directories:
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

    def _create_absence_marker(self, name: str, parent_fd: int) -> None:
        """Persist that a target did not exist before publication."""
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | _O_CLOEXEC
        fd = os.open(name, flags, 0o600, dir_fd=parent_fd)
        try:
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
            parent_fd = self._dest_fds[parent_rel]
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
            original = (
                self._file_state(dst_name, dst_fd, dest_rel)
                if target_exists
                else None
            )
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
                self._create_absence_marker(backup, dst_fd)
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

    def run(self) -> int:
        """Execute all phases, printing a stable error and rolling back on failure."""
        return run_transaction((self,))


def run_transaction(publishers: tuple[Publisher, ...]) -> int:
    """Publish one or more profiles as one rollback unit.

    All profiles are opened and validated before the first publication. Each
    publication retains its rollback slots until every publication succeeds;
    only then are all journals committed. Failure rolls every profile back,
    including directories and leaves that were absent before the transaction.
    """
    if not publishers:
        raise ValueError("at least one publisher is required")
    committed = False

    def recover() -> list[str]:
        errors: list[str] = []
        for publisher in reversed(publishers):
            try:
                publisher.rollback()
            except RecoveryError as exc:
                errors.extend(exc.errors)
        return errors

    def report_recovery_failure(errors: list[str]) -> None:
        sys.stderr.write(
            "error: failed to publish engineering control plane; "
            f"recovery incomplete ({len(errors)} restore errors); "
            "rollback state was preserved for operator recovery\n"
        )

    try:
        for publisher in publishers:
            publisher.prepare()
        for publisher in publishers:
            publisher.publish(retain_rollback=True)
        # Snapshot every journal while all publishers remain rollback-capable.
        # The single assignment below is the coordinator-owned logical commit;
        # after it, an interrupt must never roll back only part of the pair.
        journals = tuple(
            (publisher, publisher._seal_commit()) for publisher in publishers
        )
        committed = True
        for publisher, journal in journals:
            publisher._cleanup_commit(journal)
        for publisher in publishers:
            publisher._journal.clear()
    except UnsafeTarget as exc:
        if committed:
            raise
        recovery_errors = recover()
        if recovery_errors:
            report_recovery_failure(recovery_errors)
            return 1
        sys.stderr.write(
            "error: engineering control-plane destination is unsafe: "
            f"{exc.label} {exc.reason}\n"
        )
        return 1
    except (OSError, PublishError):
        if committed:
            raise
        recovery_errors = recover()
        if recovery_errors:
            report_recovery_failure(recovery_errors)
            return 1
        sys.stderr.write(
            "error: failed to publish engineering control plane; "
            "rolled back to the pre-refresh state\n"
        )
        return 1
    except BaseException as exc:
        if committed:
            raise
        recovery_errors = recover()
        if recovery_errors:
            raise RecoveryError(recovery_errors) from exc
        raise
    finally:
        for publisher in publishers:
            publisher.close()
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
