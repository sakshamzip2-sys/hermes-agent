#!/usr/bin/env python3
"""Install the deploy control plane from one exact Git commit."""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import sys
from pathlib import Path


DEFAULT_VERSIONS_ROOT = Path("/opt/opencomputer/deploy-controls")
DEFAULT_CURRENT_LINK = Path("/opt/opencomputer/deploy-control")
INSTALLER_SOURCE = "scripts/eng_deploy_control_install.py"
GIT_BIN = Path("/usr/bin/git")
_TRUSTED_GIT_OPTIONS = (
    "--no-replace-objects",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
)
_DIR_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_FILE_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
CONTROL_FILES = {
    "eng_deploy": ("scripts/eng_deploy", 0o555),
    "eng_deploy.sh": ("scripts/eng_deploy.sh", 0o555),
    "eng_deploy_release.py": ("scripts/eng_deploy_release.py", 0o444),
    "eng_release_manifest.py": ("scripts/eng_release_manifest.py", 0o444),
    "eng_deploy_sign_approval.py": ("scripts/eng_deploy_sign_approval.py", 0o444),
    "agent_install.sh": ("scripts/agent_install.sh", 0o555),
    "agent_factory_publish.py": ("scripts/agent_factory_publish.py", 0o444),
    "agent_factory_verify.sh": ("scripts/agent_factory_verify.sh", 0o555),
    "factory-keys.yaml": ("profile_templates/engineering-ops/factory-keys.yaml", 0o444),
    "using-your-skills.md": ("scripts/agent_factory_golden/using-your-skills.md", 0o444),
    "self-evolution-loop.md": ("scripts/agent_factory_golden/self-evolution-loop.md", 0o444),
}


def _git_env() -> dict[str, str]:
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(
        {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_OPTIONAL_LOCKS": "0",
        }
    )
    return environment


def _run_git(args: list[str], **kwargs) -> subprocess.CompletedProcess:
    if "env" in kwargs:
        raise TypeError("Git trust-boundary environment is fixed")
    return subprocess.run(
        [os.fspath(GIT_BIN), *_TRUSTED_GIT_OPTIONS, *args],
        check=True,
        stdin=subprocess.DEVNULL,
        env=_git_env(),
        **kwargs,
    )


def _git_bytes(repo: Path, commit: str, source: str) -> bytes:
    return _run_git(
        ["-C", os.fspath(repo), "show", f"{commit}:{source}"],
        capture_output=True,
    ).stdout


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _verify_running_installer(repo: Path, commit: str) -> None:
    if not sys.flags.isolated:
        raise ValueError("installer must run with isolated Python (-I)")
    running = Path(__file__).resolve(strict=True).read_bytes()
    committed = _git_bytes(repo, commit, INSTALLER_SOURCE)
    if running != committed:
        raise ValueError("running installer does not match the exact requested commit")


def _validate_directory_metadata(metadata: os.stat_result, path: Path, *, leaf: bool = True) -> None:
    if not stat.S_ISDIR(metadata.st_mode):
        raise ValueError(f"unsafe destination ancestor is not a directory: {path}")
    if metadata.st_uid not in {0, os.geteuid()}:  # windows-footgun: ok - POSIX control install
        raise ValueError(f"unsafe destination directory owner: {path}")
    writable = metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
    trusted_sticky_ancestor = (
        not leaf and metadata.st_uid == 0 and bool(metadata.st_mode & stat.S_ISVTX)
    )
    if writable and not trusted_sticky_ancestor:
        raise ValueError(f"unsafe writable destination directory: {path}")


