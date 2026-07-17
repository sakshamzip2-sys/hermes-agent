#!/usr/bin/python3 -I
"""Atomically activate or revoke one manufactured-agent release.

All mutable publication paths are reached from a pinned home directory with
openat-style operations. A same-UID process may rename entries, but it cannot
redirect this publisher through a substituted ancestor or symlink.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import stat
import uuid
from pathlib import Path


SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
RELEASE_RE = re.compile(r"[0-9a-f]{16}-[0-9a-f]{32}")
TRANSACTION_NAME = "publication-transaction.json"
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | _O_CLOEXEC


def fail(message: str) -> None:
    raise SystemExit(f"agent_factory_publish.py: {message}")


def _safe_components(path: str) -> tuple[str, ...]:
    components = tuple(part for part in path.split("/") if part)
    if any(part in {".", ".."} for part in components):
        fail(f"unsafe publication path: {path}")
    return components


def _open_absolute_directory(path: Path) -> int:
    absolute = os.path.abspath(os.fspath(path))
    descriptor = os.open("/", _DIR_FLAGS)
    try:
        for component in _safe_components(absolute):
            child = os.open(component, _DIR_FLAGS, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _open_absolute_parent(path: Path) -> tuple[int, str]:
    absolute = os.path.abspath(os.fspath(path))
    name = os.path.basename(absolute)
    if not name or name in {".", ".."}:
        fail(f"unsafe publication path: {path}")
    return _open_absolute_directory(Path(os.path.dirname(absolute))), name


def _validate_owned_directory(descriptor: int, label: object) -> None:
    metadata = os.fstat(descriptor)
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != os.geteuid()  # windows-footgun: ok - POSIX publisher
        or metadata.st_mode & 0o022
    ):
        fail(f"unsafe publication directory: {label}")


def require_owned_directory(path: Path, *, create: bool = False) -> Path:
    parent_descriptor = -1
    if create:
        parent_descriptor, name = _open_absolute_parent(path)
        try:
            try:
                os.mkdir(name, 0o700, dir_fd=parent_descriptor)
                os.fsync(parent_descriptor)
            except FileExistsError:
                pass
        finally:
            os.close(parent_descriptor)
    descriptor = open_owned_directory(path)
    os.close(descriptor)
    return path


def open_owned_directory(path: Path) -> int:
    descriptor = _open_absolute_directory(path)
    try:
        _validate_owned_directory(descriptor, path)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


class PinnedHome:
    """Pinned descriptor graph for one publication invocation."""

    def __init__(self, path: Path) -> None:
        self.path = Path(os.path.abspath(os.fspath(path)))
        self._fds: dict[str, int] = {}
        self._closed = False
        try:
            home_fd = _open_absolute_directory(self.path)
        except OSError:
            fail(f"unsafe publication directory: {path}")
        try:
            _validate_owned_directory(home_fd, path)
        except BaseException:
            os.close(home_fd)
            raise
        self._fds[""] = home_fd
        root_metadata = os.fstat(home_fd)
        self._root_identity = (root_metadata.st_dev, root_metadata.st_ino)

    def __enter__(self) -> PinnedHome:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for descriptor in reversed(tuple(self._fds.values())):
            os.close(descriptor)

    def directory(self, relpath: str, *, create: bool = False) -> int:
        relpath = relpath.strip("/")
        if relpath in self._fds:
            return self._fds[relpath]
        components = _safe_components(relpath)
        if not components:
            return self._fds[""]
        parent_rel = "/".join(components[:-1])
        name = components[-1]
        parent_fd = self.directory(parent_rel, create=create)
        try:
            descriptor = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
        except FileNotFoundError:
            if not create:
                raise
            try:
                os.mkdir(name, 0o700, dir_fd=parent_fd)
                os.fsync(parent_fd)
            except FileExistsError:
                pass
            try:
                descriptor = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
            except OSError:
                fail(f"unsafe publication directory: {self.path / relpath}")
        except OSError:
            fail(f"unsafe publication directory: {self.path / relpath}")
        try:
            _validate_owned_directory(descriptor, self.path / relpath)
        except BaseException:
            os.close(descriptor)
            raise
        self._fds[relpath] = descriptor
        return descriptor

    def optional_directory(self, relpath: str) -> int | None:
        try:
            return self.directory(relpath)
        except FileNotFoundError:
            return None

    def assert_pinned(self, relpath: str = "") -> None:
        """Fail if any cached entry in the requested chain was substituted."""
        if relpath == "":
            try:
                replacement = _open_absolute_directory(self.path)
            except OSError:
                fail("publication home changed during publication")
            try:
                metadata = os.fstat(replacement)
                if (metadata.st_dev, metadata.st_ino) != self._root_identity:
                    fail("publication home changed during publication")
            finally:
                os.close(replacement)
            return

        components = _safe_components(relpath)
        for index, name in enumerate(components):
            current_rel = "/".join(components[: index + 1])
            descriptor = self._fds.get(current_rel)
            if descriptor is None:
                fail(f"publication directory is not pinned: {current_rel}")
            parent_rel = "/".join(components[:index])
            parent_fd = self._fds[parent_rel]
            try:
                linked = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            except OSError:
                fail(f"publication directory changed during publication: {current_rel}")
            opened = os.fstat(descriptor)
            if not stat.S_ISDIR(linked.st_mode) or (linked.st_dev, linked.st_ino) != (
                opened.st_dev,
                opened.st_ino,
            ):
                fail(f"publication directory changed during publication: {current_rel}")


def _fsync_tree_fd(root_fd: int, label: str) -> None:
    for name in os.listdir(root_fd):
        metadata = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
        child_label = f"{label}/{name}"
        if stat.S_ISLNK(metadata.st_mode):
            fail(f"release contains a symlink: {child_label}")
        if stat.S_ISDIR(metadata.st_mode):
            child_fd = os.open(name, _DIR_FLAGS, dir_fd=root_fd)
            try:
                _fsync_tree_fd(child_fd, child_label)
            finally:
                os.close(child_fd)
            continue
        if not stat.S_ISREG(metadata.st_mode):
            fail(f"release contains a special file: {child_label}")
        descriptor = os.open(name, _FILE_FLAGS, dir_fd=root_fd)
        try:
            opened = os.fstat(descriptor)
            if not stat.S_ISREG(opened.st_mode):
                fail(f"release contains a special file: {child_label}")
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    os.fsync(root_fd)


def fsync_directory(path: Path) -> None:
    descriptor = open_owned_directory(path)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def fsync_tree(root: Path) -> None:
    descriptor = open_owned_directory(root)
    try:
        _fsync_tree_fd(descriptor, os.fspath(root))
    finally:
        os.close(descriptor)


def _atomic_symlink_at(parent_fd: int, name: str, target: str) -> None:
    temporary_name = f".{name}.link.{uuid.uuid4().hex}"
    try:
        os.symlink(target, temporary_name, dir_fd=parent_fd)
        os.rename(
            temporary_name,
            name,
            src_dir_fd=parent_fd,
            dst_dir_fd=parent_fd,
        )
        os.fsync(parent_fd)
    finally:
        try:
            os.unlink(temporary_name, dir_fd=parent_fd)
        except FileNotFoundError:
            pass


def atomic_symlink(target: str, destination: Path) -> None:
    parent_descriptor, name = _open_absolute_parent(destination)
    try:
        _validate_owned_directory(parent_descriptor, destination.parent)
        _atomic_symlink_at(parent_descriptor, name, target)
    finally:
        os.close(parent_descriptor)


def _unlink_at(
    parent_fd: int, name: str, *, missing_ok: bool = False, sync: bool = True
) -> None:
    try:
        os.unlink(name, dir_fd=parent_fd)
    except FileNotFoundError:
        if not missing_ok:
            raise
    if sync:
        os.fsync(parent_fd)


def unlink_file(path: Path, *, missing_ok: bool = False) -> None:
    parent_descriptor, name = _open_absolute_parent(path)
    try:
        _validate_owned_directory(parent_descriptor, path.parent)
        _unlink_at(parent_descriptor, name, missing_ok=missing_ok)
    finally:
        os.close(parent_descriptor)


def _read_regular_file_at(
    parent_fd: int,
    name: str,
    label: object,
    *,
    mode: int = 0o600,
    missing_ok: bool = False,
) -> bytes | None:
    try:
        descriptor = os.open(name, _FILE_FLAGS, dir_fd=parent_fd)
    except FileNotFoundError:
        if missing_ok:
            return None
        raise
    try:
        metadata = os.fstat(descriptor)
        linked = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()  # windows-footgun: ok
            or stat.S_IMODE(metadata.st_mode) != mode
            or metadata.st_nlink != 1
            or (metadata.st_dev, metadata.st_ino) != (linked.st_dev, linked.st_ino)
        ):
            fail(f"unsafe publication file metadata: {label}")
        chunks: list[bytes] = []
        while chunk := os.read(descriptor, 65536):
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def read_regular_file(
    path: Path, *, mode: int = 0o600, missing_ok: bool = False
) -> bytes | None:
    parent_descriptor, name = _open_absolute_parent(path)
    try:
        _validate_owned_directory(parent_descriptor, path.parent)
        return _read_regular_file_at(
            parent_descriptor, name, path, mode=mode, missing_ok=missing_ok
        )
    finally:
        os.close(parent_descriptor)


def _load_index_at(agents_fd: int) -> dict[str, object]:
    payload = _read_regular_file_at(
        agents_fd, ".factory-manifest.json", "shared factory index", missing_ok=True
    )
    if payload is None:
        return {}
    try:
        value = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        _write_bytes_atomic_at(
            agents_fd, ".factory-manifest.json.corrupt", payload, mode=0o600
        )
        fail(f"shared factory index is corrupt; preserved copy: {error}")
    if not isinstance(value, dict):
        fail("shared factory index is not an object")
    return value


def load_index(path: Path) -> dict[str, object]:
    payload = read_regular_file(path, missing_ok=True)
    if payload is None:
        return {}
    try:
        value = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        write_bytes_atomic(path.with_name(path.name + ".corrupt"), payload)
        fail(f"shared factory index is corrupt; preserved copy: {error}")
    if not isinstance(value, dict):
        fail("shared factory index is not an object")
    return value


def write_all(descriptor: int, payload: bytes) -> None:
    offset = 0
    while offset < len(payload):
        written = os.write(descriptor, payload[offset:])
        if written <= 0:
            raise OSError("short write made no progress")
        offset += written


def _write_bytes_atomic_at(
    parent_fd: int, name: str, payload: bytes, mode: int = 0o600
) -> None:
    temporary_name = f".{name}.{uuid.uuid4().hex}"
    try:
        descriptor = os.open(
            temporary_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | _O_CLOEXEC,
            mode,
            dir_fd=parent_fd,
        )
        try:
            os.fchmod(descriptor, mode)
            write_all(descriptor, payload)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.rename(
            temporary_name,
            name,
            src_dir_fd=parent_fd,
            dst_dir_fd=parent_fd,
        )
        os.fsync(parent_fd)
    finally:
        try:
            os.unlink(temporary_name, dir_fd=parent_fd)
        except FileNotFoundError:
            pass


def write_bytes_atomic(path: Path, payload: bytes, mode: int = 0o600) -> None:
    parent_descriptor, name = _open_absolute_parent(path)
    try:
        _validate_owned_directory(parent_descriptor, path.parent)
        _write_bytes_atomic_at(parent_descriptor, name, payload, mode)
    finally:
        os.close(parent_descriptor)


def _write_json_atomic_at(
    parent_fd: int, name: str, value: object, mode: int = 0o600
) -> None:
    payload = (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")
    _write_bytes_atomic_at(parent_fd, name, payload, mode)


def write_json_atomic(path: Path, value: object, mode: int = 0o600) -> None:
    payload = (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")
    write_bytes_atomic(path, payload, mode)


def _open_staged_directory(path: Path) -> int:
    try:
        descriptor = _open_absolute_directory(path)
    except OSError:
        fail(f"unsafe staged publication path: {path}")
    metadata = os.fstat(descriptor)
    if not stat.S_ISDIR(metadata.st_mode):
        os.close(descriptor)
        fail(f"unsafe staged publication path: {path}")
    return descriptor


def _open_staged_file(path: Path) -> int:
    parent_fd, name = _open_absolute_parent(path)
    try:
        descriptor = os.open(name, _FILE_FLAGS, dir_fd=parent_fd)
    except OSError:
        os.close(parent_fd)
        fail(f"unsafe staged publication path: {path}")
    os.close(parent_fd)
    metadata = os.fstat(descriptor)
    if not stat.S_ISREG(metadata.st_mode):
        os.close(descriptor)
        fail(f"unsafe staged publication path: {path}")
    return descriptor


def reject_staged_symlinks(path: Path, *, expect_directory: bool) -> None:
    descriptor = (
        _open_staged_directory(path) if expect_directory else _open_staged_file(path)
    )
    try:
        if expect_directory:
            _validate_source_tree(descriptor, os.fspath(path))
    finally:
        os.close(descriptor)


def _validate_source_tree(source_fd: int, label: str) -> None:
    for name in os.listdir(source_fd):
        metadata = os.stat(name, dir_fd=source_fd, follow_symlinks=False)
        child_label = f"{label}/{name}"
        if stat.S_ISLNK(metadata.st_mode):
            fail(f"staged publication contains a symlink: {child_label}")
        if stat.S_ISDIR(metadata.st_mode):
            child_fd = os.open(name, _DIR_FLAGS, dir_fd=source_fd)
            try:
                _validate_source_tree(child_fd, child_label)
            finally:
                os.close(child_fd)
        elif not stat.S_ISREG(metadata.st_mode):
            fail(f"staged publication contains a special file: {child_label}")


def validate_manifest_entry(
    value: object, *, expected: argparse.Namespace | None = None
) -> dict[str, object]:
    if not isinstance(value, dict) or set(value) != {
        "content_hash",
        "approval_task",
        "sandbox",
        "installed_at",
    }:
        fail("release manifest entry has an invalid schema")
    if not isinstance(value["content_hash"], str) or not re.fullmatch(
        r"sha256:[0-9a-f]{64}", value["content_hash"]
    ):
        fail("release manifest entry has an invalid content hash")
    if not isinstance(value["approval_task"], str) or not value["approval_task"]:
        fail("release manifest entry has an invalid approval task")
    if not isinstance(value["sandbox"], bool):
        fail("release manifest entry has an invalid sandbox flag")
    if not isinstance(value["installed_at"], str) or not value["installed_at"]:
        fail("release manifest entry has an invalid installation timestamp")
    if expected is not None:
        expected_value = {
            "content_hash": expected.content_hash,
            "approval_task": expected.approval_task,
            "sandbox": expected.sandbox,
            "installed_at": expected.installed_at,
        }
        if value != expected_value:
            fail("release manifest entry does not match the approved publication")
    return value


def _read_manifest_entry_at(
    parent_fd: int, *, expected: argparse.Namespace | None = None
) -> dict[str, object]:
    payload = _read_regular_file_at(
        parent_fd, "manifest-entry.json", "release manifest entry"
    )
    assert payload is not None
    try:
        value = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        fail("release manifest entry is not valid UTF-8 JSON")
    return validate_manifest_entry(value, expected=expected)


def read_manifest_entry(
    path: Path, *, expected: argparse.Namespace | None = None
) -> dict[str, object]:
    payload = read_regular_file(path)
    assert payload is not None
    try:
        value = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        fail("release manifest entry is not valid UTF-8 JSON")
    return validate_manifest_entry(value, expected=expected)


def public_links(home: Path, slug: str) -> tuple[tuple[Path, str], ...]:
    release_prefix = f"../agent-releases/{slug}/current"
    return (
        (home / "profiles" / slug, f"{release_prefix}/profile"),
        (home / "agent-profiles" / slug, f"{release_prefix}/gateway"),
        (home / "skills" / slug, f"{release_prefix}/skills"),
        (home / "agents" / f"{slug}.md", f"{release_prefix}/card.md"),
        (
            home / "agents" / f"{slug}.factory.json",
            f"{release_prefix}/manifest-entry.json",
        ),
    )


def _public_link_entries(slug: str) -> tuple[tuple[str, str, str], ...]:
    release_prefix = f"../agent-releases/{slug}/current"
    return (
        ("profiles", slug, f"{release_prefix}/profile"),
        ("agent-profiles", slug, f"{release_prefix}/gateway"),
        ("skills", slug, f"{release_prefix}/skills"),
        ("agents", f"{slug}.md", f"{release_prefix}/card.md"),
        (
            "agents",
            f"{slug}.factory.json",
            f"{release_prefix}/manifest-entry.json",
        ),
    )


def _ensure_public_links(tree: PinnedHome, slug: str, *, fresh: bool) -> None:
    for parent_rel, name, target in _public_link_entries(slug):
        tree.assert_pinned(parent_rel)
        parent_fd = tree.directory(parent_rel)
        try:
            metadata = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            if not fresh:
                fail(
                    f"managed publication link is missing: {tree.path / parent_rel / name}"
                )
            _atomic_symlink_at(parent_fd, name, target)
            continue
        if (
            not stat.S_ISLNK(metadata.st_mode)
            or os.readlink(name, dir_fd=parent_fd) != target
        ):
            fail(
                "legacy or unsafe publication path requires explicit migration: "
                f"{tree.path / parent_rel / name}"
            )


def ensure_public_links(home: Path, slug: str, *, fresh: bool) -> None:
    with PinnedHome(home) as tree:
        for parent_rel, _name, _target in _public_link_entries(slug):
            tree.directory(parent_rel)
        _ensure_public_links(tree, slug, fresh=fresh)


def _copy_file(source_fd: int, destination_fd: int, name: str, mode: int) -> None:
    output_fd = os.open(
        name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | _O_CLOEXEC,
        mode,
        dir_fd=destination_fd,
    )
    try:
        os.fchmod(output_fd, mode)
        while chunk := os.read(source_fd, 1024 * 1024):
            write_all(output_fd, chunk)
        os.fsync(output_fd)
    finally:
        os.close(output_fd)


def _copy_directory_contents(source_fd: int, destination_fd: int, label: str) -> None:
    for name in sorted(os.listdir(source_fd)):
        metadata = os.stat(name, dir_fd=source_fd, follow_symlinks=False)
        child_label = f"{label}/{name}"
        if stat.S_ISLNK(metadata.st_mode):
            fail(f"staged publication contains a symlink: {child_label}")
        mode = stat.S_IMODE(metadata.st_mode)
        if stat.S_ISDIR(metadata.st_mode):
            source_child = os.open(name, _DIR_FLAGS, dir_fd=source_fd)
            try:
                os.mkdir(name, mode, dir_fd=destination_fd)
                destination_child = os.open(name, _DIR_FLAGS, dir_fd=destination_fd)
                try:
                    os.fchmod(destination_child, mode)
                    _copy_directory_contents(
                        source_child, destination_child, child_label
                    )
                    os.fsync(destination_child)
                finally:
                    os.close(destination_child)
            finally:
                os.close(source_child)
            continue
        if not stat.S_ISREG(metadata.st_mode):
            fail(f"staged publication contains a special file: {child_label}")
        source_file = os.open(name, _FILE_FLAGS, dir_fd=source_fd)
        try:
            opened = os.fstat(source_file)
            if not stat.S_ISREG(opened.st_mode):
                fail(f"staged publication contains a special file: {child_label}")
            _copy_file(source_file, destination_fd, name, mode)
        finally:
            os.close(source_file)


def _copy_directory(source_path: Path, destination_fd: int, name: str) -> None:
    source_fd = _open_staged_directory(source_path)
    try:
        source_mode = stat.S_IMODE(os.fstat(source_fd).st_mode)
        os.mkdir(name, source_mode, dir_fd=destination_fd)
        child_fd = os.open(name, _DIR_FLAGS, dir_fd=destination_fd)
        try:
            os.fchmod(child_fd, source_mode)
            _copy_directory_contents(source_fd, child_fd, os.fspath(source_path))
            os.fsync(child_fd)
        finally:
            os.close(child_fd)
    finally:
        os.close(source_fd)


def _copy_single_file(source_path: Path, destination_fd: int, name: str) -> None:
    source_fd = _open_staged_file(source_path)
    try:
        mode = stat.S_IMODE(os.fstat(source_fd).st_mode)
        _copy_file(source_fd, destination_fd, name, mode)
    finally:
        os.close(source_fd)


def _remove_tree_at(parent_fd: int, name: str, label: str) -> None:
    descriptor = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    try:
        for child in os.listdir(descriptor):
            metadata = os.stat(child, dir_fd=descriptor, follow_symlinks=False)
            child_label = f"{label}/{child}"
            if stat.S_ISDIR(metadata.st_mode):
                _remove_tree_at(descriptor, child, child_label)
            elif stat.S_ISREG(metadata.st_mode):
                _unlink_at(descriptor, child, sync=False)
            else:
                fail(f"refusing to remove unsafe publication path: {child_label}")
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.rmdir(name, dir_fd=parent_fd)
    os.fsync(parent_fd)


def _copy_release(
    args: argparse.Namespace, tree: PinnedHome, release_root_rel: str
) -> tuple[str, dict[str, object]]:
    release_root_fd = tree.directory(release_root_rel)
    release_id = f"{args.content_hash.removeprefix('sha256:')[:16]}-{uuid.uuid4().hex}"
    temporary_name = f".release-{uuid.uuid4().hex}"
    os.mkdir(temporary_name, 0o700, dir_fd=release_root_fd)
    temporary_fd = os.open(temporary_name, _DIR_FLAGS, dir_fd=release_root_fd)
    renamed = False
    try:
        _copy_directory(Path(args.cli), temporary_fd, "profile")
        _copy_directory(Path(args.gateway), temporary_fd, "gateway")
        _copy_directory(Path(args.skills), temporary_fd, "skills")
        _copy_single_file(Path(args.card), temporary_fd, "card.md")
        _write_json_atomic_at(
            temporary_fd,
            "manifest-entry.json",
            {
                "content_hash": args.content_hash,
                "approval_task": args.approval_task,
                "sandbox": args.sandbox,
                "installed_at": args.installed_at,
            },
        )
        _fsync_tree_fd(temporary_fd, temporary_name)
        entry = _read_manifest_entry_at(temporary_fd, expected=args)
        _fault_injection_point("before_release_commit")
        tree.assert_pinned(release_root_rel)
        os.rename(
            temporary_name,
            release_id,
            src_dir_fd=release_root_fd,
            dst_dir_fd=release_root_fd,
        )
        renamed = True
        os.fsync(release_root_fd)
        return release_id, entry
    except BaseException:
        if not renamed:
            try:
                _remove_tree_at(release_root_fd, temporary_name, temporary_name)
            except FileNotFoundError:
                pass
        raise
    finally:
        os.close(temporary_fd)


def copy_release(
    args: argparse.Namespace, release_root: Path
) -> tuple[Path, dict[str, object]]:
    """Compatibility wrapper for callers that publish into an existing root."""
    absolute_root = Path(os.path.abspath(os.fspath(release_root)))
    releases = absolute_root.parent
    if releases.name != "agent-releases" or not SLUG_RE.fullmatch(absolute_root.name):
        fail(f"unsafe publication directory: {release_root}")
    home = releases.parent
    with PinnedHome(home) as tree:
        release_root_rel = f"agent-releases/{absolute_root.name}"
        tree.directory("agent-releases")
        tree.directory(release_root_rel)
        release_name, entry = _copy_release(args, tree, release_root_rel)
        return absolute_root / release_name, entry


def _fault_injection_point(_name: str) -> None:
    """Overridden by tests to simulate process death between durable steps."""


def _transaction_payload(state_fd: int) -> dict[str, object] | None:
    payload = _read_regular_file_at(
        state_fd, TRANSACTION_NAME, "publication transaction", missing_ok=True
    )
    if payload is None:
        return None
    try:
        value = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        fail("publication transaction is corrupt")
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        fail("publication transaction has an invalid schema")
    action = value.get("action")
    slug = value.get("slug")
    if (
        action not in {"publish", "revoke"}
        or not isinstance(slug, str)
        or not SLUG_RE.fullmatch(slug)
    ):
        fail("publication transaction has invalid routing fields")
    expected_keys = {"schema_version", "action", "slug"}
    if action == "publish":
        expected_keys |= {"release_target", "entry"}
        target = value.get("release_target")
        if not isinstance(target, str) or not RELEASE_RE.fullmatch(target):
            fail("publication transaction has an invalid release target")
        validate_manifest_entry(value.get("entry"))
    if set(value) != expected_keys:
        fail("publication transaction has unexpected fields")
    return value


def transaction_path(state_root: Path) -> Path:
    return state_root / TRANSACTION_NAME


def write_transaction(state_root: Path, transaction: dict[str, object]) -> None:
    write_json_atomic(transaction_path(state_root), transaction)


def load_transaction(state_root: Path) -> dict[str, object] | None:
    state_fd = open_owned_directory(state_root)
    try:
        return _transaction_payload(state_fd)
    finally:
        os.close(state_fd)


def _safe_current_at(release_root_fd: int) -> str | None:
    try:
        metadata = os.stat("current", dir_fd=release_root_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISLNK(metadata.st_mode):
        fail("release current pointer is unsafe")
    target = os.readlink("current", dir_fd=release_root_fd)
    if not RELEASE_RE.fullmatch(target):
        fail("release current pointer target is unsafe")
    return target


def ensure_safe_current(current: Path) -> str | None:
    parent_fd, name = _open_absolute_parent(current)
    try:
        if name != "current":
            fail("release current pointer is unsafe")
        return _safe_current_at(parent_fd)
    finally:
        os.close(parent_fd)


def _cleanup_superseded_releases_at(
    release_root_fd: int, active_name: str, label: str
) -> None:
    for name in os.listdir(release_root_fd):
        if name in {"current", active_name}:
            continue
        metadata = os.stat(name, dir_fd=release_root_fd, follow_symlinks=False)
        if stat.S_ISDIR(metadata.st_mode):
            _remove_tree_at(release_root_fd, name, f"{label}/{name}")
        else:
            fail(f"refusing to remove unsafe publication path: {label}/{name}")
    os.fsync(release_root_fd)


def cleanup_superseded_releases(release_root: Path, active_name: str) -> None:
    descriptor = open_owned_directory(release_root)
    try:
        _cleanup_superseded_releases_at(
            descriptor, active_name, os.fspath(release_root)
        )
    finally:
        os.close(descriptor)


def _apply_publish_transaction(
    tree: PinnedHome, state_fd: int, transaction: dict[str, object]
) -> None:
    slug = str(transaction["slug"])
    release_target = str(transaction["release_target"])
    entry = validate_manifest_entry(transaction["entry"])
    agents_fd = tree.directory("agents")
    release_root_rel = f"agent-releases/{slug}"
    release_root_fd = tree.directory(release_root_rel)
    release_fd = tree.directory(f"{release_root_rel}/{release_target}")
    persisted_entry = _read_manifest_entry_at(release_fd)
    if persisted_entry != entry:
        fail("transaction manifest does not match its completed release")

    fresh = _safe_current_at(release_root_fd) is None
    _fault_injection_point("before_public_links")
    tree.assert_pinned("")
    _ensure_public_links(tree, slug, fresh=fresh)

    tree.assert_pinned("agents")
    index = _load_index_at(agents_fd)
    index[slug] = entry
    _write_json_atomic_at(agents_fd, ".factory-manifest.json", index)
    _fault_injection_point("after_index")

    tree.assert_pinned(release_root_rel)
    _atomic_symlink_at(release_root_fd, "current", release_target)
    _fault_injection_point("after_current")

    tree.assert_pinned(".agent-factory")
    _unlink_at(state_fd, TRANSACTION_NAME)
    _cleanup_superseded_releases_at(
        release_root_fd, release_target, os.fspath(tree.path / release_root_rel)
    )


def apply_publish_transaction(
    home: Path, state_root: Path, transaction: dict[str, object]
) -> None:
    del state_root
    with PinnedHome(home) as tree:
        state_fd = tree.directory(".agent-factory")
        _apply_publish_transaction(tree, state_fd, transaction)


def _apply_revoke_transaction(
    tree: PinnedHome, state_fd: int, transaction: dict[str, object]
) -> None:
    slug = str(transaction["slug"])
    releases_fd = tree.directory("agent-releases")
    release_root_rel = f"agent-releases/{slug}"
    release_root_fd = tree.optional_directory(release_root_rel)
    if release_root_fd is not None:
        _safe_current_at(release_root_fd)
        tree.assert_pinned(release_root_rel)
        _unlink_at(release_root_fd, "current", missing_ok=True)
    _fault_injection_point("after_current")

    agents_fd = tree.directory("agents")
    tree.assert_pinned("agents")
    index = _load_index_at(agents_fd)
    index.pop(slug, None)
    _write_json_atomic_at(agents_fd, ".factory-manifest.json", index)
    _fault_injection_point("after_index")

    for parent_rel, name, target in _public_link_entries(slug):
        parent_fd = tree.directory(parent_rel)
        tree.assert_pinned(parent_rel)
        try:
            metadata = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if (
            not stat.S_ISLNK(metadata.st_mode)
            or os.readlink(name, dir_fd=parent_fd) != target
        ):
            fail(
                "refusing to remove unsafe publication path: "
                f"{tree.path / parent_rel / name}"
            )
        _unlink_at(parent_fd, name)
    if release_root_fd is not None:
        tree.assert_pinned(release_root_rel)
        _remove_tree_at(releases_fd, slug, os.fspath(tree.path / release_root_rel))
    tree.assert_pinned(".agent-factory")
    _unlink_at(state_fd, TRANSACTION_NAME)


def apply_revoke_transaction(
    home: Path, state_root: Path, transaction: dict[str, object]
) -> None:
    del state_root
    with PinnedHome(home) as tree:
        state_fd = tree.directory(".agent-factory")
        _apply_revoke_transaction(tree, state_fd, transaction)


def _recover_pending_transaction(tree: PinnedHome, state_fd: int) -> None:
    transaction = _transaction_payload(state_fd)
    if transaction is None:
        return
    if transaction["action"] == "publish":
        _apply_publish_transaction(tree, state_fd, transaction)
    else:
        _apply_revoke_transaction(tree, state_fd, transaction)


def recover_pending_transaction(home: Path, state_root: Path) -> None:
    del state_root
    with PinnedHome(home) as tree:
        state_fd = tree.directory(".agent-factory")
        for relpath in ("profiles", "agent-profiles", "skills", "agents"):
            tree.directory(relpath)
        tree.directory("agent-releases")
        _recover_pending_transaction(tree, state_fd)


def publish(args: argparse.Namespace) -> None:
    if not SLUG_RE.fullmatch(args.slug):
        fail("invalid slug")
    with PinnedHome(Path(args.home)) as tree:
        for relpath in ("profiles", "agent-profiles", "skills", "agents"):
            tree.directory(relpath, create=True)
        state_fd = tree.directory(".agent-factory", create=True)
        lock_descriptor = -1
        for attempt in range(3):
            try:
                lock_descriptor = os.open(
                    "publication.lock",
                    os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | _O_CLOEXEC,
                    0o600,
                    dir_fd=state_fd,
                )
                break
            except FileNotFoundError:
                if attempt == 2:
                    raise
        if lock_descriptor < 0:
            fail("publication lock could not be opened")
        try:
            metadata = os.fstat(lock_descriptor)
            linked = os.stat("publication.lock", dir_fd=state_fd, follow_symlinks=False)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.geteuid()  # windows-footgun: ok
                or stat.S_IMODE(metadata.st_mode) != 0o600
                or metadata.st_nlink != 1
                or (metadata.st_dev, metadata.st_ino) != (linked.st_dev, linked.st_ino)
            ):
                fail("publication lock metadata is unsafe")
            fcntl.flock(lock_descriptor, fcntl.LOCK_EX)

            tree.assert_pinned("")
            _recover_pending_transaction(tree, state_fd)
            agents_fd = tree.directory("agents")
            del agents_fd
            tree.directory("agent-releases", create=True)
            release_root_rel = f"agent-releases/{args.slug}"
            release_root_fd = tree.directory(release_root_rel, create=True)

            if args.action == "revoke":
                transaction = {
                    "schema_version": 1,
                    "action": "revoke",
                    "slug": args.slug,
                }
                tree.assert_pinned(".agent-factory")
                _write_json_atomic_at(state_fd, TRANSACTION_NAME, transaction)
                _fault_injection_point("after_transaction")
                _apply_revoke_transaction(tree, state_fd, transaction)
                return

            fresh = _safe_current_at(release_root_fd) is None
            if not fresh:
                current_target = _safe_current_at(release_root_fd)
                assert current_target is not None
                tree.directory(f"{release_root_rel}/{current_target}")
                _ensure_public_links(tree, args.slug, fresh=False)
            new_release, entry = _copy_release(args, tree, release_root_rel)
            transaction = {
                "schema_version": 1,
                "action": "publish",
                "slug": args.slug,
                "release_target": new_release,
                "entry": entry,
            }
            tree.assert_pinned(".agent-factory")
            _write_json_atomic_at(state_fd, TRANSACTION_NAME, transaction)
            _fault_injection_point("after_transaction")
            _apply_publish_transaction(tree, state_fd, transaction)
        finally:
            os.close(lock_descriptor)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--action", choices=("install", "update", "revoke"), required=True
    )
    parser.add_argument("--home", required=True)
    parser.add_argument("--slug", required=True)
    parser.add_argument("--cli")
    parser.add_argument("--gateway")
    parser.add_argument("--skills")
    parser.add_argument("--card")
    parser.add_argument("--content-hash")
    parser.add_argument("--approval-task")
    parser.add_argument("--installed-at")
    parser.add_argument("--sandbox", action="store_true")
    args = parser.parse_args()
    if not SLUG_RE.fullmatch(args.slug):
        fail("invalid slug")
    if args.action != "revoke":
        required = (
            args.cli,
            args.gateway,
            args.skills,
            args.card,
            args.content_hash,
            args.approval_task,
            args.installed_at,
        )
        if not all(required) or not re.fullmatch(
            r"sha256:[0-9a-f]{64}", args.content_hash
        ):
            fail("install/update publication arguments are incomplete")
        for value in (args.cli, args.gateway, args.skills, args.card):
            path = Path(value)
            if not path.is_absolute() or path.is_symlink() or not path.exists():
                fail(f"unsafe staged publication path: {path}")
    return args


if __name__ == "__main__":
    publish(parse_args())
