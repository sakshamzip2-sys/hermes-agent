#!/usr/bin/env python3
"""Install one reproducible wheel as an atomic, health-verified Maya release."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path


def _effective_uid() -> int:
    getter = getattr(os, "geteuid", None)
    if getter is None:
        raise RuntimeError("atomic release installation requires a POSIX effective UID")
    return int(getter())


def _run(args: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(args, check=True, stdin=subprocess.DEVNULL, **kwargs)


def _sha256(path: Path) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode):
            raise RuntimeError("artifact is not a regular file")
        digest = hashlib.sha256()
        with os.fdopen(fd, "rb", closefd=False) as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    finally:
        os.close(fd)


def _assert_secure_owned_path(path: Path, *, directory: bool) -> os.stat_result:
    metadata = os.lstat(path)
    expected_type = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected_type(metadata.st_mode):
        raise RuntimeError(f"unsafe deployment path type: {path}")
    if metadata.st_uid != _effective_uid():
        raise RuntimeError(f"deployment path is not owned by the deploy principal: {path}")
    if metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise RuntimeError(f"deployment path is group/world writable: {path}")
    return metadata


@contextlib.contextmanager
def _deployment_lock(path: Path):
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != _effective_uid():
            raise RuntimeError("deployment lock ownership or type is unsafe")
        if metadata.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise RuntimeError("deployment lock permissions are unsafe")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _copy_approved_artifact(source: Path, destination: Path, expected: str) -> None:
    source_fd = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        metadata = os.fstat(source_fd)
        if not stat.S_ISREG(metadata.st_mode):
            raise RuntimeError("approved artifact is not a regular file")
        if metadata.st_uid != _effective_uid() or metadata.st_mode & (
            stat.S_IWGRP | stat.S_IWOTH
        ):
            raise RuntimeError("approved artifact ownership or mode is unsafe")
        destination_fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)
        try:
            digest = hashlib.sha256()
            while chunk := os.read(source_fd, 1024 * 1024):
                digest.update(chunk)
                view = memoryview(chunk)
                while view:
                    written = os.write(destination_fd, view)
                    if written <= 0:
                        raise RuntimeError("short write while pinning approved artifact")
                    view = view[written:]
            os.fsync(destination_fd)
        finally:
            os.close(destination_fd)
    finally:
        os.close(source_fd)
    if digest.hexdigest() != expected:
        raise RuntimeError("artifact changed while it was pinned for deployment")


def _build_from_commit(repo: Path, commit: str, source_venv: Path, output: Path) -> Path:
    worktree = output.parent / "source"
    output.mkdir(mode=0o700)
    _run(["git", "-C", os.fspath(repo), "cat-file", "-e", f"{commit}^{{commit}}"])
    _run(["git", "-C", os.fspath(repo), "worktree", "add", "--detach", os.fspath(worktree), commit])
    try:
        epoch = _run(
            ["git", "-C", os.fspath(repo), "show", "-s", "--format=%ct", commit],
            capture_output=True,
            text=True,
        ).stdout.strip()
        env = {
            **os.environ,
            "SOURCE_DATE_EPOCH": epoch,
            "UV_OFFLINE": "1",
            "UV_NO_PROGRESS": "1",
            "PYTHONHASHSEED": "0",
        }
        _run(
            [
                os.fspath(source_venv / "bin" / "uv"),
                "build",
                "--wheel",
                "--no-build-isolation",
                "--offline",
                "--python",
                os.fspath(source_venv / "bin" / "python"),
                "--out-dir",
                os.fspath(output),
                os.fspath(worktree),
            ],
            env=env,
        )
        wheels = list(output.glob("*.whl"))
        if len(wheels) != 1:
            raise RuntimeError(f"reproducible build produced {len(wheels)} wheels")
        return wheels[0]
    finally:
        _run(
            ["git", "-C", os.fspath(repo), "worktree", "remove", "--force", os.fspath(worktree)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def _write_identity(python: Path, commit: str) -> None:
    code = """
import os, sys, sysconfig, tempfile
from pathlib import Path
target = Path(sysconfig.get_paths()["purelib"]) / ".hermes_build_sha"
fd, temporary = tempfile.mkstemp(prefix=".hermes_build_sha.", dir=target.parent)
try:
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(sys.argv[1] + "\\n"); handle.flush(); os.fsync(handle.fileno())
    os.chmod(temporary, 0o444); os.replace(temporary, target)
finally:
    if os.path.exists(temporary): os.unlink(temporary)