def _open_trusted_directory(path: Path, *, create: bool) -> tuple[int, Path]:
    absolute = Path(os.path.abspath(os.path.expanduser(os.fspath(path))))
    components = absolute.parts[1:]
    current_path = Path(absolute.anchor)
    current_fd = os.open(absolute.anchor, _DIR_FLAGS)
    try:
        _validate_directory_metadata(os.fstat(current_fd), current_path, leaf=not components)
        for index, component in enumerate(components):
            next_path = current_path / component
            try:
                next_fd = os.open(component, _DIR_FLAGS, dir_fd=current_fd)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(component, 0o755, dir_fd=current_fd)
                os.fsync(current_fd)
                next_fd = os.open(component, _DIR_FLAGS, dir_fd=current_fd)
            except OSError as exc:
                if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                    raise ValueError(f"unsafe symlink destination ancestor: {next_path}") from exc
                raise
            try:
                _validate_directory_metadata(
                    os.fstat(next_fd), next_path, leaf=index == len(components) - 1
                )
            except BaseException:
                os.close(next_fd)
                raise
            os.close(current_fd)
            current_fd = next_fd
            current_path = next_path
        return current_fd, absolute
    except BaseException:
        os.close(current_fd)
        raise


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write while publishing deploy control")
        view = view[written:]


def _write_file_at(directory_fd: int, name: str, data: bytes, mode: int) -> None:
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(name, flags, mode, dir_fd=directory_fd)
    try:
        _write_all(fd, data)
        os.fchmod(fd, mode)
        os.fsync(fd)
    finally:
        os.close(fd)


