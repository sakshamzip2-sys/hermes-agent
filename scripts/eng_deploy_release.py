#!/usr/bin/env python3
"""Prepare and activate one signed, immutable Hermes release on Maya."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import importlib.util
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
from datetime import UTC, datetime
from pathlib import Path
from typing import Iterator, NamedTuple

try:
    import eng_release_manifest as release_manifest
except ModuleNotFoundError:
    _manifest_path = Path(__file__).with_name("eng_release_manifest.py")
    _manifest_spec = importlib.util.spec_from_file_location(
        "eng_release_manifest", _manifest_path
    )
    if _manifest_spec is None or _manifest_spec.loader is None:
        raise
    release_manifest = importlib.util.module_from_spec(_manifest_spec)
    _manifest_spec.loader.exec_module(release_manifest)


DEFAULT_RELEASE_ROOT = Path("/opt/opencomputer/hermes-releases")
DEFAULT_CURRENT_LINK = Path("/opt/opencomputer/hermes-current")
DEFAULT_PREVIOUS_LINK = Path("/opt/opencomputer/hermes-previous")
DEFAULT_CONTROL_ROOT = Path("/opt/opencomputer/bin")
DEFAULT_LAUNCHER_INSTALL = DEFAULT_CONTROL_ROOT / "launch-hermes-release.sh"
DEFAULT_VERIFIER_INSTALL = DEFAULT_CONTROL_ROOT / "eng_release_manifest.py"
DEFAULT_UNIT_INSTALL = Path(
    "/etc/systemd/system/hermes-gateway.service.d/50-opencomputer-release.conf"
)
DEFAULT_PUBLIC_KEY = Path("/root/.hermes/release-manifest/public-key.pem")
DEFAULT_LEDGER_ROOT = Path("/var/lib/opencomputer/deploy-ledger")
DEFAULT_LOCK = Path("/run/lock/opencomputer-hermes-deploy.lock")
DEFAULT_UV_BIN = Path("/root/.local/uv-runner/bin/uv")
DEFAULT_PROFILE_ROOTS = (
    Path("/root/.hermes/profiles"),
    Path("/root/.hermes/agent-profiles"),
)
DEFAULT_REVIEW_EXECUTABLES = {
    "git_executable": Path("/usr/bin/git"),
    "claude_executable": Path("/usr/bin/claude"),
    "bwrap_executable": Path("/usr/bin/bwrap"),
    "ssh_executable": Path("/usr/bin/ssh"),
    "scp_executable": Path("/usr/bin/scp"),
}
RELEASE_LAUNCHER = Path("control/launch-hermes-release.sh")
RELEASE_VERIFIER = Path("control/eng_release_manifest.py")
RELEASE_UNIT = Path("control/hermes-gateway-release.conf")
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
def _deployment_lock(path: Path) -> Iterator[None]:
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
    completed = False
    destination_created = False
    try:
        source_fd = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            metadata = os.fstat(source_fd)
            if not stat.S_ISREG(metadata.st_mode):
                raise RuntimeError("approved artifact is not a regular file")
            if metadata.st_uid != _effective_uid() or metadata.st_mode & (
                stat.S_IWGRP | stat.S_IWOTH
            ):
                raise RuntimeError("approved artifact ownership or mode is unsafe")
            destination_fd = os.open(
                destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400
            )
            destination_created = True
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
        completed = True
    finally:
        if destination_created and not completed:
            destination.unlink(missing_ok=True)


def _atomic_install(source: Path, destination: Path, mode: int) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    temporary = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
    temporary.unlink(missing_ok=True)
    try:
        _copy_approved_artifact(source, temporary, _sha256(source))
        os.chmod(temporary, mode)
        os.replace(temporary, destination)
        directory_fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        temporary.unlink(missing_ok=True)


@contextlib.contextmanager
def _commit_worktree(repo: Path, commit: str, parent: Path) -> Iterator[Path]:
    worktree = parent / "source"
    _run(["git", "-C", os.fspath(repo), "cat-file", "-e", f"{commit}^{{commit}}"])
    _run(
        ["git", "-C", os.fspath(repo), "worktree", "add", "--detach", os.fspath(worktree), commit]
    )
    try:
        observed = _run(
            ["git", "-C", os.fspath(worktree), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        if observed != commit:
            raise RuntimeError("detached release worktree did not resolve the requested commit")
        if _run(
            ["git", "-C", os.fspath(worktree), "status", "--porcelain"],
            capture_output=True,
            text=True,
        ).stdout:
            raise RuntimeError("detached release worktree is not clean")
        yield worktree
    finally:
        _run(
            ["git", "-C", os.fspath(repo), "worktree", "remove", "--force", os.fspath(worktree)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def _build_from_worktree(
    worktree: Path, source_venv: Path, uv_bin: Path, output: Path
) -> Path:
    output.mkdir(mode=0o700)
    epoch = _run(
        ["git", "-C", os.fspath(worktree), "show", "-s", "--format=%ct", "HEAD"],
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
            os.fspath(uv_bin),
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


def _build_from_commit(
    repo: Path, commit: str, source_venv: Path, uv_bin: Path, output: Path
) -> Path:
    with _commit_worktree(repo, commit, output.parent) as worktree:
        return _build_from_worktree(worktree, source_venv, uv_bin, output)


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


class _HealthIdentity(NamedTuple):
    platform: str
    version: str
    git_commit: str | None


def _read_health(url: str) -> tuple[int, dict[str, object]]:
    with urllib.request.urlopen(url, timeout=10) as response:
        return response.status, json.load(response)


def _health_identity(payload: dict[str, object]) -> _HealthIdentity:
    platform = payload.get("platform")
    version = payload.get("version")
    commit = payload.get("git_commit")
    if not isinstance(platform, str) or not platform:
        raise RuntimeError("health response has no platform identity")
    if not isinstance(version, str) or not version:
        raise RuntimeError("health response has no version identity")
    if commit is not None and not isinstance(commit, str):
        raise RuntimeError("health response has an invalid commit identity")
    return _HealthIdentity(platform, version, commit)


def _capture_health_identity(url: str) -> _HealthIdentity:
    status, payload = _read_health(url)
    if status != 200 or payload.get("status") != "ok":
        raise RuntimeError("existing service health is not recoverable")
    return _health_identity(payload)


def _service_identity(systemctl: str, service: str) -> str:
    _run([systemctl, "is-active", "--quiet", service])
    return _run(
        [
            systemctl,
            "show",
            service,
            "--property=FragmentPath",
            "--property=DropInPaths",
            "--property=ExecStart",
            "--no-pager",
        ],
        capture_output=True,
        text=True,
    ).stdout


def _probe(
    url: str,
    commit: str | None,
    attempts: int = 6,
    *,
    expected_identity: _HealthIdentity | None = None,
) -> bool:
    for attempt in range(attempts):
        try:
            status, payload = _read_health(url)
            if status == 200 and payload.get("status") == "ok":
                identity_matches = expected_identity is None or (
                    _health_identity(payload) == expected_identity
                )
                if identity_matches and (
                    commit is None or payload.get("git_commit") == commit
                ):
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


def _optional_current_release(link: Path, release_root: Path) -> Path | None:
    try:
        return _current_release(link, release_root)
    except FileNotFoundError:
        return None


def _prune_releases(
    root: Path, active: Path, *, protected: tuple[Path, ...] = (), keep: int = 3
) -> None:
    releases = sorted(
        (item for item in root.iterdir() if item.is_dir() and not item.name.startswith(".")),
        key=lambda item: item.stat().st_mtime_ns,
        reverse=True,
    )
    retained = {active, *protected}
    for release in releases:
        if len(retained) < keep:
            retained.add(release)
    for release in releases:
        if release in retained:
            continue
        shutil.rmtree(release)


def _validate_artifact(args: argparse.Namespace) -> None:
    if not re.fullmatch(r"[0-9a-f]{40}", args.commit):
        raise SystemExit("release: commit must be a full lowercase Git SHA")
    if not re.fullmatch(r"[0-9a-f]{64}", args.artifact_sha256):
        raise SystemExit("release: artifact digest must be lowercase SHA-256")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.whl", args.artifact.name):
        raise SystemExit("release: unsafe wheel basename")
    if _sha256(args.artifact) != args.artifact_sha256:
        raise SystemExit("release: approved artifact digest mismatch")
    _assert_secure_owned_path(args.artifact, directory=False)
    _assert_secure_owned_path(args.artifact.parent, directory=True)


def _validate_prepare(args: argparse.Namespace) -> tuple[Path, Path]:
    _validate_artifact(args)
    source_python = Path(os.path.abspath(args.source_python))
    source_venv = source_python.parent.parent
    if source_python != source_venv / "bin" / "python" or not (
        source_venv / "pyvenv.cfg"
    ).is_file():
        raise SystemExit("release: source Python must be the canonical venv bin/python path")
    _assert_secure_owned_path(args.repo, directory=True)
    _assert_secure_owned_path(source_venv, directory=True)
    _assert_secure_owned_path(args.uv_bin, directory=False)
    if not args.uv_bin.is_absolute() or not os.access(args.uv_bin, os.X_OK):
        raise SystemExit("release: uv runner must be an absolute executable path")
    return source_python, source_venv


def _release_name(commit: str, artifact_sha256: str) -> str:
    return f"{commit}-{artifact_sha256[:16]}"


def _seal_release_files(root: Path) -> None:
    for path in root.rglob("*"):
        metadata = path.lstat()
        if stat.S_ISREG(metadata.st_mode):
            executable = bool(metadata.st_mode & 0o111)
            os.chmod(path, 0o555 if executable else 0o444)
        elif stat.S_ISLNK(metadata.st_mode) or stat.S_ISDIR(metadata.st_mode):
            continue
        else:
            raise RuntimeError(f"unsupported release entry while sealing: {path}")


def _seal_release_directories(root: Path) -> None:
    directories = [root, *(path for path in root.rglob("*") if path.is_dir() and not path.is_symlink())]
    for directory in sorted(directories, key=lambda item: len(item.parts), reverse=True):
        os.chmod(directory, 0o555)


def _profile_tree_map(root: Path) -> dict[str, Path]:
    return {
        f"{profile}/skills/{skill}": root / profile / "skills" / skill
        for profile, skills in PROFILE_SKILLS.items()
        for skill in skills
    }


def _copy_profile_tree(source: Path, destination: Path) -> None:
    for path in (source, *source.rglob("*")):
        metadata = path.lstat()
        if stat.S_ISLNK(metadata.st_mode) or not (
            stat.S_ISDIR(metadata.st_mode) or stat.S_ISREG(metadata.st_mode)
        ):
            raise RuntimeError(f"unsupported profile payload entry: {path}")
    shutil.copytree(source, destination, copy_function=shutil.copy2)


def _materialize_operator_source(repo: Path, commit: str, destination: Path) -> None:
    destination.mkdir(mode=0o755)
    _run(["git", "init", "--quiet", os.fspath(destination)])
    _run(
        [
            "git",
            "-C",
            os.fspath(destination),
            "fetch",
            "--quiet",
            "--depth=1",
            "--no-tags",
            os.fspath(repo),
            commit,
        ]
    )
    _run(
        [
            "git",
            "-C",
            os.fspath(destination),
            "checkout",
            "--quiet",
            "--detach",
            commit,
        ]
    )
    observed = _run(
        ["git", "-C", os.fspath(destination), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
    ).stdout.strip()
    status = _run(
        ["git", "-C", os.fspath(destination), "status", "--porcelain=v1"],
        capture_output=True,
        text=True,
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
    ).stdout
    if observed != commit or status:
        raise RuntimeError("immutable operator source did not resolve the requested commit")


def _review_runtime_metadata(
    *,
    operator_root: Path,
    release_python: Path,
    executables: dict[str, Path],
) -> dict[str, object]:
    if set(executables) != set(DEFAULT_REVIEW_EXECUTABLES):
        raise RuntimeError("engineering review executable set is incomplete")
    payload: dict[str, object] = {
        "schema_version": 1,
        "operator_root": os.fspath(operator_root.resolve(strict=True)),
        "python_executable": os.fspath(release_python.absolute()),
    }
    for name, configured_path in executables.items():
        path = configured_path.resolve(strict=True)
        _assert_secure_owned_path(path, directory=False)
        _assert_secure_owned_path(path.parent, directory=True)
        if not os.access(path, os.X_OK):
            raise RuntimeError(f"engineering review executable is not executable: {name}")
        payload[name] = os.fspath(path)
    return payload


def _stage_profile_payload(
    worktree: Path,
    release_root: Path,
    operator_root: Path,
    release_python: Path,
    review_executables: dict[str, Path] | None = None,
) -> dict[str, Path]:
    payload_root = release_root / "profile-control"
    trees = _profile_tree_map(payload_root)
    for relative, destination in trees.items():
        source = worktree / "profile_templates" / relative
        _copy_profile_tree(source, destination)
    runtime = payload_root / "engineering" / "runtime"
    runtime.mkdir(parents=True)
    for name in ("eng_review_workflow", "eng_eval"):
        source = worktree / "profile_templates" / "engineering" / "runtime" / name
        destination = runtime / name
        _copy_approved_artifact(source, destination, _sha256(source))
        os.chmod(destination, 0o555)

    immutable_operator_root = release_root / "operator-source"
    if operator_root.resolve(strict=True) != immutable_operator_root.resolve(strict=True):
        raise RuntimeError("engineering operator source is outside the immutable release")
    operator_pin = runtime / "operator-root"
    operator_pin.write_text(f"{operator_root.resolve(strict=True)}\n", encoding="utf-8")
    os.chmod(operator_pin, 0o600)

    metadata = _review_runtime_metadata(
        operator_root=operator_root,
        release_python=release_python,
        executables=review_executables or DEFAULT_REVIEW_EXECUTABLES,
    )
    metadata_destination = runtime / "review-runtime.json"
    metadata_bytes = (
        json.dumps(metadata, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("ascii")
    metadata_fd = os.open(
        metadata_destination,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        0o600,
    )
    try:
        with os.fdopen(metadata_fd, "wb", closefd=False) as handle:
            handle.write(metadata_bytes)
            handle.flush()
            os.fsync(handle.fileno())
    finally:
        os.close(metadata_fd)

    return {
        **trees,
        **{
            f"engineering/runtime/{name}": runtime / name
            for name in (
                "eng_review_workflow",
                "eng_eval",
                "operator-root",
                "review-runtime.json",
            )
        },
    }


class _ProfilePathTransaction:
    def __init__(
        self,
        *,
        target: Path,
        staged: Path,
        backup: Path,
        directory: bool,
        original_digest: str | None,
        original_mode: int | None,
    ) -> None:
        self.target = target
        self.staged = staged
        self.backup = backup
        self.directory = directory
        self.original_digest = original_digest
        self.original_mode = original_mode
        self.backup_moved = False
        self.target_published = False


class _ProfileTreeTransaction:
    """Publish the signed profile payload with verified, best-effort rollback."""

    def __init__(self, payload_root: Path, profile_roots: tuple[Path, ...]) -> None:
        self.payload_root = payload_root
        self.profile_roots = profile_roots
        self._prepared: list[_ProfilePathTransaction] = []

    @staticmethod
    def _state(path: Path, *, directory: bool) -> tuple[str, int]:
        metadata = _assert_secure_owned_path(path, directory=directory)
        return release_manifest.path_sha256(path), stat.S_IMODE(metadata.st_mode)

    def _prepare_path(self, source: Path, target: Path, *, directory: bool, mode: int) -> None:
        _assert_secure_owned_path(source, directory=directory)
        try:
            original_digest, original_mode = self._state(target, directory=directory)
        except FileNotFoundError:
            original_digest = None
            original_mode = None

        pid = os.getpid()
        staged = target.with_name(f".{target.name}.staged.{pid}")
        backup = target.with_name(f".{target.name}.rollback.{pid}")
        for temporary in (staged, backup):
            if temporary.exists() or temporary.is_symlink():
                raise RuntimeError(f"stale profile transaction path exists: {temporary}")
        item = _ProfilePathTransaction(
            target=target,
            staged=staged,
            backup=backup,
            directory=directory,
            original_digest=original_digest,
            original_mode=original_mode,
        )
        # Register before copying so a partial copy is always rollback-visible.
        self._prepared.append(item)
        if directory:
            _copy_profile_tree(source, staged)
        else:
            _copy_approved_artifact(source, staged, _sha256(source))
            os.chmod(staged, mode)

    def prepare(self) -> None:
        for root in self.profile_roots:
            _assert_secure_owned_path(root, directory=True)
            for profile, skills in PROFILE_SKILLS.items():
                profile_root = root / profile
                skills_root = profile_root / "skills"
                _assert_secure_owned_path(profile_root, directory=True)
                _assert_secure_owned_path(skills_root, directory=True)
                for skill in skills:
                    source = self.payload_root / profile / "skills" / skill
                    target = skills_root / skill
                    self._prepare_path(source, target, directory=True, mode=0o555)

            runtime_root = root / "engineering" / "runtime"
            _assert_secure_owned_path(runtime_root, directory=True)
            for name, mode in (
                ("eng_review_workflow", 0o555),
                ("eng_eval", 0o555),
                ("operator-root", 0o600),
                ("review-runtime.json", 0o600),
            ):
                self._prepare_path(
                    self.payload_root / "engineering" / "runtime" / name,
                    runtime_root / name,
                    directory=False,
                    mode=mode,
                )

    def publish(self) -> None:
        for item in self._prepared:
            if item.original_digest is not None:
                os.rename(item.target, item.backup)
                item.backup_moved = True
            try:
                os.rename(item.staged, item.target)
                item.target_published = True
            except BaseException:
                if item.backup_moved:
                    os.rename(item.backup, item.target)
                    item.backup_moved = False
                raise
            self._fsync(item.target.parent)

    def commit(self) -> list[str]:
        # Clearing the journal is the logical commit point. Cleanup that follows
        # must never trigger a service rollback after profile rollback state has
        # already been partially discarded.
        items = self._prepared
        self._prepared = []
        errors: list[str] = []
        for item in items:
            if item.backup_moved:
                try:
                    if item.directory:
                        shutil.rmtree(item.backup)
                    else:
                        item.backup.unlink(missing_ok=True)
                except BaseException as exc:
                    errors.append(
                        f"remove committed profile backup {item.backup}: "
                        f"{type(exc).__name__}: {exc}"
                    )
            try:
                self._fsync(item.target.parent)
            except BaseException as exc:
                errors.append(
                    f"fsync committed profile parent {item.target.parent}: "
                    f"{type(exc).__name__}: {exc}"
                )
        return errors

    def rollback(self) -> list[str]:
        errors: list[str] = []

        def attempt(label: str, action) -> None:
            try:
                action()
            except BaseException as exc:  # recovery must continue after every failure
                errors.append(f"{label}: {type(exc).__name__}: {exc}")

        for item in reversed(self._prepared):
            if item.target_published:
                if item.directory:
                    attempt(f"remove candidate {item.target}", lambda p=item.target: shutil.rmtree(p))
                else:
                    attempt(f"remove candidate {item.target}", item.target.unlink)
            if item.backup_moved:
                attempt(
                    f"restore profile path {item.target}",
                    lambda src=item.backup, dst=item.target: os.rename(src, dst),
                )
            if item.staged.exists() or item.staged.is_symlink():
                if item.directory:
                    attempt(f"remove staged {item.staged}", lambda p=item.staged: shutil.rmtree(p))
                else:
                    attempt(f"remove staged {item.staged}", item.staged.unlink)
            attempt(f"fsync profile parent {item.target.parent}", lambda p=item.target.parent: self._fsync(p))

        for item in self._prepared:
            try:
                if item.original_digest is None:
                    if item.target.exists() or item.target.is_symlink():
                        raise RuntimeError("path should be absent")
                else:
                    digest, mode = self._state(item.target, directory=item.directory)
                    if digest != item.original_digest or mode != item.original_mode:
                        raise RuntimeError("restored digest or mode differs from pre-deploy state")
            except BaseException as exc:
                errors.append(
                    f"verify restored profile path {item.target}: {type(exc).__name__}: {exc}"
                )
        if not errors:
            self._prepared.clear()
        return errors

    @staticmethod
    def _fsync(path: Path) -> None:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _python_version(python: Path) -> str:
    return _run(
        [os.fspath(python), "-c", "import platform; print(platform.python_version())"],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1"},
    ).stdout.strip()


def _entrypoint_is_bound(entrypoint: Path, python: Path) -> bool:
    header = entrypoint.open("rb").read(1024)
    first_line = header.splitlines()[0] if header else b""
    expected = os.fsencode(f"#!{python}")
    if first_line == expected:
        return True
    return first_line == b"#!/bin/sh" and os.fsencode(python) in header


def _prepare(args: argparse.Namespace) -> int:
    _, source_venv = _validate_prepare(args)
    runtime_configs = [path.resolve(strict=True) for path in args.runtime_config]
    for config in runtime_configs:
        _assert_secure_owned_path(config, directory=config.is_dir())
    args.release_root.mkdir(parents=True, exist_ok=True, mode=0o755)
    _assert_secure_owned_path(args.release_root, directory=True)
    final_release = args.release_root / _release_name(args.commit, args.artifact_sha256)
    if final_release.exists():
        raise SystemExit("release: this commit/artifact release already exists")

    with _deployment_lock(args.lock_path):
        with tempfile.TemporaryDirectory(prefix=".prepare-", dir=args.release_root) as temporary:
            temporary_root = Path(temporary)
            pinned = temporary_root / args.artifact.name
            _copy_approved_artifact(args.artifact, pinned, args.artifact_sha256)
            with _commit_worktree(args.repo, args.commit, temporary_root) as worktree:
                rebuilt = _build_from_worktree(
                    worktree, source_venv, args.uv_bin, temporary_root / "rebuilt"
                )
                if _sha256(rebuilt) != args.artifact_sha256:
                    raise SystemExit(
                        "release: approved wheel is not reproducible from the signed commit"
                    )
                env = {
                    **os.environ,
                    "UV_PROJECT_ENVIRONMENT": os.fspath(final_release),
                    "UV_OFFLINE": "1",
                    "UV_NO_PROGRESS": "1",
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "PYTHONNOUSERSITE": "1",
                }
                try:
                    _run(
                        [
                            os.fspath(args.uv_bin),
                            "sync",
                            "--project",
                            os.fspath(worktree),
                            "--frozen",
                            "--offline",
                            "--no-dev",
                            "--no-install-project",
                            "--link-mode",
                            "copy",
                        ],
                        env=env,
                    )
                    release_python = final_release / "bin" / "python"
                    _run(
                        [
                            os.fspath(args.uv_bin),
                            "pip",
                            "install",
                            "--python",
                            os.fspath(release_python),
                            "--offline",
                            "--no-deps",
                            os.fspath(pinned),
                        ],
                        env=env,
                    )
                    _write_identity(release_python, args.commit)
                    _run(
                        [
                            os.fspath(release_python),
                            "-c",
                            "import gateway.platforms.api_server, hermes_cli.main",
                        ],
                        env=env,
                    )
                    hermes = final_release / "bin" / "hermes"
                    if not _entrypoint_is_bound(hermes, release_python):
                        raise RuntimeError("release console entrypoint is not bound to its final path")
                    artifact_dir = final_release / "artifact"
                    artifact_dir.mkdir(mode=0o755)
                    _copy_approved_artifact(
                        pinned, artifact_dir / args.artifact.name, args.artifact_sha256
                    )
                    control_dir = final_release / "control"
                    control_dir.mkdir(mode=0o755)
                    launcher = control_dir / RELEASE_LAUNCHER.name
                    verifier = control_dir / RELEASE_VERIFIER.name
                    unit = control_dir / RELEASE_UNIT.name
                    control_sources = {
                        launcher: worktree
                        / "scripts"
                        / "release"
                        / "launch-hermes-release.sh",
                        verifier: worktree / "scripts" / "eng_release_manifest.py",
                        unit: worktree
                        / "scripts"
                        / "release"
                        / "hermes-gateway-release.conf",
                    }
                    for destination, source in control_sources.items():
                        _assert_secure_owned_path(source, directory=False)
                        _copy_approved_artifact(source, destination, _sha256(source))
                    os.chmod(launcher, 0o555)
                    os.chmod(verifier, 0o444)
                    os.chmod(unit, 0o444)
                    operator_source = final_release / "operator-source"
                    _materialize_operator_source(args.repo, args.commit, operator_source)
                    for bytecode in final_release.rglob("*.py[co]"):
                        bytecode.unlink()
                    for cache in sorted(
                        (path for path in final_release.rglob("__pycache__") if path.is_dir()),
                        key=lambda item: len(item.parts),
                        reverse=True,
                    ):
                        with contextlib.suppress(OSError):
                            cache.rmdir()
                    profile_trees = _stage_profile_payload(
                        worktree,
                        final_release,
                        operator_source,
                        release_python,
                    )
                    _seal_release_files(final_release)
                    payload = release_manifest.create_manifest(
                        release=final_release,
                        release_tag=final_release.name,
                        git_commit=args.commit,
                        artifact=artifact_dir / args.artifact.name,
                        launcher=launcher,
                        verifier=verifier,
                        unit=unit,
                        runtime_configs=runtime_configs,
                        profile_trees=profile_trees,
                        python_version=_python_version(release_python),
                        rollback_safe=args.rollback_safe,
                        rollback_reason=args.rollback_reason,
                        db_backup_ref=args.db_backup_ref,
                        created_at=args.created_at
                        or datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
                    )
                    release_manifest.write_manifest(
                        final_release / release_manifest.MANIFEST_NAME, payload
                    )
                except BaseException:
                    shutil.rmtree(final_release, ignore_errors=True)
                    raise
    print(
        "release: PREPARED-UNSIGNED "
        f"release={final_release} manifest={final_release / release_manifest.MANIFEST_NAME} "
        f"tree_sha256={payload['tree_sha256']}"
    )
    return 0


class _PathSnapshot(NamedTuple):
    existed: bool
    content: bytes = b""
    mode: int = 0


class _LinkSnapshot(NamedTuple):
    existed: bool
    target: str = ""


def _snapshot_file(path: Path) -> _PathSnapshot:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return _PathSnapshot(False)
    if not stat.S_ISREG(metadata.st_mode):
        raise RuntimeError(f"release control path is not a regular file: {path}")
    return _PathSnapshot(True, path.read_bytes(), stat.S_IMODE(metadata.st_mode))


def _restore_file(path: Path, snapshot: _PathSnapshot) -> None:
    if not snapshot.existed:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.restore")
    temporary.write_bytes(snapshot.content)
    os.chmod(temporary, snapshot.mode)
    os.replace(temporary, path)


def _snapshot_link(path: Path) -> _LinkSnapshot:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return _LinkSnapshot(False)
    if not stat.S_ISLNK(metadata.st_mode) or metadata.st_uid != _effective_uid():
        raise RuntimeError(f"release link has unsafe type or owner: {path}")
    return _LinkSnapshot(True, os.readlink(path))


def _restore_link(path: Path, snapshot: _LinkSnapshot) -> None:
    if not snapshot.existed:
        path.unlink(missing_ok=True)
        return
    _atomic_symlink(Path(snapshot.target), path)


def _release_commit(path: Path) -> str:
    payload = release_manifest._read_canonical_manifest(
        path / release_manifest.MANIFEST_NAME
    )
    release_manifest._validate_payload(payload)
    return str(payload["git_commit"])


def _write_ledger(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    data = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o444)
    try:
        with os.fdopen(fd, "wb", closefd=False) as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    finally:
        os.close(fd)
    directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _activate(args: argparse.Namespace) -> int:
    _validate_artifact(args)
    for name, digest in (
        ("manifest", args.manifest_sha256),
        ("signature", args.signature_sha256),
        ("release public key", args.release_public_key_sha256),
    ):
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise SystemExit(f"release: {name} digest must be lowercase SHA-256")
    if not re.fullmatch(r"[A-Za-z0-9_.@-]+\.service", args.service):
        raise SystemExit("release: unsafe systemd service name")
    if not args.health_url.startswith(("http://127.0.0.1:", "http://localhost:")):
        raise SystemExit("release: health URL must be loopback HTTP")
    for path in (
        args.signature,
        args.public_key,
    ):
        _assert_secure_owned_path(path, directory=False)
    args.release_root.mkdir(parents=True, exist_ok=True, mode=0o755)
    _assert_secure_owned_path(args.release_root, directory=True)
    _assert_secure_owned_path(args.current_link.parent, directory=True)
    final_release = args.release_root / _release_name(args.commit, args.artifact_sha256)
    _assert_secure_owned_path(final_release, directory=True)
    launcher_template = final_release / RELEASE_LAUNCHER
    verifier_template = final_release / RELEASE_VERIFIER
    unit_template = final_release / RELEASE_UNIT
    for path in (launcher_template, verifier_template, unit_template):
        _assert_secure_owned_path(path, directory=False)
    manifest_path = final_release / release_manifest.MANIFEST_NAME
    _assert_secure_owned_path(manifest_path, directory=False)
    if _sha256(manifest_path) != args.manifest_sha256:
        raise SystemExit("release: prepared manifest digest does not match signed approval")
    if _sha256(args.signature) != args.signature_sha256:
        raise SystemExit("release: manifest signature digest does not match signed approval")
    if _sha256(args.public_key) != args.release_public_key_sha256:
        raise SystemExit("release: manifest public key digest does not match signed approval")
    payload = release_manifest._read_canonical_manifest(manifest_path)
    if payload.get("git_commit") != args.commit:
        raise SystemExit("release: manifest commit does not match approved commit")
    if payload.get("wheel_sha256") != args.artifact_sha256:
        raise SystemExit("release: manifest wheel digest does not match approved artifact")
    if payload.get("artifact_basename") != args.artifact.name:
        raise SystemExit("release: manifest wheel basename does not match approved artifact")

    with _deployment_lock(args.lock_path):
        previous = _optional_current_release(args.current_link, args.release_root)
        previous_commit = _release_commit(previous) if previous is not None else None
        previous_service_identity = _service_identity(args.systemctl, args.service)
        bootstrap_health_identity = (
            _capture_health_identity(args.health_url) if previous is None else None
        )
        previous_link_snapshot = _snapshot_link(args.previous_link)
        signature_install = final_release / release_manifest.SIGNATURE_NAME
        if signature_install.exists():
            raise SystemExit("release: prepared release already contains a signature")
        ledger_path = args.ledger_root / f"{final_release.name}.json"
        if ledger_path.exists():
            raise SystemExit("release: deployment ledger already exists for this release")
        controls = {
            args.launcher_install: _snapshot_file(args.launcher_install),
            args.verifier_install: _snapshot_file(args.verifier_install),
            args.unit_install: _snapshot_file(args.unit_install),
        }
        profile_transaction = _ProfileTreeTransaction(
            final_release / "profile-control",
            getattr(args, "profile_roots", DEFAULT_PROFILE_ROOTS),
        )
        with tempfile.TemporaryDirectory(prefix=".verify-", dir=args.release_root) as verify_dir:
            verify_root = Path(verify_dir)
            pinned_manifest = verify_root / release_manifest.MANIFEST_NAME
            pinned_signature = verify_root / release_manifest.SIGNATURE_NAME
            pinned_public_key = verify_root / "release-public-key.pem"
            _copy_approved_artifact(manifest_path, pinned_manifest, args.manifest_sha256)
            _copy_approved_artifact(args.signature, pinned_signature, args.signature_sha256)
            _copy_approved_artifact(
                args.public_key, pinned_public_key, args.release_public_key_sha256
            )
            _copy_approved_artifact(
                pinned_signature, signature_install, args.signature_sha256
            )
            try:
                release_manifest.verify_release(
                    release=final_release,
                    manifest_path=pinned_manifest,
                    signature_path=signature_install,
                    public_key_path=pinned_public_key,
                    launcher=launcher_template,
                    verifier=verifier_template,
                    unit=unit_template,
                )
                _atomic_install(launcher_template, args.launcher_install, 0o555)
                _atomic_install(verifier_template, args.verifier_install, 0o555)
                _atomic_install(unit_template, args.unit_install, 0o444)
                release_manifest.verify_release(
                    release=final_release,
                    manifest_path=pinned_manifest,
                    signature_path=signature_install,
                    public_key_path=pinned_public_key,
                    launcher=args.launcher_install,
                    verifier=args.verifier_install,
                    unit=args.unit_install,
                )
                profile_transaction.prepare()
                profile_transaction.publish()
                _seal_release_directories(final_release)
                _run([args.systemctl, "daemon-reload"])
                _atomic_symlink(final_release, args.current_link)
                _run([args.systemctl, "restart", args.service])
                if not _probe(args.health_url, args.commit, attempts=args.health_attempts):
                    raise RuntimeError("new release failed commit-bound health verification")
                if previous is not None:
                    _atomic_symlink(previous, args.previous_link)
                ledger_payload: dict[str, object] = {
                    "schema_version": 1,
                    "deployed_at": datetime.now(UTC)
                    .replace(microsecond=0)
                    .isoformat()
                    .replace("+00:00", "Z"),
                    "git_commit": args.commit,
                    "artifact_basename": args.artifact.name,
                    "artifact_sha256": args.artifact_sha256,
                    "manifest_sha256": args.manifest_sha256,
                    "signature_sha256": args.signature_sha256,
                    "tree_sha256": payload["tree_sha256"],
                    "release": os.fspath(final_release),
                    "previous": os.fspath(previous) if previous else None,
                    "service": args.service,
                    "health_url": args.health_url,
                }
                _write_ledger(ledger_path, ledger_payload)
                for cleanup_error in profile_transaction.commit():
                    print(
                        f"release: WARNING: profile transaction cleanup failed: {cleanup_error}",
                        file=sys.stderr,
                    )
            except BaseException as deploy_error:
                recovery_errors = profile_transaction.rollback()

                def recover(label: str, action) -> None:
                    try:
                        action()
                    except BaseException as exc:  # every recovery step must be attempted
                        recovery_errors.append(f"{label}: {type(exc).__name__}: {exc}")

                if previous is None:
                    recover(
                        "remove current release link",
                        lambda: args.current_link.unlink(missing_ok=True),
                    )
                else:
                    recover(
                        "restore current release link",
                        lambda: _atomic_symlink(previous, args.current_link),
                    )
                recover(
                    "restore previous release link",
                    lambda: _restore_link(args.previous_link, previous_link_snapshot),
                )
                recover(
                    "remove deployment ledger",
                    lambda: ledger_path.unlink(missing_ok=True),
                )
                for path, snapshot in controls.items():
                    recover(
                        f"restore release control {path}",
                        lambda p=path, s=snapshot: _restore_file(p, s),
                    )
                recover(
                    "reload restored systemd configuration",
                    lambda: _run([args.systemctl, "daemon-reload"]),
                )
                recover(
                    "restart restored service",
                    lambda: _run([args.systemctl, "restart", args.service]),
                )
                try:
                    if (
                        _service_identity(args.systemctl, args.service)
                        != previous_service_identity
                    ):
                        recovery_errors.append(
                            "systemd service identity did not recover"
                        )
                except BaseException as exc:
                    recovery_errors.append(
                        f"verify systemd recovery: {type(exc).__name__}: {exc}"
                    )
                try:
                    if not _probe(
                        args.health_url,
                        previous_commit,
                        attempts=args.health_attempts,
                        expected_identity=bootstrap_health_identity,
                    ):
                        recovery_errors.append(
                            "previous service health identity did not recover"
                        )
                except BaseException as exc:
                    recovery_errors.append(
                        f"verify service recovery: {type(exc).__name__}: {exc}"
                    )
                recover("unseal failed release", lambda: os.chmod(final_release, 0o755))
                recover(
                    "remove failed release signature",
                    lambda: signature_install.unlink(missing_ok=True),
                )
                if recovery_errors:
                    raise RuntimeError(
                        "deploy failed and recovery was incomplete: "
                        + "; ".join(recovery_errors)
                    ) from deploy_error
                raise
        try:
            protected = (previous,) if previous is not None else ()
            _prune_releases(args.release_root, final_release, protected=protected)
        except Exception as exc:
            print(f"release: WARNING: release retention cleanup failed: {exc}", file=sys.stderr)

    print(
        "release: DEPLOYED-VERIFIED "
        f"commit={args.commit} artifact_sha256={args.artifact_sha256} "
        f"tree_sha256={payload['tree_sha256']}"
    )
    return 0


def _add_artifact(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--artifact", required=True, type=Path)
    parser.add_argument("--artifact-sha256", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--release-root", default=DEFAULT_RELEASE_ROOT, type=Path)
    parser.add_argument("--lock-path", default=DEFAULT_LOCK, type=Path)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    prepare = subparsers.add_parser("prepare", help="build an unsigned immutable release")
    _add_artifact(prepare)
    prepare.add_argument("--repo", required=True, type=Path)
    prepare.add_argument("--source-python", required=True, type=Path)
    prepare.add_argument("--uv-bin", default=DEFAULT_UV_BIN, type=Path)
    prepare.add_argument("--runtime-config", required=True, action="append", type=Path)
    prepare.add_argument("--db-backup-ref", required=True)
    prepare.add_argument("--rollback-safe", action=argparse.BooleanOptionalAction, default=True)
    prepare.add_argument("--rollback-reason", required=True)
    prepare.add_argument("--created-at")

    activate = subparsers.add_parser("activate", help="verify, switch, and health-check a release")
    _add_artifact(activate)
    activate.add_argument("--signature", required=True, type=Path)
    activate.add_argument("--manifest-sha256", required=True)
    activate.add_argument("--signature-sha256", required=True)
    activate.add_argument("--release-public-key-sha256", required=True)
    activate.add_argument("--public-key", default=DEFAULT_PUBLIC_KEY, type=Path)
    activate.add_argument("--service", required=True)
    activate.add_argument("--health-url", required=True)
    activate.add_argument("--current-link", default=DEFAULT_CURRENT_LINK, type=Path)
    activate.add_argument("--previous-link", default=DEFAULT_PREVIOUS_LINK, type=Path)
    activate.add_argument("--launcher-install", default=DEFAULT_LAUNCHER_INSTALL, type=Path)
    activate.add_argument("--verifier-install", default=DEFAULT_VERIFIER_INSTALL, type=Path)
    activate.add_argument("--unit-install", default=DEFAULT_UNIT_INSTALL, type=Path)
    activate.add_argument("--ledger-root", default=DEFAULT_LEDGER_ROOT, type=Path)
    activate.add_argument("--systemctl", default="/usr/bin/systemctl")
    activate.add_argument("--health-attempts", type=int, default=6)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "prepare":
        return _prepare(args)
    if args.public_key != DEFAULT_PUBLIC_KEY:
        raise SystemExit("release: caller-selected manifest trust anchors are forbidden")
    if args.systemctl != "/usr/bin/systemctl":
        raise SystemExit("release: caller-selected systemctl path is forbidden")
    return _activate(args)


if __name__ == "__main__":
    raise SystemExit(main())
