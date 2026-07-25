#!/usr/bin/env python3
"""Prepare and activate one signed, immutable Hermes release on Maya."""

from __future__ import annotations

import argparse
import ast
import contextlib
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import selectors
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
from urllib.parse import urlsplit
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
DEFAULT_LAZY_INSTALL_ROOT = Path("/var/lib/opencomputer/hermes-lazy-packages")
DEFAULT_LOCK = Path("/run/lock/opencomputer-hermes-deploy.lock")
DEFAULT_UV_BIN = Path("/root/.local/uv-runner/bin/uv")
DEFAULT_SERVICE = "hermes-gateway.service"
DEFAULT_HEALTH_URL = "http://127.0.0.1:8642/health"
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
RELEASE_UV = Path("control/uv")
GIT_BIN = Path("/usr/bin/git")
_TRUSTED_GIT_OPTIONS = (
    "--no-replace-objects",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
)
ALLOWED_HEALTH_HOSTS = {"127.0.0.1", "localhost", "::1"}
HEALTH_PORT = 8642
HEALTH_PATH = "/health"
LAZY_ABI_STAMP = ".python-abi"
LAZY_INSTALL_LOCK = ".install.lock"
LAZY_RETIRED_MARKER = ".retired"
LAZY_GENERATIONS = ".generations"
LAZY_GENERATION_LEASE = ".generation.lease"
LAZY_GENERATION_RE = re.compile(r"^[0-9a-f]{32}$")
LAZY_ABI_STAMP_RE = re.compile(r"^[0-9]+\.[0-9]+:[^\x00\r\n]{0,512}$")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_PROXY_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    _NoRedirectHandler(),
)
#: Optional extras installed into the sealed release venv.
#:
#: This is the production dependency set, and it is *narrower* than any
#: developer checkout: `uv sync` locally resolves far more extras, so a
#: distribution can be present in every test run and every manual check while
#: being absent from every release. That asymmetry is not hypothetical -- the
#: 2026-07-25 release enabled `claude` in the runner policy while shipping only
#: `mcp`, so an approved engineering dispatch would have spawned a worker that
#: died at agent start-up with "the 'anthropic' package is required".
#:
#: `mcp`        -- Model Context Protocol client, used by the gateway.
#: `anthropic`  -- native Anthropic SDK, required by the `claude` provider that
#:                 `runner_policy.ENABLED_PROVIDERS` authorizes for dispatch.
#:
#: `tests/scripts/test_eng_deploy_release.py` asserts this tuple covers every
#: provider in `ENABLED_PROVIDERS`, so the two cannot drift apart again.
RELEASE_VENV_EXTRAS = ("mcp", "anthropic")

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
REVIEW_RUNTIME_SCHEMA_VERSION = 1
MAX_REVIEW_CONTROL_COMMITS = 1024
MAX_REVIEW_CONTROL_OBJECTS = 250000
MAX_REVIEW_CONTROL_OBJECT_LIST_BYTES = 64 * 1024 * 1024
MAX_REVIEW_CONTROL_BLOB_BYTES = 8 * 1024 * 1024
MAX_REVIEW_CONTROL_PACK_BYTES = 512 * 1024 * 1024
REVIEW_CONTROL_PLANE_PATHS = (
    "plugins/__init__.py",
    "plugins/oc_orchestrator/__init__.py",
    "plugins/oc_orchestrator/evaluation/__init__.py",
    "plugins/oc_orchestrator/evaluation/core.py",
    "profile_templates/engineering/runtime/eng_review_workflow",
    "profile_templates/engineering/skills/eng-review/workflows/engineering-review.js",
    "scripts/eng_review_workflow.py",
)


def _effective_uid() -> int:
    getter = getattr(os, "geteuid", None)
    if getter is None:
        raise RuntimeError("atomic release installation requires a POSIX effective UID")
    return int(getter())


def _run(args: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(args, check=True, stdin=subprocess.DEVNULL, **kwargs)


def _git_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(
        {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_OPTIONAL_LOCKS": "0",
        }
    )
    return env


def _run_git(args: list[str], **kwargs) -> subprocess.CompletedProcess:
    if "env" in kwargs:
        raise TypeError("Git trust-boundary environment is fixed")
    return _run(
        [os.fspath(GIT_BIN), *_TRUSTED_GIT_OPTIONS, *args], env=_git_env(), **kwargs
    )


def _run_git_stdout_bounded(
    args: list[str], *, max_bytes: int, limit_label: str
) -> bytes:
    """Capture Git stdout without allowing an attacker-controlled memory spike."""
    with tempfile.TemporaryFile() as stderr_file:
        process = subprocess.Popen(
            [os.fspath(GIT_BIN), *_TRUSTED_GIT_OPTIONS, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=stderr_file,
            env=_git_env(),
        )
        if process.stdout is None:
            process.kill()
            process.wait()
            raise RuntimeError("Git output pipe is unavailable")
        payload = bytearray()
        deadline = time.monotonic() + 120
        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ)
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    process.kill()
                    process.wait()
                    raise RuntimeError(f"git {' '.join(args)} timed out")
                chunk = os.read(
                    process.stdout.fileno(),
                    min(65536, max_bytes + 1 - len(payload)),
                )
                if not chunk:
                    break
                payload.extend(chunk)
                if len(payload) > max_bytes:
                    process.kill()
                    process.wait()
                    raise RuntimeError(f"{limit_label} exceeds the bounded size limit")
        except BaseException:
            if process.poll() is None:
                process.kill()
                process.wait()
            raise
        finally:
            selector.close()
            process.stdout.close()
        try:
            returncode = process.wait(timeout=max(0.001, deadline - time.monotonic()))
        except subprocess.TimeoutExpired as error:
            process.kill()
            process.wait()
            raise RuntimeError(f"git {' '.join(args)} timed out") from error
        if returncode != 0:
            stderr_file.seek(0)
            detail = stderr_file.read(65537).decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"git {' '.join(args)} failed: {detail}")
        return bytes(payload)


def _limit_review_control_pack_file() -> None:
    import resource

    soft_cap, hard_cap = resource.getrlimit(resource.RLIMIT_FSIZE)
    bounded = MAX_REVIEW_CONTROL_PACK_BYTES
    if soft_cap != resource.RLIM_INFINITY:
        bounded = min(bounded, soft_cap)
    if hard_cap != resource.RLIM_INFINITY:
        bounded = min(bounded, hard_cap)
    resource.setrlimit(resource.RLIMIT_FSIZE, (bounded, hard_cap))


def _clear_review_pack_directory(pack_directory: Path) -> None:
    for path in pack_directory.iterdir():
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)