def _read_file_at(directory_fd: int, name: str, *, mode: int) -> bytes:
    fd = os.open(name, _FILE_FLAGS, dir_fd=directory_fd)
    try:
        metadata = os.fstat(fd)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()  # windows-footgun: ok - POSIX control install
            or stat.S_IMODE(metadata.st_mode) != mode
        ):
            raise ValueError(f"unsafe installed control file: {name}")
        chunks: list[bytes] = []
        while chunk := os.read(fd, 1024 * 1024):
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _manifest_bytes(commit: str, files: dict[str, tuple[str, int, bytes]]) -> bytes:
    manifest = {
        "schema_version": 1,
        "git_commit": commit,
        "factory_policy_version": 1,
        "files": {name: _sha256(data) for name, (_source, _mode, data) in files.items()},
    }
    return (json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


def _validate_release(
    versions_fd: int,
    commit: str,
    files: dict[str, tuple[str, int, bytes]],
) -> None:
    release_fd = os.open(commit, _DIR_FLAGS, dir_fd=versions_fd)
    try:
        metadata = os.fstat(release_fd)
        if (
            metadata.st_uid != os.geteuid()  # windows-footgun: ok - POSIX control install
            or stat.S_IMODE(metadata.st_mode) != 0o555
        ):
            raise ValueError("installed control version has unsafe ownership or mode")
        expected_names = {*files, "control-manifest.json"}
        if set(os.listdir(release_fd)) != expected_names:
            raise ValueError("installed control version has unexpected files")
        for name, (_source, mode, data) in files.items():
            if _read_file_at(release_fd, name, mode=mode) != data:
                raise ValueError(f"installed control file does not match commit: {name}")
        if _read_file_at(release_fd, "control-manifest.json", mode=0o444) != _manifest_bytes(
            commit, files
        ):
            raise ValueError("installed control manifest does not match commit")
        os.fsync(release_fd)
    finally:
        os.close(release_fd)


def _remove_prepared(directory_fd: int, name: str) -> None:
    try:
        prepared_fd = os.open(name, _DIR_FLAGS, dir_fd=directory_fd)
    except FileNotFoundError:
        return
    try:
        os.fchmod(prepared_fd, 0o700)
        for entry in os.listdir(prepared_fd):
            os.unlink(entry, dir_fd=prepared_fd)
    finally:
        os.close(prepared_fd)
    os.rmdir(name, dir_fd=directory_fd)


def _publish_release(
    versions_fd: int,
    commit: str,
    files: dict[str, tuple[str, int, bytes]],
) -> None:
    prepared_name = f".{commit}.{os.getpid()}.{secrets.token_hex(8)}"
    os.mkdir(prepared_name, 0o700, dir_fd=versions_fd)
    prepared_fd = os.open(prepared_name, _DIR_FLAGS, dir_fd=versions_fd)
    published = False
    try:
        for name, (_source, mode, data) in files.items():
            _write_file_at(prepared_fd, name, data, mode)
        _write_file_at(
            prepared_fd,
            "control-manifest.json",
            _manifest_bytes(commit, files),
            0o444,
        )
        os.fchmod(prepared_fd, 0o555)
        os.fsync(prepared_fd)
        os.rename(prepared_name, commit, src_dir_fd=versions_fd, dst_dir_fd=versions_fd)
        published = True
        os.fsync(versions_fd)
    finally:
        os.close(prepared_fd)
        if not published:
            _remove_prepared(versions_fd, prepared_name)


def _current_link_target(parent_fd: int, name: str) -> str | None:
    try:
        metadata = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISLNK(metadata.st_mode) or metadata.st_uid != os.geteuid():  # windows-footgun: ok - POSIX control install
        raise ValueError("current deploy-control path is not a trusted symlink")
    return os.readlink(name, dir_fd=parent_fd)


def _release_exists(versions_fd: int, commit: str) -> bool:
    try:
        metadata = os.stat(commit, dir_fd=versions_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(metadata.st_mode):
        raise ValueError("installed control version path is not a directory")
    return True


def _atomic_symlink_at(target: Path, parent_fd: int, name: str) -> None:
    temporary = f".{name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    try:
        os.symlink(os.fspath(target), temporary, dir_fd=parent_fd)
        os.rename(temporary, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        os.fsync(parent_fd)
    finally:
        try:
            os.unlink(temporary, dir_fd=parent_fd)
        except FileNotFoundError:
            pass


def install_control(
    *, repo: Path, commit: str, versions_root: Path, current_link: Path
) -> Path:
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("commit must be a full lowercase Git SHA")
    repo = repo.resolve(strict=True)
    observed = _run_git(
        [
            "-C",
            os.fspath(repo),
            "rev-parse",
            f"{commit}^{{commit}}",
        ],
        capture_output=True,
        text=True,
    ).stdout.strip()
    if observed != commit:
        raise ValueError("commit did not resolve exactly")
    files = {
        name: (source, mode, _git_bytes(repo, commit, source))
        for name, (source, mode) in CONTROL_FILES.items()
    }
    versions_fd, trusted_versions_root = _open_trusted_directory(versions_root, create=True)
    current_fd = -1
    try:
        current_fd, trusted_current_parent = _open_trusted_directory(
            current_link.parent, create=True
        )
        current_name = current_link.name
        if current_name in {"", ".", ".."}:
            raise ValueError("current deploy-control link name is invalid")
        release = trusted_versions_root / commit
        if _release_exists(versions_fd, commit):
            _validate_release(versions_fd, commit, files)
            if _current_link_target(current_fd, current_name) == os.fspath(release):
                os.fsync(current_fd)
                return release
        else:
            _publish_release(versions_fd, commit, files)
            _validate_release(versions_fd, commit, files)
        os.fsync(versions_fd)
        _atomic_symlink_at(release, current_fd, current_name)
        if _current_link_target(current_fd, current_name) != os.fspath(release):
            raise RuntimeError("current deploy-control link did not publish atomically")
        return release
    finally:
        if current_fd >= 0:
            os.close(current_fd)
        os.close(versions_fd)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--versions-root", default=DEFAULT_VERSIONS_ROOT, type=Path)
    parser.add_argument("--current-link", default=DEFAULT_CURRENT_LINK, type=Path)
    return parser


def _targets_production_path(candidate: Path, expected: Path) -> bool:
    normalized = Path(os.path.abspath(os.fspath(candidate)))
    return (
        normalized == expected
        or normalized.resolve(strict=False) == expected.resolve(strict=False)
    )


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if os.geteuid() != 0 and (  # windows-footgun: ok - POSIX control install
        _targets_production_path(args.versions_root, DEFAULT_VERSIONS_ROOT)
        or _targets_production_path(args.current_link, DEFAULT_CURRENT_LINK)
    ):
        raise SystemExit("deploy-control: production installation requires root")
    try:
        _verify_running_installer(args.repo.resolve(strict=True), args.commit)
        release = install_control(
            repo=args.repo,
            commit=args.commit,
            versions_root=args.versions_root,
            current_link=args.current_link,
        )
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"deploy-control: install failed: {exc}", file=sys.stderr)
        return 1
    print(f"deploy-control: INSTALLED commit={args.commit} path={release}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