"""
    _run([os.fspath(python), "-c", code, commit])


def _probe(url: str, commit: str | None, attempts: int = 6) -> bool:
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(url, timeout=10) as response:
                payload = json.load(response)
            if response.status == 200 and payload.get("status") == "ok":
                if commit is None or payload.get("git_commit") == commit:
                    return True
        except Exception:
            pass
        if attempt + 1 < attempts:
            time.sleep(10)
    return False


def _atomic_symlink(target: Path, link: Path) -> None:
    temporary = link.with_name(f".{link.name}.{os.getpid()}.tmp")
    with contextlib.suppress(FileNotFoundError):
        temporary.unlink()
    os.symlink(target, temporary)
    os.replace(temporary, link)


def _current_release(link: Path, release_root: Path) -> Path:
    metadata = os.lstat(link)
    if not stat.S_ISLNK(metadata.st_mode) or metadata.st_uid != _effective_uid():
        raise RuntimeError("current release link ownership or type is unsafe")
    target = link.resolve(strict=True)
    root = release_root.resolve(strict=True)
    if not target.is_relative_to(root):
        raise RuntimeError("current release target escaped the release root")
    _assert_secure_owned_path(target, directory=True)
    return target


def _prune_releases(root: Path, active: Path, keep: int = 3) -> None:
    releases = sorted(
        (item for item in root.iterdir() if item.is_dir() and not item.name.startswith(".")),
        key=lambda item: item.stat().st_mtime_ns,
        reverse=True,
    )
    retained = {active}
    for release in releases:
        if len(retained) < keep:
            retained.add(release)
    for release in releases:
        if release in retained:
            continue
        shutil.rmtree(release)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifact", required=True, type=Path)
    parser.add_argument("--artifact-sha256", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--source-python", required=True, type=Path)
    parser.add_argument("--service", required=True)
    parser.add_argument("--health-url", required=True)
    parser.add_argument("--release-root", default="/opt/opencomputer/hermes-releases", type=Path)
    parser.add_argument("--current-link", default="/opt/opencomputer/hermes-current", type=Path)
    args = parser.parse_args()

    if not re.fullmatch(r"[0-9a-f]{40}", args.commit):
        raise SystemExit("release: commit must be a full lowercase Git SHA")
    if not re.fullmatch(r"[0-9a-f]{64}", args.artifact_sha256):
        raise SystemExit("release: artifact digest must be lowercase SHA-256")
    if not re.fullmatch(r"[A-Za-z0-9_.@-]+\.service", args.service):
        raise SystemExit("release: unsafe systemd service name")
    if not args.health_url.startswith(("http://127.0.0.1:", "http://localhost:")):
        raise SystemExit("release: health URL must be loopback HTTP")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.whl", args.artifact.name):
        raise SystemExit("release: unsafe wheel basename")
    source_python = Path(os.path.abspath(args.source_python))
    source_venv = source_python.parent.parent
    if source_python != source_venv / "bin" / "python" or not (source_venv / "pyvenv.cfg").is_file():
        raise SystemExit("release: source Python must be the canonical venv bin/python path")
    if _sha256(args.artifact) != args.artifact_sha256:
        raise SystemExit("release: approved artifact digest mismatch")
    _assert_secure_owned_path(args.artifact, directory=False)
    _assert_secure_owned_path(args.artifact.parent, directory=True)
    _assert_secure_owned_path(args.repo, directory=True)
    _assert_secure_owned_path(source_venv, directory=True)

    args.release_root.mkdir(parents=True, exist_ok=True, mode=0o755)
    _assert_secure_owned_path(args.release_root, directory=True)
    _assert_secure_owned_path(args.current_link.parent, directory=True)
    lock_path = Path("/run/lock/opencomputer-hermes-deploy.lock")
    with _deployment_lock(lock_path):
        unit_exec = _run(
            ["systemctl", "show", args.service, "--property=ExecStart", "--value"],
            capture_output=True,
            text=True,
        ).stdout
        if os.fspath(args.current_link) not in unit_exec:
            raise SystemExit("release: service is not wired to the atomic current-release link")
        try:
            previous = _current_release(args.current_link, args.release_root)
        except (OSError, RuntimeError) as error:
            raise SystemExit(f"release: unsafe current release: {error}") from error
        release_name = f"{args.commit}-{args.artifact_sha256[:16]}"
        final_release = args.release_root / release_name
        if final_release.exists():
            raise SystemExit("release: this commit/artifact release already exists")

        with tempfile.TemporaryDirectory(prefix=".deploy-", dir=args.release_root) as temporary:
            temp_root = Path(temporary)
            pinned = temp_root / args.artifact.name
            _copy_approved_artifact(args.artifact, pinned, args.artifact_sha256)
            rebuilt = _build_from_commit(args.repo, args.commit, source_venv, temp_root / "rebuilt")
            if _sha256(rebuilt) != args.artifact_sha256:
                raise SystemExit("release: approved wheel is not reproducible from the signed commit")

            staging = temp_root / "release"
            staging.mkdir(mode=0o755)
            _run(["cp", "-a", "--reflink=auto", f"{source_venv}/.", os.fspath(staging)])
            release_python = staging / "bin" / "python"
            _run(
                [
                    os.fspath(release_python),
                    "-m",
                    "pip",
                    "install",
                    "--force-reinstall",
                    "--no-deps",
                    os.fspath(pinned),
                ]
            )
            _write_identity(release_python, args.commit)
            _run([os.fspath(release_python), "-c", "import gateway.platforms.api_server, hermes_cli.main"])
            os.replace(staging, final_release)

        _atomic_symlink(final_release, args.current_link)
        try:
            _run(["systemctl", "restart", args.service])
            if not _probe(args.health_url, args.commit):
                raise RuntimeError("new release failed commit-bound health verification")
        except Exception:
            _atomic_symlink(previous, args.current_link)
            _run(["systemctl", "restart", args.service])
            if not _probe(args.health_url, None):
                raise RuntimeError("deploy failed and previous release health did not recover")
            shutil.rmtree(final_release, ignore_errors=True)
            raise

        try:
            _prune_releases(args.release_root, final_release)
        except Exception as exc:
            print(f"release: WARNING: release retention cleanup failed: {exc}", file=sys.stderr)

    print(f"release: DEPLOYED-VERIFIED commit={args.commit} artifact_sha256={args.artifact_sha256}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
