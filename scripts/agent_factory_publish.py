#!/usr/bin/python3 -I
"""Atomically activate or revoke one manufactured-agent release."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import stat
import uuid
from pathlib import Path


SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
RELEASE_RE = re.compile(r"[0-9a-f]{16}-[0-9a-f]{32}")
TRANSACTION_NAME = "publication-transaction.json"


def fail(message: str) -> None:
    raise SystemExit(f"agent_factory_publish.py: {message}")


def require_owned_directory(path: Path, *, create: bool = False) -> Path:
    if create:
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
    metadata = path.lstat()
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or stat.S_ISLNK(metadata.st_mode)
        or metadata.st_uid != os.geteuid()  # windows-footgun: ok - POSIX publisher
        or metadata.st_mode & 0o022
    ):
        fail(f"unsafe publication directory: {path}")
    return path


def open_owned_directory(path: Path) -> int:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    metadata = os.fstat(descriptor)
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != os.geteuid()  # windows-footgun: ok - POSIX publisher
        or metadata.st_mode & 0o022
    ):
        os.close(descriptor)
        fail(f"unsafe publication directory: {path}")
    return descriptor


def fsync_directory(path: Path) -> None:
    descriptor = open_owned_directory(path)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def fsync_tree(root: Path) -> None:
    for directory, subdirectories, files in os.walk(root, followlinks=False):
        current = Path(directory)
        for name in subdirectories:
            path = current / name
            if path.is_symlink():
                fail(f"release contains a symlink: {path}")
        for name in files:
            path = current / name
            if path.is_symlink():
                fail(f"release contains a symlink: {path}")
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        fsync_directory(current)


def atomic_symlink(target: str, destination: Path) -> None:
    parent_descriptor = open_owned_directory(destination.parent)
    temporary_name = f".{destination.name}.link.{uuid.uuid4().hex}"
    try:
        os.symlink(target, temporary_name, dir_fd=parent_descriptor)
        os.replace(
            temporary_name,
            destination.name,
            src_dir_fd=parent_descriptor,
            dst_dir_fd=parent_descriptor,
        )
        os.fsync(parent_descriptor)
    finally:
        try:
            os.unlink(temporary_name, dir_fd=parent_descriptor)
        except FileNotFoundError:
            pass
        os.close(parent_descriptor)


def unlink_file(path: Path, *, missing_ok: bool = False) -> None:
    parent_descriptor = open_owned_directory(path.parent)
    try:
        try:
            os.unlink(path.name, dir_fd=parent_descriptor)
        except FileNotFoundError:
            if not missing_ok:
                raise
        os.fsync(parent_descriptor)
    finally:
        os.close(parent_descriptor)


def read_regular_file(
    path: Path, *, mode: int = 0o600, missing_ok: bool = False
) -> bytes | None:
    parent_descriptor = open_owned_directory(path.parent)
    try:
        try:
            descriptor = os.open(
                path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent_descriptor
            )
        except FileNotFoundError:
            if missing_ok:
                return None
            raise
        try:
            metadata = os.fstat(descriptor)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.geteuid()  # windows-footgun: ok
                or stat.S_IMODE(metadata.st_mode) != mode
                or metadata.st_nlink != 1
            ):
                fail(f"unsafe publication file metadata: {path}")
            chunks: list[bytes] = []
            while chunk := os.read(descriptor, 65536):
                chunks.append(chunk)
            return b"".join(chunks)
        finally:
            os.close(descriptor)
    finally:
        os.close(parent_descriptor)


def load_index(path: Path) -> dict[str, object]:
    payload = read_regular_file(path, missing_ok=True)
    if payload is None:
        return {}
    try:
        value = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        backup = path.with_name(path.name + ".corrupt")
        write_bytes_atomic(backup, payload)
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


def write_bytes_atomic(path: Path, payload: bytes, mode: int = 0o600) -> None:
    parent_descriptor = open_owned_directory(path.parent)
    temporary_name = f".{path.name}.{uuid.uuid4().hex}"
    try:
        descriptor = os.open(
            temporary_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            mode,
            dir_fd=parent_descriptor,
        )
        try:
            os.fchmod(descriptor, mode)
            write_all(descriptor, payload)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.replace(
            temporary_name,
            path.name,
            src_dir_fd=parent_descriptor,
            dst_dir_fd=parent_descriptor,
        )
        os.fsync(parent_descriptor)
    finally:
        try:
            os.unlink(temporary_name, dir_fd=parent_descriptor)
        except FileNotFoundError:
            pass
        os.close(parent_descriptor)


def write_json_atomic(path: Path, value: object, mode: int = 0o600) -> None:
    payload = (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")
    write_bytes_atomic(path, payload, mode)


def reject_staged_symlinks(path: Path, *, expect_directory: bool) -> None:
    metadata = path.lstat()
    expected = stat.S_ISDIR(metadata.st_mode) if expect_directory else stat.S_ISREG(
        metadata.st_mode
    )
    if stat.S_ISLNK(metadata.st_mode) or not expected:
        fail(f"unsafe staged publication path: {path}")
    if not expect_directory:
        return
    for directory, subdirectories, files in os.walk(path, followlinks=False):
        for name in (*subdirectories, *files):
            child = Path(directory) / name
            child_metadata = child.lstat()
            if stat.S_ISLNK(child_metadata.st_mode):
                fail(f"staged publication contains a symlink: {child}")
            if not (
                stat.S_ISDIR(child_metadata.st_mode)
                or stat.S_ISREG(child_metadata.st_mode)
            ):
                fail(f"staged publication contains a special file: {child}")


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


def ensure_public_links(home: Path, slug: str, *, fresh: bool) -> None:
    for destination, target in public_links(home, slug):
        if os.path.lexists(destination):
            if not destination.is_symlink() or os.readlink(destination) != target:
                fail(
                    "legacy or unsafe publication path requires explicit migration: "
                    f"{destination}"
                )
            continue
        if not fresh:
            fail(f"managed publication link is missing: {destination}")
        atomic_symlink(target, destination)


def copy_release(
    args: argparse.Namespace, release_root: Path
) -> tuple[Path, dict[str, object]]:
    reject_staged_symlinks(Path(args.cli), expect_directory=True)
    reject_staged_symlinks(Path(args.gateway), expect_directory=True)
    reject_staged_symlinks(Path(args.skills), expect_directory=True)
    reject_staged_symlinks(Path(args.card), expect_directory=False)
    release_id = f"{args.content_hash.removeprefix('sha256:')[:16]}-{uuid.uuid4().hex}"
    temporary = release_root / f".release-{uuid.uuid4().hex}"
    final = release_root / release_id
    temporary.mkdir(mode=0o700)
    try:
        # Preserve a raced-in source symlink so fsync_tree rejects it; never dereference it.
        shutil.copytree(args.cli, temporary / "profile", symlinks=True)
        shutil.copytree(args.gateway, temporary / "gateway", symlinks=True)
        shutil.copytree(args.skills, temporary / "skills", symlinks=True)
        shutil.copy2(args.card, temporary / "card.md", follow_symlinks=False)
        write_json_atomic(
            temporary / "manifest-entry.json",
            {
                "content_hash": args.content_hash,
                "approval_task": args.approval_task,
                "sandbox": args.sandbox,
                "installed_at": args.installed_at,
            },
        )
        fsync_tree(temporary)
        entry = read_manifest_entry(
            temporary / "manifest-entry.json", expected=args
        )
        release_root_descriptor = open_owned_directory(release_root)
        try:
            os.replace(
                temporary.name,
                final.name,
                src_dir_fd=release_root_descriptor,
                dst_dir_fd=release_root_descriptor,
            )
            os.fsync(release_root_descriptor)
        finally:
            os.close(release_root_descriptor)
        fsync_directory(release_root)
        return final, entry
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True)
        raise


def _fault_injection_point(_name: str) -> None:
    """Overridden by tests to simulate process death between durable steps."""


def transaction_path(state_root: Path) -> Path:
    return state_root / TRANSACTION_NAME


def write_transaction(state_root: Path, transaction: dict[str, object]) -> None:
    write_json_atomic(transaction_path(state_root), transaction)


def load_transaction(state_root: Path) -> dict[str, object] | None:
    payload = read_regular_file(transaction_path(state_root), missing_ok=True)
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
    if action not in {"publish", "revoke"} or not isinstance(
        slug, str
    ) or not SLUG_RE.fullmatch(slug):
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


def ensure_safe_current(current: Path) -> str | None:
    parent_descriptor = open_owned_directory(current.parent)
    try:
        try:
            metadata = os.stat(
                current.name, dir_fd=parent_descriptor, follow_symlinks=False
            )
        except FileNotFoundError:
            return None
        if not stat.S_ISLNK(metadata.st_mode):
            fail("release current pointer is unsafe")
        target = os.readlink(current.name, dir_fd=parent_descriptor)
        if not RELEASE_RE.fullmatch(target):
            fail("release current pointer target is unsafe")
        return target
    finally:
        os.close(parent_descriptor)


def apply_publish_transaction(
    home: Path, state_root: Path, transaction: dict[str, object]
) -> None:
    slug = str(transaction["slug"])
    release_target = str(transaction["release_target"])
    entry = validate_manifest_entry(transaction["entry"])
    agents = require_owned_directory(home / "agents")
    releases = require_owned_directory(home / "agent-releases")
    release_root = require_owned_directory(releases / slug)
    release = require_owned_directory(release_root / release_target)
    persisted_entry = read_manifest_entry(release / "manifest-entry.json")
    if persisted_entry != entry:
        fail("transaction manifest does not match its completed release")

    current = release_root / "current"
    fresh = ensure_safe_current(current) is None
    ensure_public_links(home, slug, fresh=fresh)

    index_path = agents / ".factory-manifest.json"
    index = load_index(index_path)
    index[slug] = entry
    write_json_atomic(index_path, index)
    _fault_injection_point("after_index")

    atomic_symlink(release_target, current)
    _fault_injection_point("after_current")

    unlink_file(transaction_path(state_root))
    cleanup_superseded_releases(release_root, release_target)


def apply_revoke_transaction(
    home: Path, state_root: Path, transaction: dict[str, object]
) -> None:
    slug = str(transaction["slug"])
    releases = require_owned_directory(home / "agent-releases")
    release_root = releases / slug
    if os.path.lexists(release_root):
        require_owned_directory(release_root)
        current = release_root / "current"
        ensure_safe_current(current)
        unlink_file(current, missing_ok=True)
    _fault_injection_point("after_current")

    agents = require_owned_directory(home / "agents")
    index_path = agents / ".factory-manifest.json"
    index = load_index(index_path)
    index.pop(slug, None)
    write_json_atomic(index_path, index)
    _fault_injection_point("after_index")

    for destination, target in public_links(home, slug):
        if os.path.lexists(destination):
            if not destination.is_symlink() or os.readlink(destination) != target:
                fail(f"refusing to remove unsafe publication path: {destination}")
            unlink_file(destination)
    if os.path.lexists(release_root):
        shutil.rmtree(release_root)
        fsync_directory(releases)
    unlink_file(transaction_path(state_root))


def recover_pending_transaction(home: Path, state_root: Path) -> None:
    transaction = load_transaction(state_root)
    if transaction is None:
        return
    if transaction["action"] == "publish":
        apply_publish_transaction(home, state_root, transaction)
    else:
        apply_revoke_transaction(home, state_root, transaction)


def cleanup_superseded_releases(release_root: Path, active_name: str) -> None:
    for child in release_root.iterdir():
        if child.name in {"current", active_name}:
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
    fsync_directory(release_root)


def publish(args: argparse.Namespace) -> None:
    requested_home = Path(args.home)
    if requested_home.is_symlink():
        fail("publication home must not be a symlink")
    home = requested_home.resolve(strict=True)
    require_owned_directory(home)
    for name in ("profiles", "agent-profiles", "skills", "agents"):
        require_owned_directory(home / name, create=True)
    state_root = require_owned_directory(home / ".agent-factory", create=True)
    lock_path = state_root / "publication.lock"
    state_descriptor = -1
    lock_descriptor = -1
    try:
        # Concurrent first-use can transiently return ENOENT inside the newly
        # created state directory. Re-open and revalidate it before retrying;
        # never fall back to a path-based lock.
        for attempt in range(3):
            state_descriptor = open_owned_directory(state_root)
            try:
                lock_descriptor = os.open(
                    lock_path.name,
                    os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=state_descriptor,
                )
                break
            except FileNotFoundError:
                os.close(state_descriptor)
                state_descriptor = -1
                if attempt == 2:
                    raise
                require_owned_directory(state_root)
        if lock_descriptor < 0:
            fail("publication lock could not be opened")
        try:
            metadata = os.fstat(lock_descriptor)
            path_metadata = os.stat(
                lock_path.name, dir_fd=state_descriptor, follow_symlinks=False
            )
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.geteuid()  # windows-footgun: ok
                or stat.S_IMODE(metadata.st_mode) != 0o600
                or metadata.st_nlink != 1
                or (metadata.st_dev, metadata.st_ino)
                != (path_metadata.st_dev, path_metadata.st_ino)
            ):
                fail("publication lock metadata is unsafe")
            fcntl.flock(lock_descriptor, fcntl.LOCK_EX)

            require_owned_directory(home)
            recover_pending_transaction(home, state_root)

            agents = home / "agents"
            require_owned_directory(agents)
            releases = require_owned_directory(home / "agent-releases", create=True)
            release_root = require_owned_directory(releases / args.slug, create=True)
            current = release_root / "current"

            if args.action == "revoke":
                transaction = {
                    "schema_version": 1,
                    "action": "revoke",
                    "slug": args.slug,
                }
                write_transaction(state_root, transaction)
                _fault_injection_point("after_transaction")
                apply_revoke_transaction(home, state_root, transaction)
                return

            fresh = ensure_safe_current(current) is None
            if not fresh:
                current_target = ensure_safe_current(current)
                assert current_target is not None
                require_owned_directory(release_root / current_target)
                ensure_public_links(home, args.slug, fresh=False)
            new_release, entry = copy_release(args, release_root)
            transaction = {
                "schema_version": 1,
                "action": "publish",
                "slug": args.slug,
                "release_target": new_release.name,
                "entry": entry,
            }
            write_transaction(state_root, transaction)
            _fault_injection_point("after_transaction")
            apply_publish_transaction(home, state_root, transaction)
        finally:
            os.close(lock_descriptor)
            lock_descriptor = -1
    finally:
        if lock_descriptor >= 0:
            os.close(lock_descriptor)
        if state_descriptor >= 0:
            os.close(state_descriptor)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--action", choices=("install", "update", "revoke"), required=True)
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
        if not all(required) or not re.fullmatch(r"sha256:[0-9a-f]{64}", args.content_hash):
            fail("install/update publication arguments are incomplete")
        for value in (args.cli, args.gateway, args.skills, args.card):
            path = Path(value)
            if not path.is_absolute() or path.is_symlink() or not path.exists():
                fail(f"unsafe staged publication path: {path}")
    return args


if __name__ == "__main__":
    publish(parse_args())