def _pack_review_control_objects(
    repo: Path, pack_root: Path, object_ids: set[str]
) -> str:
    pack_directory = pack_root.parent
    try:
        result = subprocess.run(
            [
                os.fspath(GIT_BIN),
                *_TRUSTED_GIT_OPTIONS,
                "-C",
                os.fspath(repo),
                "pack-objects",
                "--quiet",
                os.fspath(pack_root),
            ],
            input=("\n".join(sorted(object_ids)) + "\n").encode("ascii"),
            capture_output=True,
            env=_git_env(),
            timeout=120,
            preexec_fn=_limit_review_control_pack_file,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(
                "review control object pack exceeds the bounded size limit"
            )
        total_bytes = sum(
            path.stat().st_size
            for path in pack_directory.iterdir()
            if path.is_file() and not path.is_symlink()
        )
        if total_bytes > MAX_REVIEW_CONTROL_PACK_BYTES:
            raise RuntimeError(
                "review control object pack exceeds the bounded size limit"
            )
        packed = result.stdout.decode("ascii", errors="strict").strip()
        if not re.fullmatch(r"[0-9a-f]{40}", packed):
            raise RuntimeError("review control object pack is invalid")
        return packed
    except BaseException:
        _clear_review_pack_directory(pack_directory)
        raise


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


def _assert_secure_owned_path_components(
    path: Path, *, allow_missing_leaf: bool = False
) -> None:
    if not path.is_absolute() or Path(os.path.abspath(path)) != path:
        raise RuntimeError(f"deployment path is not absolute and normalized: {path}")
    current = Path(path.anchor)
    for index, component in enumerate(path.parts[1:]):
        current /= component
        leaf = index == len(path.parts[1:]) - 1
        try:
            metadata = current.lstat()
        except FileNotFoundError:
            if allow_missing_leaf and leaf:
                return
            raise
        if stat.S_ISLNK(metadata.st_mode):
            raise RuntimeError(f"deployment path contains a symlink: {current}")
        if metadata.st_uid not in {0, _effective_uid()}:
            raise RuntimeError(f"deployment path has an unsafe owner: {current}")
        sticky_root_directory = (
            stat.S_ISDIR(metadata.st_mode)
            and metadata.st_uid == 0
            and bool(metadata.st_mode & stat.S_ISVTX)
            and not leaf
        )
        if (
            metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
            and not sticky_root_directory
        ):
            raise RuntimeError(
                f"deployment path is group/world writable: {current}"
            )
        if not stat.S_ISDIR(metadata.st_mode):
            raise RuntimeError(f"deployment path component is not a directory: {current}")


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


def _atomic_install(
    source: Path,
    destination: Path,
    mode: int,
    transaction_id: str | None = None,
) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    suffix = transaction_id or str(os.getpid())
    temporary = destination.with_name(f".{destination.name}.{suffix}.tmp")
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
    _run_git(["-C", os.fspath(repo), "cat-file", "-e", f"{commit}^{{commit}}"])
    _run_git(
        ["-C", os.fspath(repo), "worktree", "add", "--detach", os.fspath(worktree), commit]
    )
    try:
        observed = _run_git(
            ["-C", os.fspath(worktree), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        if observed != commit:
            raise RuntimeError("detached release worktree did not resolve the requested commit")
        if _run_git(
            ["-C", os.fspath(worktree), "status", "--porcelain"],
            capture_output=True,
            text=True,
        ).stdout:
            raise RuntimeError("detached release worktree is not clean")
        yield worktree
    finally:
        _run_git(
            ["-C", os.fspath(repo), "worktree", "remove", "--force", os.fspath(worktree)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def _build_from_worktree(
    worktree: Path, source_venv: Path, uv_bin: Path, output: Path
) -> Path:
    output.mkdir(mode=0o700)
    epoch = _run_git(
        ["-C", os.fspath(worktree), "show", "-s", "--format=%ct", "HEAD"],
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
    _validate_health_url(url)
    with _NO_PROXY_OPENER.open(url, timeout=10) as response:
        if response.geturl() != url:
            raise RuntimeError("health response escaped the approved loopback URL")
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


def _service_definition_identity(systemctl: str, service: str) -> str:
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


def _service_identity(systemctl: str, service: str) -> str:
    _run([systemctl, "is-active", "--quiet", service])
    identity = _service_definition_identity(systemctl, service)
    confirmation = subprocess.run(
        [systemctl, "is-active", "--quiet", service],
        check=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if confirmation.returncode != 0:
        raise subprocess.CalledProcessError(
            confirmation.returncode,
            [systemctl, "is-active", "--quiet", service],
        )
    return identity


def _inactive_service_identity(systemctl: str, service: str) -> str:
    if not _service_is_inactive(systemctl, service):
        raise RuntimeError("previous inactive service unexpectedly became active")
    identity = _service_definition_identity(systemctl, service)
    if not _service_is_inactive(systemctl, service):
        raise RuntimeError("previous inactive service unexpectedly became active")
    return identity


def _service_is_inactive(systemctl: str, service: str) -> bool:
    """Return true only when the service is stably inactive or failed."""
    def read_state() -> str:
        state = subprocess.run(
            [
                systemctl,
                "show",
                service,
                "--property=LoadState",
                "--property=ActiveState",
                "--no-pager",
            ],
            check=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )
        if state.returncode != 0:
            raise RuntimeError("previous service state is unavailable")
        properties: dict[str, str] = {}
        for line in state.stdout.splitlines():
            key, separator, value = line.partition("=")
            if not separator or key in properties:
                raise RuntimeError("previous service state is unavailable")
            properties[key] = value
        if set(properties) != {"LoadState", "ActiveState"}:
            raise RuntimeError("previous service state is unavailable")
        if properties["LoadState"] != "loaded":
            raise RuntimeError("previous service state is unavailable")
        if properties["ActiveState"] not in {"inactive", "failed"}:
            raise RuntimeError("previous service is transitioning")
        return properties["ActiveState"]

    active = subprocess.run(
        [systemctl, "is-active", "--quiet", service],
        check=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if active.returncode == 0:
        return False
    if active.returncode != 3:
        raise RuntimeError("previous service state is unavailable")
    initial_state = read_state()
    confirmation = subprocess.run(
        [systemctl, "is-active", "--quiet", service],
        check=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if confirmation.returncode == 3:
        if read_state() != initial_state:
            raise RuntimeError("previous service is transitioning")
        return True
    if confirmation.returncode == 0:
        raise RuntimeError("previous service is transitioning")
    raise RuntimeError("previous service state is unavailable")


_TRANSIENT_EXEC_START_FIELDS = frozenset(
    {"start_time", "stop_time", "pid", "code", "status"}
)


def _stable_service_identity(identity: str) -> str:
    def stable_exec_start(match: re.Match[str]) -> str:
        fields = []
        for raw_field in match.group(1).split(";"):
            field = raw_field.strip()
            if not field:
                continue
            key = field.partition("=")[0].strip()
            if key not in _TRANSIENT_EXEC_START_FIELDS:
                fields.append(field)
        return "{ " + " ; ".join(fields) + " }"

    lines = []
    for line in identity.splitlines():
        if line.startswith("ExecStart="):
            line = re.sub(r"\{([^{}]*)\}", stable_exec_start, line)
        lines.append(line)
    return "\n".join(lines)


def _same_service_identity(observed: str, expected: str) -> bool:
    return _stable_service_identity(observed) == _stable_service_identity(expected)


class _HealthProbeUnavailable(RuntimeError):
    pass


def _probe(
    url: str,
    commit: str | None,
    attempts: int = 6,
    *,
    expected_identity: _HealthIdentity | None = None,
) -> bool:
    received_response = False
    last_unavailable: BaseException | None = None
    for attempt in range(attempts):
        try:
            status, payload = _read_health(url)
            received_response = True
            if status == 200 and payload.get("status") == "ok":
                identity_matches = expected_identity is None or (
                    _health_identity(payload) == expected_identity
                )
                if identity_matches and (
                    commit is None or payload.get("git_commit") == commit
                ):
                    return True
        except urllib.error.HTTPError:
            received_response = True
        except (
            urllib.error.URLError,
            TimeoutError,
            ConnectionError,
            OSError,
        ) as exc:
            last_unavailable = exc
        except (RuntimeError, ValueError, TypeError, UnicodeError):
            received_response = True
        if attempt + 1 < attempts:
            time.sleep(10)
    if not received_response:
        raise _HealthProbeUnavailable(
            "health endpoint was unavailable for every verification attempt"
        ) from last_unavailable
    return False


def _validate_health_url(url: str) -> None:
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise SystemExit("release: health URL must be exact loopback HTTP") from exc
    if (
        parsed.scheme != "http"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.hostname not in ALLOWED_HEALTH_HOSTS
        or port != HEALTH_PORT
        or parsed.path != HEALTH_PATH
        or parsed.query
        or parsed.fragment
    ):
        raise SystemExit("release: health URL must be exact loopback HTTP")


def _atomic_symlink(target: Path, link: Path) -> None:
    temporary = link.with_name(f".{link.name}.{os.getpid()}.tmp")
    with contextlib.suppress(FileNotFoundError):
        temporary.unlink()
    os.symlink(target, temporary)
    os.replace(temporary, link)
    directory_fd = os.open(link.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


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
    root: Path,
    active: Path,
    *,
    protected: tuple[Path, ...] = (),
    keep: int = 3,
    lazy_root: Path | None = None,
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
    if lazy_root is not None:
        _prune_lazy_install_targets(
            lazy_root, retained_release_names={release.name for release in retained}
        )


def _open_lazy_install_lock(
    root: Path, release_name: str, *, blocking: bool
) -> int:
    lock_path = root / f".{release_name}{LAZY_INSTALL_LOCK}"
    fd = os.open(
        lock_path,
        os.O_RDWR
        | os.O_CREAT
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0),
        0o600,
    )
    try:
        metadata = os.fstat(fd)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != _effective_uid()
            or metadata.st_nlink != 1
            or metadata.st_mode & (stat.S_IRWXG | stat.S_IRWXO)
        ):
            raise RuntimeError("unsafe install-lock metadata")
        operation = fcntl.LOCK_EX
        if not blocking:
            operation |= fcntl.LOCK_NB
        fcntl.flock(fd, operation)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _close_locked_fd(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _try_lock_lazy_generations(target: Path) -> list[int] | None:
    generations = target / LAZY_GENERATIONS
    if not (generations.exists() or generations.is_symlink()):
        return []
    locked: list[int] = []
    try:
        _assert_secure_owned_path(generations, directory=True)
        for generation in generations.iterdir():
            if LAZY_GENERATION_RE.fullmatch(generation.name) is None:
                raise RuntimeError("unexpected lazy-generation entry")
            _assert_secure_owned_path(generation, directory=True)
            lease = generation / LAZY_GENERATION_LEASE
            lease_fd = os.open(
                lease,
                os.O_RDWR
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0),
            )
            try:
                metadata = os.fstat(lease_fd)
                if (
                    not stat.S_ISREG(metadata.st_mode)
                    or metadata.st_uid != _effective_uid()
                    or metadata.st_nlink != 1
                    or metadata.st_mode & (stat.S_IRWXG | stat.S_IRWXO)
                ):
                    raise RuntimeError("unsafe generation-lease metadata")
                fcntl.flock(lease_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BaseException:
                os.close(lease_fd)
                raise
            locked.append(lease_fd)
        return locked
    except (BlockingIOError, FileNotFoundError, OSError, RuntimeError):
        for fd in locked:
            _close_locked_fd(fd)
        return None


def _unretire_lazy_install_target(root: Path, release_name: str) -> None:
    if re.fullmatch(r"[0-9a-f]{40}-[0-9a-f]{16}", release_name) is None:
        raise RuntimeError("invalid lazy-store release name")
    _assert_secure_owned_path(root, directory=True)
    lock_fd = _open_lazy_install_lock(root, release_name, blocking=True)
    generation_fds: list[int] = []
    try:
        retired = root / f".{release_name}{LAZY_RETIRED_MARKER}"
        if not (retired.exists() or retired.is_symlink()):
            return
        metadata = _assert_secure_owned_path(retired, directory=False)
        if metadata.st_nlink != 1 or metadata.st_size > 1024:
            raise RuntimeError("unsafe lazy-store retirement marker metadata")
        if retired.read_text(encoding="ascii").strip() != release_name:
            raise RuntimeError("lazy-store retirement marker does not match release")
        target = root / release_name
        if target.exists() or target.is_symlink():
            _assert_secure_owned_path(target, directory=True)
            locked_generations = _try_lock_lazy_generations(target)
            if locked_generations is None:
                raise RuntimeError(
                    "retired lazy store still has active or unverifiable generations"
                )
            generation_fds = locked_generations
            _remove_secure_path(target, directory=True)
        retired.unlink()
        _fsync_directory(root)
    finally:
        for generation_fd in generation_fds:
            _close_locked_fd(generation_fd)
        _close_locked_fd(lock_fd)


def _prune_lazy_install_targets(
    root: Path, *, retained_release_names: set[str]
) -> None:
    if not (root.exists() or root.is_symlink()):
        return
    _assert_secure_owned_path(root, directory=True)
    for target in root.iterdir():
        if not re.fullmatch(r"[0-9a-f]{40}-[0-9a-f]{16}", target.name):
            continue
        _assert_secure_owned_path(target, directory=True)
        if target.name in retained_release_names:
            continue
        marker = target / LAZY_ABI_STAMP
        try:
            fd = os.open(
                marker,
                os.O_RDONLY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0),
            )
            try:
                metadata = os.fstat(fd)
                if (
                    not stat.S_ISREG(metadata.st_mode)
                    or metadata.st_uid != _effective_uid()
                    or metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
                    or metadata.st_size > 1024
                ):
                    raise RuntimeError("unsafe marker metadata")
                marker_value = os.read(fd, 1025).decode("utf-8").strip()
            finally:
                os.close(fd)
            if LAZY_ABI_STAMP_RE.fullmatch(marker_value) is None:
                raise RuntimeError("invalid marker value")
        except (FileNotFoundError, OSError, RuntimeError, UnicodeDecodeError) as exc:
            print(
                "release: WARNING: preserving unverified lazy package target "
                f"{target}: {exc}",
                file=sys.stderr,
            )
            continue
        lock_fd = -1
        try:
            lock_fd = _open_lazy_install_lock(
                root, target.name, blocking=False
            )
        except (BlockingIOError, OSError, RuntimeError) as exc:
            print(
                "release: WARNING: preserving busy or unverifiable lazy package "
                f"target {target}: {exc}",
                file=sys.stderr,
            )
            continue
        generation_fds = _try_lock_lazy_generations(target)
        if generation_fds is None:
            _close_locked_fd(lock_fd)
            print(
                "release: WARNING: preserving lazy package target with active or "
                f"unverifiable generations {target}",
                file=sys.stderr,
            )
            continue
        try:
            retired = root / f".{target.name}{LAZY_RETIRED_MARKER}"
            if retired.exists() or retired.is_symlink():
                _assert_secure_owned_path(retired, directory=False)
            else:
                retired_fd = os.open(
                    retired,
                    os.O_WRONLY
                    | os.O_CREAT
                    | os.O_EXCL
                    | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_CLOEXEC", 0),
                    0o600,
                )
                try:
                    os.fchmod(retired_fd, 0o600)
                    payload = memoryview(f"{target.name}\n".encode("ascii"))
                    while payload:
                        written = os.write(retired_fd, payload)
                        if written <= 0:
                            raise OSError(
                                "short write while publishing lazy-store retirement"
                            )
                        payload = payload[written:]
                    os.fsync(retired_fd)
                finally:
                    os.close(retired_fd)
                _fsync_directory(root)
            _remove_secure_path(target, directory=True)
            staging_pattern = re.compile(
                rf"^\.{re.escape(target.name)}\.install-[0-9a-f]{{32}}$"
            )
            for staging in root.iterdir():
                if staging_pattern.fullmatch(staging.name) is None:
                    continue
                _assert_secure_owned_path(staging, directory=True)
                _remove_secure_path(staging, directory=True)
        finally:
            for generation_fd in generation_fds:
                _close_locked_fd(generation_fd)
            _close_locked_fd(lock_fd)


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


def _validate_review_control_commit(
    repo: Path, review_control_commit: str, release_commit: str
) -> None:
    if not re.fullmatch(r"[0-9a-f]{40}", review_control_commit):
        raise SystemExit("release: review control commit must be a full lowercase Git SHA")
    try:
        observed_control = _run_git(
            [
                "-C",
                os.fspath(repo),
                "rev-parse",
                "--verify",
                f"{review_control_commit}^{{commit}}",
            ],
            capture_output=True,
            text=True,
        ).stdout.strip()
    except subprocess.CalledProcessError as error:
        raise SystemExit("release: review control commit is unavailable") from error
    if observed_control != review_control_commit:
        raise SystemExit("release: review control commit did not resolve exactly")
    try:
        _run_git(
            [
                "-C",
                os.fspath(repo),
                "merge-base",
                "--is-ancestor",
                review_control_commit,
                release_commit,
            ]
        )
    except subprocess.CalledProcessError as error:
        raise SystemExit(
            "release: review control commit must be an ancestor of the release commit"
        ) from error
    if review_control_commit == release_commit:
        raise SystemExit(
            "release: review control commit must be a strict ancestor of the release commit"
        )
    tree = _run_git(
        [
            "-C",
            os.fspath(repo),
            "--literal-pathspecs",
            "ls-tree",
            "-z",
            "--full-tree",
            review_control_commit,
            "--",
            *REVIEW_CONTROL_PLANE_PATHS,
        ],
        capture_output=True,
    ).stdout
    entries: dict[str, tuple[str, str]] = {}
    for raw_entry in (entry for entry in tree.split(b"\0") if entry):
        try:
            raw_metadata, raw_path = raw_entry.split(b"\t", 1)
            mode, kind, object_sha = raw_metadata.decode("ascii").split()
            path = raw_path.decode("utf-8")
        except (UnicodeDecodeError, ValueError) as error:
            raise SystemExit("release: review control plane tree is malformed") from error
        if mode not in {"100644", "100755"} or kind != "blob":
            raise SystemExit("release: review control plane path is not a regular blob")
        entries[path] = (mode, object_sha)
    if set(entries) != set(REVIEW_CONTROL_PLANE_PATHS):
        raise SystemExit("release: review control commit is missing required runtime paths")
    for _path, (_mode, object_sha) in entries.items():
        size_raw = _run_git(
            [
                "-C",
                os.fspath(repo),
                "cat-file",
                "-s",
                object_sha,
            ],
            capture_output=True,
            text=True,
        ).stdout.strip()
        if not size_raw.isascii() or not size_raw.isdecimal():
            raise SystemExit("release: review control blob size is invalid")
        if int(size_raw) > MAX_REVIEW_CONTROL_BLOB_BYTES:
            raise SystemExit("release: review control blob exceeds the bounded size limit")
    workflow_blob = entries["scripts/eng_review_workflow.py"][1]
    try:
        workflow_bytes = _run_git_stdout_bounded(
            ["-C", os.fspath(repo), "cat-file", "blob", workflow_blob],
            max_bytes=MAX_REVIEW_CONTROL_BLOB_BYTES,
            limit_label="review control workflow",
        )
    except RuntimeError as error:
        raise SystemExit("release: review control workflow is unavailable") from error
    try:
        workflow_source = workflow_bytes.decode("utf-8", errors="strict")
        workflow_tree = ast.parse(workflow_source)
    except (UnicodeDecodeError, SyntaxError) as error:
        raise SystemExit("release: review control runtime schema is incompatible") from error
    declaration_nodes = [
        node
        for node in workflow_tree.body
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id == "REVIEW_RUNTIME_SCHEMA_VERSION"
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, int)
        and not isinstance(node.value.value, bool)
    ]
    schema_stores = [
        node
        for node in ast.walk(workflow_tree)
        if isinstance(node, ast.Name)
        and node.id == "REVIEW_RUNTIME_SCHEMA_VERSION"
        and isinstance(node.ctx, (ast.Store, ast.Del))
    ]
    if (
        len(declaration_nodes) != 1
        or declaration_nodes[0].value.value != REVIEW_RUNTIME_SCHEMA_VERSION
        or schema_stores != [declaration_nodes[0].targets[0]]
    ):
        raise SystemExit("release: review control runtime schema is incompatible")


def _validate_prepare(args: argparse.Namespace) -> tuple[Path, Path]:
    _validate_artifact(args)
    _assert_secure_owned_path(args.repo, directory=True)
    _validate_review_control_commit(
        args.repo, args.review_control_commit, args.commit
    )
    source_python = Path(os.path.abspath(args.source_python))
    source_venv = source_python.parent.parent
    if source_python != source_venv / "bin" / "python" or not (
        source_venv / "pyvenv.cfg"
    ).is_file():
        raise SystemExit("release: source Python must be the canonical venv bin/python path")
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
        _fsync_directory(directory)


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


def _materialize_operator_source(
    repo: Path, control_commit: str, candidate_commit: str, destination: Path
) -> None:
    parent_output = _run_git(
        [
            "-C",
            os.fspath(repo),
            "show",
            "-s",
            "--format=%P",
            control_commit,
        ],
        capture_output=True,
        text=True,
    ).stdout.strip()
    control_parents = parent_output.split() if parent_output else []
    if any(not re.fullmatch(r"[0-9a-f]{40}", parent) for parent in control_parents):
        raise RuntimeError("review control parent set is invalid")
    exclusions = [f"^{parent}" for parent in control_parents]
    graph_output = _run_git_stdout_bounded(
        [
            "-C",
            os.fspath(repo),
            "rev-list",
            "--parents",
            candidate_commit,
            *exclusions,
        ],
        max_bytes=MAX_REVIEW_CONTROL_OBJECT_LIST_BYTES,
        limit_label="review control commit range",
    ).decode("ascii", errors="strict")
    graph: dict[str, tuple[str, ...]] = {}
    for line in graph_output.splitlines():
        parts = line.split()
        if not parts or any(not re.fullmatch(r"[0-9a-f]{40}", value) for value in parts):
            raise RuntimeError("review control commit range is invalid")
        graph[parts[0]] = tuple(parts[1:])
    if (
        control_commit not in graph
        or candidate_commit not in graph
        or not 0 < len(graph) <= MAX_REVIEW_CONTROL_COMMITS
    ):
        raise RuntimeError("review control ancestry exceeds the release bound")

    boundary_parents = {
        parent
        for parents in graph.values()
        for parent in parents
        if parent not in graph
    }
    destination.mkdir(mode=0o755)
    _run_git(["init", "--quiet", os.fspath(destination)])
    object_ids: set[str] = {*graph, *boundary_parents}
    # Keep the complete bounded commit graph, but include file data only for
    # the exact control/candidate snapshots. Intermediate-only blobs are not a
    # review surface and can otherwise bypass the final-diff size bound.
    for revision in (control_commit, candidate_commit):
        root_tree = _run_git(
            ["-C", os.fspath(repo), "rev-parse", f"{revision}^{{tree}}"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        if not re.fullmatch(r"[0-9a-f]{40}", root_tree):
            raise RuntimeError("review control snapshot tree is invalid")
        object_ids.add(root_tree)
        snapshot = _run_git_stdout_bounded(
            [
                "-C",
                os.fspath(repo),
                "ls-tree",
                "-r",
                "-t",
                "-z",
                "--full-tree",
                revision,
            ],
            max_bytes=MAX_REVIEW_CONTROL_OBJECT_LIST_BYTES,
            limit_label="review control snapshot",
        )
        for entry in (item for item in snapshot.split(b"\0") if item):
            try:
                metadata, _path = entry.split(b"\t", 1)
                _mode, kind, raw_object_id = metadata.split()
                object_id = raw_object_id.decode("ascii", errors="strict")
            except (UnicodeDecodeError, ValueError) as error:
                raise RuntimeError("review control snapshot is invalid") from error
            if kind not in {b"blob", b"tree", b"commit"} or not re.fullmatch(
                r"[0-9a-f]{40}", object_id
            ):
                raise RuntimeError("review control snapshot is invalid")
            if kind != b"commit":
                object_ids.add(object_id)
    if len(object_ids) > MAX_REVIEW_CONTROL_OBJECTS:
        raise RuntimeError("review control object range exceeds the release bound")
    pack_root = destination / ".git" / "objects" / "pack" / "review"
    _pack_review_control_objects(repo, pack_root, object_ids)
    if boundary_parents:
        shallow = destination / ".git" / "shallow"
        shallow.write_text("\n".join(sorted(boundary_parents)) + "\n", encoding="ascii")
        os.chmod(shallow, 0o400)
    _run_git(
        [
            "-C",
            os.fspath(destination),
            "checkout",
            "--quiet",
            "--detach",
            control_commit,
        ]
    )
    observed = _run_git(
        ["-C", os.fspath(destination), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
    ).stdout.strip()
    status = _run_git(
        ["-C", os.fspath(destination), "status", "--porcelain=v1"],
        capture_output=True,
        text=True,
    ).stdout
    try:
        _run_git(
            [
                "-C",
                os.fspath(destination),
                "merge-base",
                "--is-ancestor",
                control_commit,
                candidate_commit,
            ]
        )
    except subprocess.CalledProcessError as error:
        raise RuntimeError(
            "immutable operator source lacks the candidate ancestry"
        ) from error
    if observed != control_commit or status:
        raise RuntimeError("immutable operator source did not resolve the requested commit")


def _review_runtime_metadata(
    *,
    operator_root: Path,
    release_python: Path,
    executables: dict[str, Path],
) -> dict[str, object]:
    if set(executables) != set(DEFAULT_REVIEW_EXECUTABLES):
        raise RuntimeError("engineering review executable set is incomplete")
    control_commit = _run_git(
        [
            "-C",
            os.fspath(operator_root),
            "rev-parse",
            "--verify",
            "HEAD^{commit}",
        ],
        capture_output=True,
        text=True,
    ).stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}", control_commit):
        raise RuntimeError("engineering review control commit is invalid")
    payload: dict[str, object] = {
        "schema_version": REVIEW_RUNTIME_SCHEMA_VERSION,
        "operator_root": os.fspath(operator_root.resolve(strict=True)),
        "approved_control_plane_commit": control_commit,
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
    runtime_sources = {
        "eng_review_workflow": operator_root
        / "profile_templates"
        / "engineering"
        / "runtime"
        / "eng_review_workflow",
        "eng_eval": worktree
        / "profile_templates"
        / "engineering"
        / "runtime"
        / "eng_eval",
    }
    for name, source in runtime_sources.items():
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

    def __init__(
        self,
        payload_root: Path,
        profile_roots: tuple[Path, ...],
        transaction_id: str | None = None,
    ) -> None:
        self.payload_root = payload_root
        self.profile_roots = profile_roots
        self.transaction_id = transaction_id or str(os.getpid())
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

        staged = target.with_name(f".{target.name}.staged.{self.transaction_id}")
        backup = target.with_name(f".{target.name}.rollback.{self.transaction_id}")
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


def _precompile_release_bytecode(release_python: Path, final_release: Path) -> None:
    """Byte-compile the release's library tree before it is digested and sealed.

    The release venv is intentionally built with PYTHONDONTWRITEBYTECODE=1, so
    without this pass the first runtime import that reaches a module with no
    cached bytecode (e.g. the virtualenv-seeded ``_virtualenv.py`` loaded via a
    ``.pth`` hook from an env-scrubbed subprocess, where the launcher's
    PYTHONDONTWRITEBYTECODE export does not apply) writes a ``__pycache__``
    entry into the sealed tree and invalidates the recorded tree digest — the
    exact self-invalidation class that took down the 2f5b3e0a release. Compiling
    everything up front puts every ``.pyc`` inside the signed digest;
    ``checked-hash`` invalidation embeds the source hash so a healthy runtime
    never rewrites them. Vendored files that do not compile are skipped: an
    uncompilable module cannot produce runtime bytecode either.

    The bulk ``compileall`` pass is fast but its exit status conflates a
    tolerable vendored ``SyntaxError`` with an environmental failure (OOM,
    interrupt, transient FS error) that would silently leave a *compilable*
    module without a ``.pyc``. Because the gateway runs as root — which bypasses
    the sealed tree's read-only mode — a single such miss lets a first-boot
    import write bytecode and re-arm the self-invalidation. A reconciliation
    pass therefore proves completeness: every ``.py`` must end with a matching
    ``.pyc``, except those that genuinely fail to compile; any other gap raises
    and fails the deploy.
    """
    library_root = final_release / "lib"
    if not library_root.is_dir():
        raise RuntimeError("release library tree is missing before bytecode compilation")
    compile_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONNOUSERSITE": "1",
    }
    subprocess.run(
        [
            os.fspath(release_python),
            "-I",
            "-m",
            "compileall",
            "-q",
            "--invalidation-mode",
            "checked-hash",
            os.fspath(library_root),
        ],
        check=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=compile_env,
    )
    # Completeness reconciliation: heal any compilable module the bulk pass
    # missed, tolerate only genuine SyntaxError, and fail on anything else.
    reconcile = (
        "import sys, pathlib, py_compile\n"
        "from importlib.util import cache_from_source\n"
        "from py_compile import PycInvalidationMode, PyCompileError\n"
        "root = pathlib.Path(sys.argv[1])\n"
        "healed = tolerated = 0\n"
        "failures = []\n"
        "for src in root.rglob('*.py'):\n"
        "    try:\n"
        "        cache = pathlib.Path(cache_from_source(str(src)))\n"
        "    except (NotImplementedError, ValueError):\n"
        "        continue\n"
        "    if cache.exists():\n"
        "        continue\n"
        "    try:\n"
        "        py_compile.compile(str(src), doraise=True, quiet=1,\n"
        "            invalidation_mode=PycInvalidationMode.CHECKED_HASH)\n"
        "        healed += 1\n"
        "    except PyCompileError:\n"
        "        tolerated += 1\n"
        "    except Exception as exc:\n"
        "        failures.append('%s: %s: %s' % (src, type(exc).__name__, exc))\n"
        "if failures:\n"
        "    sys.stderr.write('\\n'.join(failures))\n"
        "    sys.exit(3)\n"
    )
    result = subprocess.run(
        [os.fspath(release_python), "-I", "-c", reconcile, os.fspath(library_root)],
        check=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        env=compile_env,
    )
    if result.returncode != 0:
        detail = (result.stderr or "").strip()
        raise RuntimeError(
            "release bytecode precompilation is incomplete; "
            f"a first-boot import could self-invalidate the sealed tree: {detail}"
        )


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
                for inherited in (
                    "PYTHONPATH",
                    "PYTHONHOME",
                    "PYTHONSTARTUP",
                    "PYTHONINSPECT",
                ):
                    env.pop(inherited, None)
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
                            *[
                                arg
                                for extra in RELEASE_VENV_EXTRAS
                                for arg in ("--extra", extra)
                            ],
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
                    smoke_root = temporary_root / "smoke"
                    smoke_root.mkdir(mode=0o700)
                    _run(
                        [
                            os.fspath(release_python),
                            "-I",
                            "-c",
                            (
                                "import pathlib, sys\n"
                                "import gateway.platforms.api_server as gateway_module\n"
                                "import hermes_cli.main as cli_module\n"
                                "from mcp.server.fastmcp import FastMCP\n"
                                "root = pathlib.Path(sys.argv[1]).resolve()\n"
                                "assert FastMCP is not None\n"
                                "for module in (gateway_module, cli_module):\n"
                                "    source = pathlib.Path(module.__file__).resolve()\n"
                                "    if not source.is_relative_to(root):\n"
                                "        raise SystemExit("
                                "f'prepare smoke imported outside release: {source}')\n"
                            ),
                            os.fspath(final_release),
                        ],
                        env=env,
                        cwd=smoke_root,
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
                    release_uv = final_release / RELEASE_UV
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
                        release_uv: args.uv_bin,
                    }
                    for destination, source in control_sources.items():
                        _assert_secure_owned_path(source, directory=False)
                        _copy_approved_artifact(source, destination, _sha256(source))
                    os.chmod(launcher, 0o555)
                    os.chmod(verifier, 0o444)
                    os.chmod(unit, 0o444)
                    os.chmod(release_uv, 0o555)
                    operator_source = final_release / "operator-source"
                    _materialize_operator_source(
                        args.repo,
                        args.review_control_commit,
                        args.commit,
                        operator_source,
                    )
                    for bytecode in final_release.rglob("*.py[co]"):
                        bytecode.unlink()
                    for cache in sorted(
                        (path for path in final_release.rglob("__pycache__") if path.is_dir()),
                        key=lambda item: len(item.parts),
                        reverse=True,
                    ):
                        with contextlib.suppress(OSError):
                            cache.rmdir()
                    # Recompile deterministically AFTER the strip above: the
                    # strip removes incidental build-time bytecode, this pass
                    # puts a reproducible checked-hash .pyc for every library
                    # module inside the digested tree so first-boot imports
                    # have nothing left to write (see _precompile_release_bytecode).
                    _precompile_release_bytecode(release_python, final_release)
                    profile_trees = _stage_profile_payload(
                        worktree,
                        final_release,
                        operator_source,
                        release_python,
                    )
                    _seal_release_files(final_release)
                    _seal_release_directories(final_release)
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
                    _write_release_manifest(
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
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != _effective_uid()
        or metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
    ):
        raise RuntimeError(f"release control path ownership, mode, or type is unsafe: {path}")
    return _PathSnapshot(True, path.read_bytes(), stat.S_IMODE(metadata.st_mode))


def _write_release_manifest(path: Path, payload: dict[str, object]) -> None:
    release_root = path.parent
    metadata = release_root.lstat()
    if not stat.S_ISDIR(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) != 0o555:
        raise RuntimeError("prepared release root is not sealed")
    os.chmod(release_root, 0o755)
    try:
        release_manifest.write_manifest(path, payload)
    finally:
        os.chmod(release_root, 0o555)
        _fsync_directory(release_root)
        _fsync_directory(release_root.parent)


def _install_release_signature(
    source: Path, destination: Path, expected_sha256: str
) -> None:
    release_root = destination.parent
    metadata = release_root.lstat()
    if not stat.S_ISDIR(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) != 0o555:
        raise RuntimeError("prepared release root is not sealed")
    os.chmod(release_root, 0o755)
    try:
        _copy_approved_artifact(source, destination, expected_sha256)
    finally:
        os.chmod(release_root, 0o555)
        _fsync_directory(release_root)
        _fsync_directory(release_root.parent)


def _remove_failed_release_signature(signature: Path) -> None:
    release_root = signature.parent
    _assert_secure_owned_path(release_root, directory=True)
    metadata = signature.lstat()
    if metadata.st_uid != _effective_uid():
        raise RuntimeError("failed release signature has an unsafe owner")
    if stat.S_ISREG(metadata.st_mode):
        if metadata.st_nlink != 1:
            raise RuntimeError("failed release signature has unsafe hard links")
    elif not stat.S_ISLNK(metadata.st_mode):
        raise RuntimeError("failed release signature has an unsafe type")
    os.chmod(release_root, 0o755)
    try:
        signature.unlink()
        _fsync_directory(release_root)
    finally:
        os.chmod(release_root, 0o555)
        _fsync_directory(release_root)
        _fsync_directory(release_root.parent)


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
    try:
        release_manifest._validate_payload(payload)
    except release_manifest.ManifestError:
        # Predecessor releases installed before a tree-algorithm upgrade
        # cannot pass full modern validation, but rollback bookkeeping only
        # needs the predecessor's commit identity. Accept a legacy manifest
        # only when its commit is well-formed, its tree algorithm is a
        # genuinely different (older) scheme, and the commit matches the
        # immutable release directory name it lives in.
        commit = payload.get("git_commit")
        algorithm = payload.get("tree_algorithm")
        if (
            isinstance(commit, str)
            and re.fullmatch(r"[0-9a-f]{40}", commit)
            and isinstance(algorithm, str)
            and algorithm
            and algorithm != release_manifest.TREE_ALGORITHM
            and path.name.startswith(f"{commit}-")
        ):
            return commit
        raise
    return str(payload["git_commit"])


def _write_ledger(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    data = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.unlink(missing_ok=True)
    fd = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o444,
    )
    try:
        with os.fdopen(fd, "wb", closefd=False) as handle:
            handle.write(data)
            handle.flush()
            os.fchmod(handle.fileno(), 0o444)
            os.fsync(handle.fileno())
        os.link(temporary, path, follow_symlinks=False)
        _fsync_directory(path.parent)
    finally:
        os.close(fd)
        if temporary.exists() or temporary.is_symlink():
            temporary.unlink()
            _fsync_directory(path.parent)


class _ProfileTarget(NamedTuple):
    source: Path
    target: Path
    directory: bool
    mode: int


def _profile_target_layout(
    payload_root: Path, profile_roots: tuple[Path, ...]
) -> list[_ProfileTarget]:
    targets: list[_ProfileTarget] = []
    for root in profile_roots:
        for profile, skills in PROFILE_SKILLS.items():
            skills_root = root / profile / "skills"
            for skill in skills:
                source = payload_root / profile / "skills" / skill
                targets.append(
                    _ProfileTarget(
                        source,
                        skills_root / skill,
                        True,
                        0,
                    )
                )
        runtime_root = root / "engineering" / "runtime"
        for name, mode in (
            ("eng_review_workflow", 0o555),
            ("eng_eval", 0o555),
            ("operator-root", 0o600),
            ("review-runtime.json", 0o600),
        ):
            source = payload_root / "engineering" / "runtime" / name
            targets.append(_ProfileTarget(source, runtime_root / name, False, mode))
    return targets


def _profile_targets(
    payload_root: Path, profile_roots: tuple[Path, ...]
) -> list[_ProfileTarget]:
    for root in profile_roots:
        _assert_secure_owned_path(root, directory=True)
        for profile in PROFILE_SKILLS:
            _assert_secure_owned_path(root / profile, directory=True)
            _assert_secure_owned_path(root / profile / "skills", directory=True)
        _assert_secure_owned_path(root / "engineering" / "runtime", directory=True)
    targets: list[_ProfileTarget] = []
    for item in _profile_target_layout(payload_root, profile_roots):
        metadata = _assert_secure_owned_path(item.source, directory=item.directory)
        mode = stat.S_IMODE(metadata.st_mode) if item.directory else item.mode
        targets.append(item._replace(mode=mode))
    return targets


def _fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _validate_owned_tree(path: Path) -> None:
    for entry in (path, *path.rglob("*")):
        metadata = entry.lstat()
        if metadata.st_uid != _effective_uid() or metadata.st_mode & (
            stat.S_IWGRP | stat.S_IWOTH
        ):
            raise RuntimeError(f"deployment tree ownership or mode is unsafe: {entry}")
        if not (stat.S_ISREG(metadata.st_mode) or stat.S_ISDIR(metadata.st_mode)):
            raise RuntimeError(f"deployment tree contains an unsafe path type: {entry}")


def _fsync_tree(path: Path) -> None:
    _validate_owned_tree(path)
    files = [entry for entry in path.rglob("*") if entry.is_file()]
    for entry in files:
        fd = os.open(entry, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    directories = [path, *(entry for entry in path.rglob("*") if entry.is_dir())]
    for directory in sorted(directories, key=lambda item: len(item.parts), reverse=True):
        _fsync_directory(directory)


def _path_state(path: Path, *, directory: bool) -> tuple[str, int]:
    metadata = _assert_secure_owned_path(path, directory=directory)
    if directory:
        _validate_owned_tree(path)
    return release_manifest.path_sha256(path), stat.S_IMODE(metadata.st_mode)


def _remove_secure_path(path: Path, *, directory: bool) -> None:
    _assert_secure_owned_path(path, directory=directory)
    if directory:
        _validate_owned_tree(path)
        shutil.rmtree(path)
    else:
        path.unlink()
    _fsync_directory(path.parent)


def _atomic_json(path: Path, payload: dict[str, object], mode: int) -> None:
    if path.exists() or path.is_symlink():
        metadata = _assert_secure_owned_path(path, directory=False)
        if stat.S_IMODE(metadata.st_mode) != mode:
            raise RuntimeError(f"deployment JSON mode is unsafe: {path}")
    data = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode(
        "ascii"
    )
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.unlink(missing_ok=True)
    fd = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        mode,
    )
    try:
        with os.fdopen(fd, "wb", closefd=False) as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    finally:
        os.close(fd)
        temporary.unlink(missing_ok=True)


def _read_secure_json(path: Path, *, mode: int) -> dict[str, object]:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        metadata = os.fstat(fd)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != _effective_uid()
            or stat.S_IMODE(metadata.st_mode) != mode
            or metadata.st_size > 1024 * 1024
        ):
            raise RuntimeError(f"deployment JSON ownership, mode, or type is unsafe: {path}")
        with os.fdopen(fd, "r", encoding="ascii", closefd=False) as handle:
            payload = json.load(handle)
    finally:
        os.close(fd)
    if not isinstance(payload, dict):
        raise RuntimeError(f"deployment JSON is not an object: {path}")
    return payload


def _binding_digest(binding: dict[str, object]) -> str:
    encoded = json.dumps(binding, sort_keys=True, separators=(",", ":")).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


def _activation_binding(
    args: argparse.Namespace,
    final_release: Path,
    payload: dict[str, object],
    profile_targets: list[_ProfileTarget],
) -> dict[str, object]:
    controls = (
        (args.launcher_install, final_release / RELEASE_LAUNCHER, 0o555),
        (args.verifier_install, final_release / RELEASE_VERIFIER, 0o555),
        (args.unit_install, final_release / RELEASE_UNIT, 0o444),
    )
    return {
        "schema_version": 1,
        "git_commit": args.commit,
        "artifact_basename": args.artifact.name,
        "artifact_sha256": args.artifact_sha256,
        "manifest_sha256": args.manifest_sha256,
        "signature_sha256": args.signature_sha256,
        "release_public_key_sha256": args.release_public_key_sha256,
        "tree_sha256": payload["tree_sha256"],
        "signature_source": os.fspath(args.signature),
        "public_key": os.fspath(args.public_key),
        "release_root": os.fspath(args.release_root),
        "release": os.fspath(final_release),
        "current_link": os.fspath(args.current_link),
        "previous_link": os.fspath(args.previous_link),
        "ledger_root": os.fspath(args.ledger_root),
        "service": args.service,
        "health_url": args.health_url,
        "controls": [
            {
                "target": os.fspath(target),
                "source": os.fspath(source),
                "digest": _sha256(source),
                "mode": mode,
            }
            for target, source, mode in controls
        ],
        "profiles": [
            {
                "target": os.fspath(item.target),
                "source": os.fspath(item.source),
                "directory": item.directory,
                "digest": release_manifest.path_sha256(item.source),
                "mode": item.mode,
            }
            for item in profile_targets
        ],
    }


def _recovery_binding(
    journal: dict[str, object],
    args: argparse.Namespace,
    final_release: Path,
    profile_roots: tuple[Path, ...],
) -> tuple[dict[str, object], list[_ProfileTarget]]:
    """Recover the root-owned transaction binding without reading candidate files."""
    binding = journal.get("binding")
    if not isinstance(binding, dict):
        raise RuntimeError("activation journal binding is invalid")
    binding_sha256 = journal.get("binding_sha256")
    if (
        not isinstance(binding_sha256, str)
        or not re.fullmatch(r"[0-9a-f]{64}", binding_sha256)
        or _binding_digest(binding) != binding_sha256
    ):
        raise RuntimeError("activation journal binding digest is invalid")
    exact = {
        "schema_version": 1,
        "git_commit": args.commit,
        "artifact_basename": args.artifact.name,
        "artifact_sha256": args.artifact_sha256,
        "manifest_sha256": args.manifest_sha256,
        "signature_sha256": args.signature_sha256,
        "release_public_key_sha256": args.release_public_key_sha256,
        "signature_source": os.fspath(args.signature),
        "public_key": os.fspath(args.public_key),
        "release_root": os.fspath(args.release_root),
        "release": os.fspath(final_release),
        "current_link": os.fspath(args.current_link),
        "previous_link": os.fspath(args.previous_link),
        "ledger_root": os.fspath(args.ledger_root),
        "service": args.service,
        "health_url": args.health_url,
    }
    if set(binding) != {*exact, "tree_sha256", "controls", "profiles"} or any(
        binding.get(key) != value for key, value in exact.items()
    ):
        raise RuntimeError("activation journal binding does not match the approved deployment")
    if not isinstance(binding.get("tree_sha256"), str) or not re.fullmatch(
        r"[0-9a-f]{64}", str(binding["tree_sha256"])
    ):
        raise RuntimeError("activation journal tree digest is invalid")

    expected_controls = (
        (args.launcher_install, final_release / RELEASE_LAUNCHER, 0o555),
        (args.verifier_install, final_release / RELEASE_VERIFIER, 0o555),
        (args.unit_install, final_release / RELEASE_UNIT, 0o444),
    )
    controls = binding.get("controls")
    if not isinstance(controls, list) or len(controls) != len(expected_controls):
        raise RuntimeError("activation journal control binding is invalid")
    for item, (target, source, mode) in zip(
        controls, expected_controls, strict=True
    ):
        if (
            not isinstance(item, dict)
            or set(item) != {"target", "source", "digest", "mode"}
            or item.get("target") != os.fspath(target)
            or item.get("source") != os.fspath(source)
            or item.get("mode") != mode
            or not isinstance(item.get("digest"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", str(item["digest"]))
        ):
            raise RuntimeError("activation journal control binding is invalid")

    profile_targets = _profile_target_layout(
        final_release / "profile-control", profile_roots
    )
    profiles = binding.get("profiles")
    if not isinstance(profiles, list) or len(profiles) != len(profile_targets):
        raise RuntimeError("activation journal profile binding is invalid")
    for item, expected in zip(profiles, profile_targets, strict=True):
        if (
            not isinstance(item, dict)
            or set(item) != {"target", "source", "directory", "digest", "mode"}
            or item.get("target") != os.fspath(expected.target)
            or item.get("source") != os.fspath(expected.source)
            or item.get("directory") is not expected.directory
            or not isinstance(item.get("digest"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", str(item["digest"]))
            or not isinstance(item.get("mode"), int)
            or not 0 <= int(item["mode"]) <= 0o7777
            or int(item["mode"]) & (stat.S_IWGRP | stat.S_IWOTH)
            or (not expected.directory and item["mode"] != expected.mode)
        ):
            raise RuntimeError("activation journal profile binding is invalid")
    return binding, profile_targets


def _transaction_paths(
    args: argparse.Namespace, final_release: Path
) -> tuple[Path, Path, Path]:
    journal = args.ledger_root / f".{final_release.name}.activation.json"
    backup = args.ledger_root / f".{final_release.name}.activation-backup"
    ledger = args.ledger_root / f"{final_release.name}.json"
    return journal, backup, ledger


def _backup_existing_path(
    source: Path, destination: Path, *, directory: bool, mode: int, digest: str
) -> None:
    if directory:
        _validate_owned_tree(source)
        _copy_profile_tree(source, destination)
        os.chmod(destination, mode)
        _fsync_tree(destination)
    else:
        _copy_approved_artifact(source, destination, digest)
        os.chmod(destination, mode)
        fd = os.open(destination, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    _fsync_directory(destination.parent)


def _snapshot_for_journal(
    path: Path,
    backup_root: Path,
    backup_name: str,
    *,
    directory: bool,
) -> dict[str, object]:
    backup = backup_root / backup_name
    try:
        digest, mode = _path_state(path, directory=directory)
    except FileNotFoundError:
        return {
            "target": os.fspath(path),
            "backup": backup_name,
            "directory": directory,
            "existed": False,
            "digest": None,
            "mode": None,
        }
    _backup_existing_path(
        path,
        backup,
        directory=directory,
        mode=mode,
        digest=digest,
    )
    return {
        "target": os.fspath(path),
        "backup": backup_name,
        "directory": directory,
        "existed": True,
        "digest": digest,
        "mode": mode,
    }


def _health_to_json(identity: _HealthIdentity | None) -> list[str | None] | None:
    return list(identity) if identity is not None else None


def _health_from_json(value: object) -> _HealthIdentity | None:
    if value is None:
        return None
    if (
        not isinstance(value, list)
        or len(value) != 3
        or not isinstance(value[0], str)
        or not isinstance(value[1], str)
        or (value[2] is not None and not isinstance(value[2], str))
    ):
        raise RuntimeError("activation journal has an invalid health identity")
    return _HealthIdentity(value[0], value[1], value[2])


def _ledger_payload(
    args: argparse.Namespace,
    final_release: Path,
    payload: dict[str, object],
    binding_sha256: str,
    previous: Path | None,
) -> dict[str, object]:
    return {
        "schema_version": 2,
        "deployed_at": datetime.now(UTC)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z"),
        "binding_sha256": binding_sha256,
        "git_commit": args.commit,
        "artifact_basename": args.artifact.name,
        "artifact_sha256": args.artifact_sha256,
        "manifest_sha256": args.manifest_sha256,
        "signature_sha256": args.signature_sha256,
        "release_public_key_sha256": args.release_public_key_sha256,
        "tree_sha256": payload["tree_sha256"],
        "release": os.fspath(final_release),
        "previous": os.fspath(previous) if previous else None,
        "service": args.service,
        "health_url": args.health_url,
    }


def _new_activation_journal(
    args: argparse.Namespace,
    final_release: Path,
    payload: dict[str, object],
    binding: dict[str, object],
    profile_targets: list[_ProfileTarget],
    previous: Path | None,
    previous_service_identity: str,
    previous_service_active: bool,
    bootstrap_health_identity: _HealthIdentity | None,
    previous_link_snapshot: _LinkSnapshot,
) -> dict[str, object]:
    journal_path, backup_root, _ledger_path = _transaction_paths(args, final_release)
    if backup_root.exists() or backup_root.is_symlink():
        _assert_secure_owned_path(backup_root, directory=True)
        _validate_owned_tree(backup_root)
        shutil.rmtree(backup_root)
        _fsync_directory(backup_root.parent)
    backup_root.mkdir(mode=0o700)
    controls = [
        _snapshot_for_journal(
            Path(item["target"]),
            backup_root,
            f"control-{index}",
            directory=False,
        )
        for index, item in enumerate(binding["controls"])
    ]
    profiles = [
        _snapshot_for_journal(
            item.target,
            backup_root,
            f"profile-{index}",
            directory=item.directory,
        )
        for index, item in enumerate(profile_targets)
    ]
    _fsync_directory(backup_root)
    binding_sha256 = _binding_digest(binding)
    journal: dict[str, object] = {
        "schema_version": 2,
        "phase": "prepared",
        "binding": binding,
        "binding_sha256": binding_sha256,
        "previous": os.fspath(previous) if previous else None,
        "previous_commit": _release_commit(previous) if previous else None,
        "previous_service_identity": previous_service_identity,
        "previous_service_active": previous_service_active,
        "bootstrap_health_identity": _health_to_json(bootstrap_health_identity),
        "previous_link": {
            "existed": previous_link_snapshot.existed,
            "target": previous_link_snapshot.target,
        },
        "controls": controls,
        "profiles": profiles,
        "ledger": _ledger_payload(
            args, final_release, payload, binding_sha256, previous
        ),
        "candidate_service_identity": None,
    }
    _atomic_json(journal_path, journal, 0o600)
    return journal


def _journal_entries(
    journal: dict[str, object], name: str, count: int
) -> list[dict[str, object]]:
    value = journal.get(name)
    if not isinstance(value, list) or len(value) != count:
        raise RuntimeError(f"activation journal has an invalid {name} list")
    entries: list[dict[str, object]] = []
    for item in value:
        if not isinstance(item, dict):
            raise RuntimeError(f"activation journal has an invalid {name} entry")
        entries.append(item)
    return entries


def _validate_snapshot_entry(
    entry: dict[str, object],
    *,
    target: Path,
    backup_name: str,
    directory: bool,
) -> None:
    if set(entry) != {"target", "backup", "directory", "existed", "digest", "mode"}:
        raise RuntimeError("activation journal snapshot fields are invalid")
    if (
        entry["target"] != os.fspath(target)
        or entry["backup"] != backup_name
        or entry["directory"] is not directory
        or not isinstance(entry["existed"], bool)
    ):
        raise RuntimeError("activation journal snapshot path binding is invalid")
    if entry["existed"]:
        if (
            not isinstance(entry["digest"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", entry["digest"])
            or not isinstance(entry["mode"], int)
            or not 0 <= entry["mode"] <= 0o7777
        ):
            raise RuntimeError("activation journal snapshot metadata is invalid")
    elif entry["digest"] is not None or entry["mode"] is not None:
        raise RuntimeError("activation journal absent snapshot has metadata")


def _validate_release_path(path_text: object, release_root: Path) -> Path | None:
    if path_text is None:
        return None
    if not isinstance(path_text, str):
        raise RuntimeError("activation journal previous release path is invalid")
    path = Path(path_text)
    root = release_root.resolve(strict=True)
    target = path.resolve(strict=True)
    if path_text != os.fspath(target) or not target.is_relative_to(root):
        raise RuntimeError("activation journal previous release escaped the release root")
    _assert_secure_owned_path(target, directory=True)
    return target


def _validate_previous_link_snapshot(
    value: object, previous_link: Path, release_root: Path
) -> _LinkSnapshot:
    if not isinstance(value, dict) or set(value) != {"existed", "target"}:
        raise RuntimeError("activation journal previous-link snapshot is invalid")
    existed = value["existed"]
    target = value["target"]
    if not isinstance(existed, bool) or not isinstance(target, str):
        raise RuntimeError("activation journal previous-link metadata is invalid")
    if not existed:
        if target:
            raise RuntimeError("activation journal absent previous link has a target")
        return _LinkSnapshot(False)
    resolved = (
        Path(target)
        if Path(target).is_absolute()
        else previous_link.parent / Path(target)
    ).resolve(strict=True)
    if not resolved.is_relative_to(release_root.resolve(strict=True)):
        raise RuntimeError("activation journal previous link escaped the release root")
    _assert_secure_owned_path(resolved, directory=True)
    return _LinkSnapshot(True, target)


def _validate_activation_journal(
    journal: dict[str, object],
    args: argparse.Namespace,
    final_release: Path,
    binding: dict[str, object],
    profile_targets: list[_ProfileTarget],
) -> tuple[
    str,
    Path | None,
    _HealthIdentity | None,
    _LinkSnapshot,
    list[dict[str, object]],
    list[dict[str, object]],
]:
    required = {
        "schema_version",
        "phase",
        "binding",
        "binding_sha256",
        "previous",
        "previous_commit",
        "previous_service_identity",
        "previous_service_active",
        "bootstrap_health_identity",
        "previous_link",
        "controls",
        "profiles",
        "ledger",
        "candidate_service_identity",
    }
    schema_version = journal.get("schema_version")
    if schema_version == 1 and set(journal) == required - {"previous_service_active"}:
        if not isinstance(journal.get("previous_service_identity"), str):
            raise RuntimeError("activation journal service identity is invalid")
        journal["schema_version"] = 2
        journal["previous_service_active"] = True
    elif schema_version != 2 or set(journal) != required:
        raise RuntimeError("activation journal schema is invalid")
    phase = journal["phase"]
    if phase not in {"prepared", "rolled_back", "health_verified", "completed"}:
        raise RuntimeError("activation journal phase is invalid")
    binding_sha256 = _binding_digest(binding)
    if journal["binding"] != binding or journal["binding_sha256"] != binding_sha256:
        raise RuntimeError("activation journal does not match the approved deployment")
    previous = _validate_release_path(journal["previous"], args.release_root)
    previous_commit = journal["previous_commit"]
    if previous is None:
        if previous_commit is not None:
            raise RuntimeError("activation journal has a commit without a previous release")
    elif previous_commit != _release_commit(previous):
        raise RuntimeError("activation journal previous release commit changed")
    if not isinstance(journal["previous_service_identity"], str):
        raise RuntimeError("activation journal service identity is invalid")
    if not isinstance(journal["previous_service_active"], bool):
        raise RuntimeError("activation journal service state is invalid")
    bootstrap_health = _health_from_json(journal["bootstrap_health_identity"])
    previous_link = _validate_previous_link_snapshot(
        journal["previous_link"], args.previous_link, args.release_root
    )
    controls = _journal_entries(journal, "controls", len(binding["controls"]))
    for index, (entry, expected) in enumerate(zip(controls, binding["controls"], strict=True)):
        _validate_snapshot_entry(
            entry,
            target=Path(expected["target"]),
            backup_name=f"control-{index}",
            directory=False,
        )
    profiles = _journal_entries(journal, "profiles", len(profile_targets))
    for index, (entry, target) in enumerate(zip(profiles, profile_targets, strict=True)):
        _validate_snapshot_entry(
            entry,
            target=target.target,
            backup_name=f"profile-{index}",
            directory=target.directory,
        )
    ledger = journal["ledger"]
    if not isinstance(ledger, dict) or ledger.get("binding_sha256") != binding_sha256:
        raise RuntimeError("activation journal ledger binding is invalid")
    expected_ledger = _ledger_payload(args, final_release, binding, binding_sha256, previous)
    expected_ledger["tree_sha256"] = binding["tree_sha256"]
    expected_ledger["deployed_at"] = ledger.get("deployed_at")
    if not isinstance(ledger.get("deployed_at"), str) or ledger != expected_ledger:
        raise RuntimeError("activation journal ledger payload is invalid")
    candidate_identity = journal["candidate_service_identity"]
    if phase in {"health_verified", "completed"}:
        if not isinstance(candidate_identity, str):
            raise RuntimeError("activation journal lacks candidate service identity")
    elif candidate_identity is not None:
        raise RuntimeError("activation journal has a premature candidate identity")
    return (
        phase,
        previous,
        bootstrap_health,
        previous_link,
        controls,
        profiles,
    )


def _candidate_state(binding_entry: dict[str, object]) -> tuple[str, int]:
    digest = binding_entry.get("digest")
    mode = binding_entry.get("mode")
    if not isinstance(digest, str) or not isinstance(mode, int):
        raise RuntimeError("activation binding candidate metadata is invalid")
    return digest, mode


def _restore_snapshot(
    entry: dict[str, object],
    candidate: dict[str, object],
    backup_root: Path,
    transaction_id: str,
) -> None:
    target = Path(str(entry["target"]))
    directory = bool(entry["directory"])
    existed = bool(entry["existed"])
    old_state = (
        (str(entry["digest"]), int(entry["mode"])) if existed else None
    )
    candidate_state = _candidate_state(candidate)
    owned_symlink = False
    try:
        current_state = _path_state(target, directory=directory)
    except FileNotFoundError:
        current_state = None
    except RuntimeError:
        metadata = target.lstat()
        if stat.S_ISLNK(metadata.st_mode) and metadata.st_uid == _effective_uid():
            current_state = None
            owned_symlink = True
        else:
            raise
    if current_state not in {None, old_state, candidate_state}:
        raise RuntimeError(f"refusing to replace ambiguous transaction path: {target}")

    backup = backup_root / str(entry["backup"])
    if owned_symlink:
        target.unlink()
        _fsync_directory(target.parent)
    if existed:
        if _path_state(backup, directory=directory) != old_state:
            raise RuntimeError(f"activation backup changed: {backup}")
        if current_state != old_state:
            if current_state is not None:
                _remove_secure_path(target, directory=directory)
            temporary = target.with_name(f".{target.name}.restore.{transaction_id}")
            if temporary.exists() or temporary.is_symlink():
                if _path_state(temporary, directory=directory) != old_state:
                    raise RuntimeError(f"ambiguous restore debris: {temporary}")
                _remove_secure_path(temporary, directory=directory)
            _backup_existing_path(
                backup,
                temporary,
                directory=directory,
                mode=old_state[1],
                digest=old_state[0],
            )
            os.replace(temporary, target)
            _fsync_directory(target.parent)
    elif current_state == candidate_state:
        _remove_secure_path(target, directory=directory)

    staged = target.with_name(f".{target.name}.staged.{transaction_id}")
    rollback = target.with_name(f".{target.name}.rollback.{transaction_id}")
    restore = target.with_name(f".{target.name}.restore.{transaction_id}")
    for debris, allowed in (
        (staged, candidate_state),
        (rollback, old_state),
        (restore, old_state),
    ):
        if not (debris.exists() or debris.is_symlink()):
            continue
        if allowed is None or _path_state(debris, directory=directory) != allowed:
            raise RuntimeError(f"refusing to remove ambiguous transaction debris: {debris}")
        _remove_secure_path(debris, directory=directory)
    final_state = None
    try:
        final_state = _path_state(target, directory=directory)
    except FileNotFoundError:
        pass
    if final_state != old_state:
        raise RuntimeError(f"activation rollback did not restore exact state: {target}")


def _link_resolved(path: Path, *, strict: bool = True) -> Path | None:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISLNK(metadata.st_mode) or metadata.st_uid != _effective_uid():
        raise RuntimeError(f"release link has unsafe type or owner: {path}")
    raw = Path(os.readlink(path))
    return (raw if raw.is_absolute() else path.parent / raw).resolve(strict=strict)


def _restore_activation_links(
    args: argparse.Namespace,
    final_release: Path,
    previous: Path | None,
    previous_link: _LinkSnapshot,
) -> None:
    current = _link_resolved(args.current_link, strict=False)
    allowed_current = {final_release.resolve(strict=False), previous}
    if current not in allowed_current:
        raise RuntimeError("current release link has an ambiguous transaction target")
    if previous is None:
        if current is not None:
            args.current_link.unlink()
            _fsync_directory(args.current_link.parent)
    elif current != previous:
        _atomic_symlink(previous, args.current_link)

    try:
        current_previous_raw = os.readlink(args.previous_link)
        metadata = args.previous_link.lstat()
        if not stat.S_ISLNK(metadata.st_mode) or metadata.st_uid != _effective_uid():
            raise RuntimeError("previous release link has unsafe type or owner")
    except FileNotFoundError:
        current_previous_raw = None
    allowed_previous = {
        previous_link.target if previous_link.existed else None,
        os.fspath(previous) if previous is not None else None,
    }
    if current_previous_raw not in allowed_previous:
        raise RuntimeError("previous release link has an ambiguous transaction target")
    _restore_link(args.previous_link, previous_link)
    _fsync_directory(args.previous_link.parent)


def _verify_prior_state(
    args: argparse.Namespace,
    journal: dict[str, object],
    previous: Path | None,
    bootstrap_health: _HealthIdentity | None,
    controls: list[dict[str, object]],
    profiles: list[dict[str, object]],
) -> None:
    expected_current = previous.resolve(strict=True) if previous else None
    if _link_resolved(args.current_link) != expected_current:
        raise RuntimeError("previous current release link did not recover")
    for entry in (*controls, *profiles):
        target = Path(str(entry["target"]))
        directory = bool(entry["directory"])
        expected = (
            (str(entry["digest"]), int(entry["mode"]))
            if entry["existed"]
            else None
        )
        try:
            observed = _path_state(target, directory=directory)
        except FileNotFoundError:
            observed = None
        if observed != expected:
            raise RuntimeError(f"previous deployment state did not recover: {target}")
    previous_service_identity = str(journal["previous_service_identity"])
    if not journal["previous_service_active"]:
        if not _same_service_identity(
            _inactive_service_identity(args.systemctl, args.service),
            previous_service_identity,
        ):
            raise RuntimeError("systemd service identity did not recover")
        return
    if not _same_service_identity(
        _service_identity(args.systemctl, args.service),
        previous_service_identity,
    ):
        raise RuntimeError("systemd service identity did not recover")
    if not _probe(
        args.health_url,
        str(journal["previous_commit"]) if previous else None,
        attempts=args.health_attempts,
        expected_identity=bootstrap_health,
    ):
        raise RuntimeError("previous service health identity did not recover")


def _remove_transaction_backup(backup_root: Path) -> None:
    if not (backup_root.exists() or backup_root.is_symlink()):
        return
    _assert_secure_owned_path(backup_root, directory=True)
    _validate_owned_tree(backup_root)
    shutil.rmtree(backup_root)
    _fsync_directory(backup_root.parent)


def _clear_journal(journal_path: Path, backup_root: Path) -> None:
    _remove_transaction_backup(backup_root)
    journal_path.unlink(missing_ok=True)
    _fsync_directory(journal_path.parent)


def _reseal_failed_release(final_release: Path) -> None:
    if not (final_release.exists() or final_release.is_symlink()):
        return
    _assert_secure_owned_path(final_release, directory=True)
    _seal_release_directories(final_release)


def _recover_uncommitted_activation(
    args: argparse.Namespace,
    final_release: Path,
    binding: dict[str, object],
    profile_targets: list[_ProfileTarget],
    journal: dict[str, object],
) -> None:
    journal_path, backup_root, ledger_path = _transaction_paths(args, final_release)
    (
        phase,
        previous,
        bootstrap_health,
        previous_link,
        controls,
        profiles,
    ) = _validate_activation_journal(
        journal, args, final_release, binding, profile_targets
    )
    if phase == "rolled_back":
        _verify_prior_state(
            args, journal, previous, bootstrap_health, controls, profiles
        )
        _clear_journal(journal_path, backup_root)
        return
    if phase not in {"prepared", "health_verified"}:
        raise RuntimeError("activation recovery requested for a committed transaction")
    transaction_id = str(journal["binding_sha256"])
    errors: list[str] = []

    def attempt(label: str, action) -> None:
        try:
            action()
        except BaseException as exc:
            errors.append(f"{label}: {type(exc).__name__}: {exc}")

    _run([args.systemctl, "stop", args.service])
    if not _service_is_inactive(args.systemctl, args.service):
        raise RuntimeError("candidate service remained active after stop")
    for entry, candidate in zip(
        reversed(profiles), reversed(binding["profiles"]), strict=True
    ):
        attempt(
            f"restore profile {entry['target']}",
            lambda item=entry, expected=candidate: _restore_snapshot(
                item, expected, backup_root, transaction_id
            ),
        )
    for entry, candidate in zip(controls, binding["controls"], strict=True):
        attempt(
            f"restore control {entry['target']}",
            lambda item=entry, expected=candidate: _restore_snapshot(
                item, expected, backup_root, transaction_id
            ),
        )
        temporary = Path(str(candidate["target"])).with_name(
            f".{Path(str(candidate['target'])).name}.{transaction_id}.tmp"
        )
        if temporary.exists() or temporary.is_symlink():
            def remove_control_debris(
                path: Path = temporary, expected: dict[str, object] = candidate
            ) -> None:
                if _path_state(path, directory=False) != _candidate_state(expected):
                    raise RuntimeError(f"ambiguous control transaction debris: {path}")
                _remove_secure_path(path, directory=False)

            attempt(f"remove control debris {temporary}", remove_control_debris)
    attempt(
        "restore release links",
        lambda: _restore_activation_links(
            args, final_release, previous, previous_link
        ),
    )
    if ledger_path.exists() or ledger_path.is_symlink():
        _verify_ledger(ledger_path, journal["ledger"])
        raise RuntimeError(
            "committed deployment ledger prevents activation rollback"
        )
    signature_install = final_release / release_manifest.SIGNATURE_NAME
    if signature_install.exists() or signature_install.is_symlink():
        attempt(
            "remove failed release signature",
            lambda: _remove_failed_release_signature(signature_install),
        )
    attempt(
        "reseal failed release tree",
        lambda: _reseal_failed_release(final_release),
    )
    attempt("reload restored systemd configuration", lambda: _run([args.systemctl, "daemon-reload"]))
    if journal["previous_service_active"]:
        attempt("restart restored service", lambda: _run([args.systemctl, "restart", args.service]))
    attempt(
        "verify recovered deployment",
        lambda: _verify_prior_state(
            args, journal, previous, bootstrap_health, controls, profiles
        ),
    )
    if errors:
        raise RuntimeError("durable recovery was incomplete: " + "; ".join(errors))
    journal["phase"] = "rolled_back"
    _atomic_json(journal_path, journal, 0o600)
    _clear_journal(journal_path, backup_root)


class _CandidateActivationInvalid(RuntimeError):
    pass


def _verify_candidate_integrity(
    args: argparse.Namespace,
    final_release: Path,
    binding: dict[str, object],
) -> None:
    signature_install = final_release / release_manifest.SIGNATURE_NAME
    try:
        _assert_secure_owned_path(signature_install, directory=False)
        signature_sha256 = _sha256(signature_install)
    except (FileNotFoundError, RuntimeError) as exc:
        raise _CandidateActivationInvalid(
            "deployed release signature is unavailable or unsafe"
        ) from exc
    if signature_sha256 != args.signature_sha256:
        raise _CandidateActivationInvalid(
            "deployed release signature does not match approval"
        )
    try:
        current_release = _current_release(args.current_link, args.release_root)
        expected_release = final_release.resolve(strict=True)
    except (FileNotFoundError, RuntimeError) as exc:
        raise _CandidateActivationInvalid(
            "current release selection is unavailable or unsafe"
        ) from exc
    if current_release != expected_release:
        raise _CandidateActivationInvalid(
            "current release link does not select the approved release"
        )
    for item in binding["controls"]:
        target = Path(item["target"])
        try:
            observed = _path_state(target, directory=False)
        except (FileNotFoundError, RuntimeError) as exc:
            raise _CandidateActivationInvalid(
                f"deployed release control is unavailable or unsafe: {target}"
            ) from exc
        if observed != _candidate_state(item):
            raise _CandidateActivationInvalid(
                f"deployed release control changed: {target}"
            )
    for item in binding["profiles"]:
        target = Path(item["target"])
        try:
            observed = _path_state(
                target, directory=bool(item["directory"])
            )
        except (FileNotFoundError, RuntimeError) as exc:
            raise _CandidateActivationInvalid(
                f"deployed profile control is unavailable or unsafe: {target}"
            ) from exc
        if observed != _candidate_state(item):
            raise _CandidateActivationInvalid(
                f"deployed profile control changed: {target}"
            )
    try:
        release_manifest.verify_release(
            release=final_release,
            manifest_path=final_release / release_manifest.MANIFEST_NAME,
            signature_path=signature_install,
            public_key_path=args.public_key,
            launcher=args.launcher_install,
            verifier=args.verifier_install,
            unit=args.unit_install,
        )
        release_manifest.assert_secure_runtime_paths(
            release=final_release,
            manifest_path=final_release / release_manifest.MANIFEST_NAME,
            signature_path=signature_install,
            public_key_path=args.public_key,
            launcher=args.launcher_install,
            verifier=args.verifier_install,
            unit=args.unit_install,
        )
    except release_manifest.ReleaseIntegrityViolation as exc:
        raise _CandidateActivationInvalid(
            "candidate activation validation failed"
        ) from exc


def _verify_candidate_runtime(
    args: argparse.Namespace, *, expected_service_identity: str | None
) -> None:
    observed_identity = _service_identity(args.systemctl, args.service)
    if expected_service_identity is not None and not _same_service_identity(
        observed_identity, expected_service_identity
    ):
        raise _CandidateActivationInvalid(
            "candidate systemd service identity changed"
        )
    if not _probe(args.health_url, args.commit, attempts=args.health_attempts):
        raise _CandidateActivationInvalid(
            "candidate release lost commit-bound health"
        )


def _verify_candidate_activation(
    args: argparse.Namespace,
    final_release: Path,
    binding: dict[str, object],
    *,
    expected_service_identity: str | None,
) -> None:
    _verify_candidate_integrity(args, final_release, binding)
    _verify_candidate_runtime(
        args, expected_service_identity=expected_service_identity
    )


def _verify_ledger(path: Path, expected: dict[str, object]) -> None:
    if _read_secure_json(path, mode=0o444) != expected:
        raise RuntimeError("deployment ledger does not match the approved activation")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        metadata = os.fstat(fd)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != _effective_uid()
            or stat.S_IMODE(metadata.st_mode) != 0o444
        ):
            raise RuntimeError("deployment ledger ownership, mode, or type is unsafe")
        os.fsync(fd)
    finally:
        os.close(fd)
    _fsync_directory(path.parent)


def _cleanup_committed_debris(
    binding: dict[str, object],
    controls: list[dict[str, object]],
    profiles: list[dict[str, object]],
    transaction_id: str,
) -> None:
    for entry, candidate in zip(profiles, binding["profiles"], strict=True):
        target = Path(str(entry["target"]))
        directory = bool(entry["directory"])
        old_state = (
            (str(entry["digest"]), int(entry["mode"]))
            if entry["existed"]
            else None
        )
        for debris, allowed in (
            (target.with_name(f".{target.name}.staged.{transaction_id}"), _candidate_state(candidate)),
            (target.with_name(f".{target.name}.rollback.{transaction_id}"), old_state),
            (target.with_name(f".{target.name}.restore.{transaction_id}"), old_state),
        ):
            if not (debris.exists() or debris.is_symlink()):
                continue
            if allowed is None or _path_state(debris, directory=directory) != allowed:
                raise RuntimeError(f"ambiguous committed transaction debris: {debris}")
            _remove_secure_path(debris, directory=directory)
    for _entry, candidate in zip(controls, binding["controls"], strict=True):
        target = Path(candidate["target"])
        temporary = target.with_name(f".{target.name}.{transaction_id}.tmp")
        if not (temporary.exists() or temporary.is_symlink()):
            continue
        if _path_state(temporary, directory=False) != _candidate_state(candidate):
            raise RuntimeError(f"ambiguous committed control debris: {temporary}")
        _remove_secure_path(temporary, directory=False)


def _finalize_activation(
    args: argparse.Namespace,
    final_release: Path,
    binding: dict[str, object],
    profile_targets: list[_ProfileTarget],
    journal: dict[str, object],
) -> None:
    journal_path, backup_root, ledger_path = _transaction_paths(args, final_release)
    (
        phase,
        previous,
        _bootstrap_health,
        previous_link,
        controls,
        profiles,
    ) = _validate_activation_journal(
        journal, args, final_release, binding, profile_targets
    )
    if phase not in {"health_verified", "completed"}:
        raise RuntimeError("activation finalization requested before commit-bound health")
    _verify_candidate_integrity(args, final_release, binding)
    _verify_candidate_runtime(
        args,
        expected_service_identity=str(journal["candidate_service_identity"]),
    )
    _verify_candidate_integrity(args, final_release, binding)
    if previous is not None:
        observed_previous = _link_resolved(args.previous_link)
        allowed = {
            previous.resolve(strict=True),
            (
                Path(previous_link.target)
                if previous_link.existed and Path(previous_link.target).is_absolute()
                else (
                    args.previous_link.parent / previous_link.target
                    if previous_link.existed
                    else None
                )
            ).resolve(strict=True)
            if previous_link.existed
            else None,
        }
        if observed_previous not in allowed:
            raise RuntimeError("previous release link has an ambiguous finalization target")
        if observed_previous != previous:
            _atomic_symlink(previous, args.previous_link)
    elif _snapshot_link(args.previous_link) != previous_link:
        raise RuntimeError("previous release link changed during first activation")
    expected_ledger = journal["ledger"]
    if not isinstance(expected_ledger, dict):
        raise RuntimeError("activation journal ledger payload is invalid")
    if ledger_path.exists() or ledger_path.is_symlink():
        _verify_ledger(ledger_path, expected_ledger)
    else:
        _write_ledger(ledger_path, expected_ledger)
    if phase != "completed":
        journal["phase"] = "completed"
        _atomic_json(journal_path, journal, 0o600)
    _cleanup_committed_debris(
        binding, controls, profiles, str(journal["binding_sha256"])
    )
    _clear_journal(journal_path, backup_root)


def _finalize_or_recover_invalid_candidate(
    args: argparse.Namespace,
    final_release: Path,
    binding: dict[str, object],
    profile_targets: list[_ProfileTarget],
    journal: dict[str, object],
) -> None:
    try:
        _finalize_activation(
            args, final_release, binding, profile_targets, journal
        )
    except _CandidateActivationInvalid:
        journal_path, _backup_root, ledger_path = _transaction_paths(
            args, final_release
        )
        current_journal = _read_secure_json(journal_path, mode=0o600)
        if current_journal.get("phase") == "health_verified":
            if ledger_path.exists() or ledger_path.is_symlink():
                _verify_ledger(ledger_path, current_journal["ledger"])
            else:
                _recover_uncommitted_activation(
                    args, final_release, binding, profile_targets, current_journal
                )
        raise


def _completed_ledger_matches(
    args: argparse.Namespace,
    final_release: Path,
    binding: dict[str, object],
    ledger_path: Path,
) -> bool:
    ledger = _read_secure_json(ledger_path, mode=0o444)
    binding_sha256 = _binding_digest(binding)
    exact = {
        "schema_version": 2,
        "binding_sha256": binding_sha256,
        "git_commit": args.commit,
        "artifact_basename": args.artifact.name,
        "artifact_sha256": args.artifact_sha256,
        "manifest_sha256": args.manifest_sha256,
        "signature_sha256": args.signature_sha256,
        "release_public_key_sha256": args.release_public_key_sha256,
        "tree_sha256": binding["tree_sha256"],
        "release": os.fspath(final_release),
        "service": args.service,
        "health_url": args.health_url,
    }
    if any(ledger.get(key) != value for key, value in exact.items()):
        return False
    if set(ledger) != {*exact, "deployed_at", "previous"}:
        return False
    if not isinstance(ledger.get("deployed_at"), str):
        return False
    previous_text = ledger.get("previous")
    if previous_text is not None:
        previous = _validate_release_path(previous_text, args.release_root)
        if _link_resolved(args.previous_link) != previous:
            return False
    _verify_candidate_activation(
        args, final_release, binding, expected_service_identity=None
    )
    return True


def _validate_production_activation_authority(args: argparse.Namespace) -> None:
    if _effective_uid() != 0:
        raise SystemExit("release: production activation requires root")
    fixed = {
        "release_root": DEFAULT_RELEASE_ROOT,
        "lock_path": DEFAULT_LOCK,
        "public_key": DEFAULT_PUBLIC_KEY,
        "current_link": DEFAULT_CURRENT_LINK,
        "previous_link": DEFAULT_PREVIOUS_LINK,
        "launcher_install": DEFAULT_LAUNCHER_INSTALL,
        "verifier_install": DEFAULT_VERIFIER_INSTALL,
        "unit_install": DEFAULT_UNIT_INSTALL,
        "ledger_root": DEFAULT_LEDGER_ROOT,
        "lazy_install_root": DEFAULT_LAZY_INSTALL_ROOT,
        "systemctl": "/usr/bin/systemctl",
        "service": DEFAULT_SERVICE,
        "health_url": DEFAULT_HEALTH_URL,
    }
    for field, expected in fixed.items():
        if getattr(args, field) != expected:
            raise SystemExit(
                f"release: caller-selected activation {field.replace('_', ' ')} is forbidden"
            )
    if getattr(args, "profile_roots", DEFAULT_PROFILE_ROOTS) != DEFAULT_PROFILE_ROOTS:
        raise SystemExit(
            "release: caller-selected activation profile roots are forbidden"
        )


def _activate(args: argparse.Namespace) -> int:
    _validate_production_activation_authority(args)
    return _activate_impl(args)


def _activate_for_test(args: argparse.Namespace) -> int:
    """Exercise activation transactions against isolated test paths."""
    isolated_root = args.release_root.parent.resolve(strict=True)
    if isolated_root == isolated_root.parent:
        raise RuntimeError("test activation root cannot be a filesystem root")
    isolated_paths = (
        args.artifact,
        args.release_root,
        args.lock_path,
        args.signature,
        args.public_key,
        args.current_link,
        args.previous_link,
        args.launcher_install,
        args.verifier_install,
        args.unit_install,
        args.ledger_root,
        args.lazy_install_root,
        *args.profile_roots,
    )
    if any(
        not path.resolve(strict=False).is_relative_to(isolated_root)
        for path in isolated_paths
    ):
        raise RuntimeError("test activation paths must share one isolated root")
    production_paths = {
        DEFAULT_RELEASE_ROOT,
        DEFAULT_LOCK,
        DEFAULT_PUBLIC_KEY,
        DEFAULT_CURRENT_LINK,
        DEFAULT_PREVIOUS_LINK,
        DEFAULT_LAUNCHER_INSTALL,
        DEFAULT_VERIFIER_INSTALL,
        DEFAULT_UNIT_INSTALL,
        DEFAULT_LEDGER_ROOT,
        DEFAULT_LAZY_INSTALL_ROOT,
        *DEFAULT_PROFILE_ROOTS,
    }
    if any(path in production_paths for path in isolated_paths):
        raise RuntimeError("test activation cannot use a production path")
    systemctl_path = Path(args.systemctl)
    try:
        # strict=True: an unresolvable systemctl (missing binary, dangling
        # symlink) is a REFUSAL, not a crash — the guard must fail closed
        # with its own error, never leak FileNotFoundError.
        systemctl_in_isolated_root = systemctl_path.resolve(
            strict=True
        ).is_relative_to(isolated_root)
    except OSError:
        systemctl_in_isolated_root = False
    if (
        not systemctl_path.is_absolute()
        or not systemctl_in_isolated_root
        or args.service == DEFAULT_SERVICE
    ):
        raise RuntimeError("test activation cannot control the production service")
    return _activate_impl(args)


def _prune_verified_activation(
    args: argparse.Namespace, final_release: Path, previous: Path | None = None
) -> None:
    try:
        if previous is None:
            previous = _optional_current_release(
                args.previous_link, args.release_root
            )
        protected = (previous,) if previous is not None else ()
        _prune_releases(
            args.release_root,
            final_release,
            protected=protected,
            lazy_root=args.lazy_install_root,
        )
    except Exception as exc:
        print(
            f"release: WARNING: release retention cleanup failed: {exc}",
            file=sys.stderr,
        )


def _activate_impl(args: argparse.Namespace) -> int:
    if not re.fullmatch(r"[0-9a-f]{40}", args.commit):
        raise SystemExit("release: commit must be a full lowercase Git SHA")
    if not re.fullmatch(r"[0-9a-f]{64}", args.artifact_sha256):
        raise SystemExit("release: artifact digest must be lowercase SHA-256")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.whl", args.artifact.name):
        raise SystemExit("release: unsafe wheel basename")
    for name, digest in (
        ("manifest", args.manifest_sha256),
        ("signature", args.signature_sha256),
        ("release public key", args.release_public_key_sha256),
    ):
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise SystemExit(f"release: {name} digest must be lowercase SHA-256")
    if not re.fullmatch(r"[A-Za-z0-9_.@-]+\.service", args.service):
        raise SystemExit("release: unsafe systemd service name")
    _validate_health_url(args.health_url)
    args.release_root.mkdir(parents=True, exist_ok=True, mode=0o755)
    _assert_secure_owned_path(args.release_root, directory=True)
    for mutable_path in (
        args.current_link,
        args.previous_link,
        args.launcher_install,
        args.verifier_install,
        args.unit_install,
    ):
        if not mutable_path.is_absolute():
            raise SystemExit("release: mutable activation paths must be absolute")
        _assert_secure_owned_path(mutable_path.parent, directory=True)
    final_release = args.release_root / _release_name(args.commit, args.artifact_sha256)
    profile_roots = getattr(args, "profile_roots", DEFAULT_PROFILE_ROOTS)

    with _deployment_lock(args.lock_path):
        args.ledger_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        _assert_secure_owned_path(args.ledger_root, directory=True)
        if args.lazy_install_root.exists() or args.lazy_install_root.is_symlink():
            _assert_secure_owned_path_components(args.lazy_install_root)
        else:
            _assert_secure_owned_path_components(args.lazy_install_root.parent)
            args.lazy_install_root.mkdir(mode=0o700)
        _assert_secure_owned_path_components(args.lazy_install_root)
        _assert_secure_owned_path(args.lazy_install_root, directory=True)
        os.chmod(args.lazy_install_root, 0o700)
        _fsync_directory(args.lazy_install_root)
        _fsync_directory(args.lazy_install_root.parent)
        journal_path, _backup_root, ledger_path = _transaction_paths(args, final_release)

        if journal_path.exists() or journal_path.is_symlink():
            journal = _read_secure_json(journal_path, mode=0o600)
            binding, profile_targets = _recovery_binding(
                journal, args, final_release, profile_roots
            )
            phase = journal.get("phase")
            if ledger_path.exists() or ledger_path.is_symlink():
                expected_ledger = journal.get("ledger")
                if not isinstance(expected_ledger, dict):
                    raise RuntimeError(
                        "activation journal ledger payload is invalid"
                    )
                _verify_ledger(ledger_path, expected_ledger)
                if phase not in {"health_verified", "completed"}:
                    journal["candidate_service_identity"] = _service_identity(
                        args.systemctl, args.service
                    )
                    journal["phase"] = "health_verified"
                    _atomic_json(journal_path, journal, 0o600)
                _finalize_or_recover_invalid_candidate(
                    args, final_release, binding, profile_targets, journal
                )
                _prune_verified_activation(args, final_release)
                print(
                    "release: DEPLOYED-VERIFIED "
                    f"commit={args.commit} artifact_sha256={args.artifact_sha256} "
                    f"tree_sha256={binding['tree_sha256']}"
                )
                return 0
            if phase in {"prepared", "rolled_back"}:
                _recover_uncommitted_activation(
                    args, final_release, binding, profile_targets, journal
                )
            elif phase in {"health_verified", "completed"}:
                _finalize_or_recover_invalid_candidate(
                    args, final_release, binding, profile_targets, journal
                )
                _prune_verified_activation(args, final_release)
                print(
                    "release: DEPLOYED-VERIFIED "
                    f"commit={args.commit} artifact_sha256={args.artifact_sha256} "
                    f"tree_sha256={binding['tree_sha256']}"
                )
                return 0
            else:
                raise RuntimeError("activation journal phase is invalid")

        _validate_artifact(args)
        for path in (args.signature, args.public_key):
            _assert_secure_owned_path(path, directory=False)
        _assert_secure_owned_path(final_release, directory=True)
        launcher_template = final_release / RELEASE_LAUNCHER
        verifier_template = final_release / RELEASE_VERIFIER
        unit_template = final_release / RELEASE_UNIT
        for path in (launcher_template, verifier_template, unit_template):
            _assert_secure_owned_path(path, directory=False)
        manifest_path = final_release / release_manifest.MANIFEST_NAME
        _assert_secure_owned_path(manifest_path, directory=False)
        if _sha256(manifest_path) != args.manifest_sha256:
            raise SystemExit(
                "release: prepared manifest digest does not match signed approval"
            )
        if _sha256(args.signature) != args.signature_sha256:
            raise SystemExit(
                "release: manifest signature digest does not match signed approval"
            )
        if _sha256(args.public_key) != args.release_public_key_sha256:
            raise SystemExit(
                "release: manifest public key digest does not match signed approval"
            )
        payload = release_manifest._read_canonical_manifest(manifest_path)
        if payload.get("git_commit") != args.commit:
            raise SystemExit("release: manifest commit does not match approved commit")
        if payload.get("wheel_sha256") != args.artifact_sha256:
            raise SystemExit(
                "release: manifest wheel digest does not match approved artifact"
            )
        if payload.get("artifact_basename") != args.artifact.name:
            raise SystemExit(
                "release: manifest wheel basename does not match approved artifact"
            )
        release_manifest.verify_release(
            release=final_release,
            manifest_path=manifest_path,
            signature_path=args.signature,
            public_key_path=args.public_key,
            launcher=launcher_template,
            verifier=verifier_template,
            unit=unit_template,
        )

        profile_targets = _profile_targets(
            final_release / "profile-control", profile_roots
        )
        binding = _activation_binding(args, final_release, payload, profile_targets)
        transaction_id = _binding_digest(binding)

        if ledger_path.exists() or ledger_path.is_symlink():
            if not _completed_ledger_matches(
                args, final_release, binding, ledger_path
            ):
                raise SystemExit(
                    "release: deployment ledger exists for a different or incomplete activation"
                )
            _prune_verified_activation(args, final_release)
            print(
                "release: DEPLOYED-VERIFIED "
                f"commit={args.commit} artifact_sha256={args.artifact_sha256} "
                f"tree_sha256={payload['tree_sha256']}"
            )
            return 0

        signature_install = final_release / release_manifest.SIGNATURE_NAME
        if signature_install.exists() or signature_install.is_symlink():
            raise SystemExit("release: prepared release already contains a signature")

        previous = _optional_current_release(args.current_link, args.release_root)
        try:
            previous_service_identity = _service_identity(args.systemctl, args.service)
        except subprocess.CalledProcessError:
            if previous is None:
                raise
            previous_service_identity = _inactive_service_identity(
                args.systemctl, args.service
            )
            previous_service_active = False
        else:
            previous_service_active = True
        bootstrap_health_identity = (
            _capture_health_identity(args.health_url) if previous is None else None
        )
        previous_link_snapshot = _snapshot_link(args.previous_link)
        previous_link_snapshot = _validate_previous_link_snapshot(
            {
                "existed": previous_link_snapshot.existed,
                "target": previous_link_snapshot.target,
            },
            args.previous_link,
            args.release_root,
        )
        journal = _new_activation_journal(
            args,
            final_release,
            payload,
            binding,
            profile_targets,
            previous,
            previous_service_identity,
            previous_service_active,
            bootstrap_health_identity,
            previous_link_snapshot,
        )
        profile_transaction = _ProfileTreeTransaction(
            final_release / "profile-control", profile_roots, transaction_id
        )
        try:
            with tempfile.TemporaryDirectory(
                prefix=".verify-", dir=args.release_root
            ) as verify_dir:
                verify_root = Path(verify_dir)
                pinned_manifest = verify_root / release_manifest.MANIFEST_NAME
                pinned_signature = verify_root / release_manifest.SIGNATURE_NAME
                pinned_public_key = verify_root / "release-public-key.pem"
                _copy_approved_artifact(
                    manifest_path, pinned_manifest, args.manifest_sha256
                )
                _copy_approved_artifact(
                    args.signature, pinned_signature, args.signature_sha256
                )
                _copy_approved_artifact(
                    args.public_key,
                    pinned_public_key,
                    args.release_public_key_sha256,
                )
                _install_release_signature(
                    pinned_signature, signature_install, args.signature_sha256
                )
                release_manifest.verify_release(
                    release=final_release,
                    manifest_path=pinned_manifest,
                    signature_path=signature_install,
                    public_key_path=pinned_public_key,
                    launcher=launcher_template,
                    verifier=verifier_template,
                    unit=unit_template,
                )
                _atomic_install(
                    launcher_template,
                    args.launcher_install,
                    0o555,
                    transaction_id,
                )
                _atomic_install(
                    verifier_template,
                    args.verifier_install,
                    0o555,
                    transaction_id,
                )
                _atomic_install(
                    unit_template, args.unit_install, 0o444, transaction_id
                )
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
                _unretire_lazy_install_target(
                    args.lazy_install_root, final_release.name
                )
                _atomic_symlink(final_release, args.current_link)
                _run([args.systemctl, "restart", args.service])
                if not _probe(
                    args.health_url, args.commit, attempts=args.health_attempts
                ):
                    raise RuntimeError(
                        "new release failed commit-bound health verification"
                    )
                journal["candidate_service_identity"] = _service_identity(
                    args.systemctl, args.service
                )
                journal["phase"] = "health_verified"
                _atomic_json(journal_path, journal, 0o600)
            _finalize_or_recover_invalid_candidate(
                args, final_release, binding, profile_targets, journal
            )
        except _CandidateActivationInvalid:
            raise
        except BaseException as deploy_error:
            try:
                current_journal = _read_secure_json(journal_path, mode=0o600)
                if current_journal.get("phase") in {"prepared", "rolled_back"}:
                    _recover_uncommitted_activation(
                        args,
                        final_release,
                        binding,
                        profile_targets,
                        current_journal,
                    )
            except BaseException as recovery_error:
                raise RuntimeError(
                    "deploy failed and durable recovery was incomplete: "
                    f"{type(recovery_error).__name__}: {recovery_error}"
                ) from deploy_error
            raise

        _prune_verified_activation(args, final_release, previous)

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
    prepare.add_argument("--review-control-commit", required=True)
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
    activate.add_argument(
        "--lazy-install-root", default=DEFAULT_LAZY_INSTALL_ROOT, type=Path
    )
    activate.add_argument("--systemctl", default="/usr/bin/systemctl")
    activate.add_argument("--health-attempts", type=int, default=6)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "prepare":
        return _prepare(args)
    return _activate(args)


if __name__ == "__main__":
    raise SystemExit(main())
