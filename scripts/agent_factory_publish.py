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
import tempfile
import uuid
from pathlib import Path


SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")


def fail(message: str) -> None:
    raise SystemExit(f"agent_factory_publish.py: {message}")


def require_owned_directory(path: Path, *, create: bool = False) -> Path:
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    metadata = path.lstat()
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or stat.S_ISLNK(metadata.st_mode)
        or metadata.st_uid != os.geteuid()  # windows-footgun: ok - POSIX publisher
        or metadata.st_mode & 0o022
    ):
        fail(f"unsafe publication directory: {path}")
    return path


def fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def fsync_tree(root: Path) -> None:
    for directory, _subdirs, files in os.walk(root):
        current = Path(directory)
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
    temporary = destination.parent / f".{destination.name}.link.{uuid.uuid4().hex}"
    os.symlink(target, temporary)
    try:
        os.replace(temporary, destination)
        fsync_directory(destination.parent)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def load_index(path: Path) -> dict[str, object]:
    if not path.exists():
        return {}
    metadata = path.lstat()
    if (
        not stat.S_ISREG(metadata.st_mode)
        or stat.S_ISLNK(metadata.st_mode)
        or metadata.st_uid != os.geteuid()  # windows-footgun: ok - POSIX publisher
        or stat.S_IMODE(metadata.st_mode) != 0o600
        or metadata.st_nlink != 1
    ):
        fail("shared factory index metadata is unsafe")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        backup = path.with_name(path.name + ".corrupt")
        shutil.copy2(path, backup)
        fail(f"shared factory index is corrupt; preserved copy: {error}")
    if not isinstance(value, dict):
        fail("shared factory index is not an object")
    return value


def write_json_atomic(path: Path, value: object, mode: int = 0o600) -> None:
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, mode)
        payload = (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")
        os.write(descriptor, payload)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    try:
        os.replace(temporary, path)
        fsync_directory(path.parent)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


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


def copy_release(args: argparse.Namespace, release_root: Path) -> Path:
    release_id = f"{args.content_hash.removeprefix('sha256:')[:16]}-{uuid.uuid4().hex}"
    temporary = release_root / f".release-{uuid.uuid4().hex}"
    final = release_root / release_id
    temporary.mkdir(mode=0o700)
    try:
        shutil.copytree(args.cli, temporary / "profile", symlinks=False)
        shutil.copytree(args.gateway, temporary / "gateway", symlinks=False)
        shutil.copytree(args.skills, temporary / "skills", symlinks=False)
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
        os.replace(temporary, final)
        fsync_directory(release_root)
        return final
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True)
        raise


def publish(args: argparse.Namespace) -> None:
    home = Path(args.home).resolve(strict=True)
    for name in ("profiles", "agent-profiles", "skills", "agents"):
        require_owned_directory(home / name, create=True)
    state_root = require_owned_directory(home / ".agent-factory", create=True)
    lock_path = state_root / "publication.lock"
    lock_descriptor = os.open(
        lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600
    )
    try:
        metadata = os.fstat(lock_descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()  # windows-footgun: ok - POSIX publisher
            or stat.S_IMODE(metadata.st_mode) != 0o600
            or metadata.st_nlink != 1
        ):
            fail("publication lock metadata is unsafe")
        fcntl.flock(lock_descriptor, fcntl.LOCK_EX)

        agents = home / "agents"
        index_path = agents / ".factory-manifest.json"
        index = load_index(index_path)
        release_root = require_owned_directory(
            home / "agent-releases" / args.slug, create=True
        )
        current = release_root / "current"

        if args.action == "revoke":
            if os.path.lexists(current):
                if not current.is_symlink():
                    fail("release current pointer is unsafe")
                current.unlink()
                fsync_directory(release_root)
            for destination, target in public_links(home, args.slug):
                if os.path.lexists(destination):
                    if not destination.is_symlink() or os.readlink(destination) != target:
                        fail(f"refusing to remove unsafe publication path: {destination}")
                    destination.unlink()
                    fsync_directory(destination.parent)
            index.pop(args.slug, None)
            write_json_atomic(index_path, index)
            shutil.rmtree(release_root)
            fsync_directory(release_root.parent)
            return

        fresh = not os.path.lexists(current)
        if not fresh:
            if not current.is_symlink():
                fail("release current pointer is unsafe")
            current_target = os.readlink(current)
            if "/" in current_target or current_target.startswith("."):
                fail("release current pointer target is unsafe")
            require_owned_directory(release_root / current_target)
        ensure_public_links(home, args.slug, fresh=fresh)
        new_release = copy_release(args, release_root)
        # Every active artifact resolves through this one atomic switch.
        atomic_symlink(new_release.name, current)

        entry = json.loads((new_release / "manifest-entry.json").read_text(encoding="utf-8"))
        index[args.slug] = entry
        write_json_atomic(index_path, index)

        for child in release_root.iterdir():
            if child.name in {"current", new_release.name}:
                continue
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
        fsync_directory(release_root)
    finally:
        os.close(lock_descriptor)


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
