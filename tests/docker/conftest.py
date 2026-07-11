"""Shared fixtures for docker-image integration tests.

Tests in this directory build the image with the current ``Dockerfile``
and exercise it via ``docker run``. They skip when Docker is unavailable
(e.g. on developer laptops without a daemon).

Override the image with ``HERMES_TEST_IMAGE`` env var to point at a pre-built
image (faster local iteration); otherwise the ``built_image`` fixture builds
the repo's Dockerfile once per session.

"""
from __future__ import annotations

import fnmatch
import hashlib
import os
import shutil
import stat
import subprocess
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

IMAGE_TAG = os.environ.get("HERMES_TEST_IMAGE", "hermes-agent-harness:latest")
DEFAULT_READY_TIMEOUT_S = 30.0


def _read_dockerignore_patterns(repo_root: str) -> list[tuple[str, bool, bool]]:
    path = Path(repo_root) / ".dockerignore"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []

    patterns: list[tuple[str, bool, bool]] = []
    for raw in lines:
        pattern = raw.strip()
        if not pattern or pattern.startswith("#"):
            continue
        negated = pattern.startswith("!")
        if negated:
            pattern = pattern[1:].strip()
        pattern = pattern.lstrip("/")
        dir_only = pattern.endswith("/")
        pattern = pattern.rstrip("/")
        if pattern:
            patterns.append((pattern, negated, dir_only))
    return patterns


def _dockerignore_matches(
    pattern: str,
    *,
    dir_only: bool,
    rel_path: str,
    is_dir: bool,
) -> bool:
    parts = rel_path.split("/")
    if "/" not in pattern:
        matched_parts = parts if not dir_only or is_dir else parts[:-1]
        return any(fnmatch.fnmatchcase(part, pattern) for part in matched_parts)

    exact = _dockerignore_segment_match(pattern, rel_path)
    ancestor = any(
        _dockerignore_segment_match(pattern, "/".join(parts[:index]))
        for index in range(1, len(parts))
    )
    if dir_only:
        return (is_dir and exact) or ancestor
    return exact or ancestor


def _dockerignore_segment_match(pattern: str, rel_path: str) -> bool:
    pattern_parts = pattern.split("/")
    path_parts = rel_path.split("/")

    def match_at(pattern_index: int, path_index: int) -> bool:
        while pattern_index < len(pattern_parts):
            pattern_part = pattern_parts[pattern_index]
            if pattern_part == "**":
                return any(
                    match_at(pattern_index + 1, next_path_index)
                    for next_path_index in range(path_index, len(path_parts) + 1)
                )
            if path_index >= len(path_parts):
                return False
            if not fnmatch.fnmatchcase(path_parts[path_index], pattern_part):
                return False
            pattern_index += 1
            path_index += 1
        return path_index == len(path_parts)

    return match_at(0, 0)


def _docker_context_included(
    rel_path: str,
    patterns: list[tuple[str, bool, bool]],
    *,
    is_dir: bool,
) -> bool:
    included = True
    for pattern, negated, dir_only in patterns:
        if _dockerignore_matches(
            pattern,
            dir_only=dir_only,
            rel_path=rel_path,
            is_dir=is_dir,
        ):
            included = negated
    return included


def _negation_can_reinclude_child(
    rel_dir: str,
    patterns: list[tuple[str, bool, bool]],
) -> bool:
    prefix = f"{rel_dir}/"
    for pattern, negated, _dir_only in patterns:
        if not negated:
            continue
        if "**" in pattern or any(char in pattern for char in "*?["):
            return True
        if pattern.startswith(prefix) or rel_dir.startswith(f"{pattern}/"):
            return True
    return False


def _hash_file(path: Path) -> bytes:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.digest()


def _docker_context_digest(repo_root: str) -> bytes:
    root = Path(repo_root)
    patterns = _read_dockerignore_patterns(repo_root)
    digest = hashlib.sha256()
    for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        kept_dirs: list[str] = []
        for dirname in dirs:
            path = current_path / dirname
            rel = path.relative_to(root).as_posix()
            if _docker_context_included(rel, patterns, is_dir=True) or _negation_can_reinclude_child(
                rel,
                patterns,
            ):
                kept_dirs.append(dirname)
        dirs[:] = sorted(kept_dirs)
        for dirname in dirs:
            path = current_path / dirname
            rel = path.relative_to(root).as_posix()
            if not _docker_context_included(rel, patterns, is_dir=True):
                continue
            path_mode = stat.S_IMODE(path.lstat().st_mode)
            digest.update(rel.encode())
            digest.update(b"\0")
            digest.update(f"{path_mode:o}".encode())
            digest.update(b"\0")
            digest.update(b"dir\0")

        for filename in sorted(files):
            path = current_path / filename
            rel = path.relative_to(root).as_posix()
            if not _docker_context_included(rel, patterns, is_dir=False):
                continue
            path_mode = stat.S_IMODE(path.lstat().st_mode)
            digest.update(rel.encode())
            digest.update(b"\0")
            digest.update(f"{path_mode:o}".encode())
            digest.update(b"\0")
            if path.is_symlink():
                digest.update(b"symlink\0")
                digest.update(os.readlink(path).encode())
            elif path.is_file():
                digest.update(b"file\0")
                digest.update(_hash_file(path))
            else:
                digest.update(b"other\0")
    return digest.digest()


def _docker_available() -> bool:
    """Return True iff a docker CLI is on PATH and the daemon answers."""
    if shutil.which("docker") is None:
        return False
    try:
        r = subprocess.run(
            ["docker", "info"], capture_output=True, timeout=5,
        )
        return r.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def _docker_image_exists(tag: str) -> bool:
    result = subprocess.run(
        ["docker", "image", "inspect", tag],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
        check=False,
    )
    return result.returncode == 0


def _repo_source_id(repo_root: str) -> str:
    head = subprocess.run(
        ["git", "-C", repo_root, "rev-parse", "HEAD"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if head.returncode == 0:
        status = subprocess.run(
            ["git", "-C", repo_root, "status", "--porcelain=v1", "-z"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
            check=False,
        )
        diff = subprocess.run(
            ["git", "-C", repo_root, "diff", "--binary", "HEAD", "--"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=120,
            check=False,
        )
        dirty_digest = hashlib.sha256(
            (status.stdout if status.returncode == 0 else b"status-error")
            + b"\0"
            + (diff.stdout if diff.returncode == 0 else b"diff-error")
            + b"\0"
            + _docker_context_digest(repo_root)
        ).hexdigest()
        return f"{head.stdout.strip()}:{dirty_digest}"
    dockerfile = Path(repo_root) / "Dockerfile"
    stat = dockerfile.stat()
    return f"{dockerfile}:{stat.st_mtime_ns}:{stat.st_size}"


def _build_lock_paths(tag: str) -> tuple[Path, Path]:
    safe_tag = "".join(char if char.isalnum() else "_" for char in tag)
    root = Path(tempfile.gettempdir())
    return (
        root / f"{safe_tag}.docker-build.lock",
        root / f"{safe_tag}.docker-build.stamp",
    )


def _stamp_matches(path: Path, source_id: str) -> bool:
    try:
        return path.read_text(encoding="utf-8").strip() == source_id
    except FileNotFoundError:
        return False


def pytest_collection_modifyitems(config, items):  # noqa: D401 - pytest hook
    """Apply docker-suite policy: timeout bump + skip on missing docker."""
    docker_ok = _docker_available()
    skip_docker = pytest.mark.skip(
        reason="Docker not available or daemon not running",
    )
    for item in items:
        if "tests/docker/" not in str(item.fspath).replace(os.sep, "/"):
            continue
        if not docker_ok:
            item.add_marker(skip_docker)


@pytest.fixture(scope="session")
def built_image() -> str:
    """Build the image once per test session.

    Override with ``HERMES_TEST_IMAGE`` env var to point at a pre-built
    image (faster local iteration).
    """
    if os.environ.get("HERMES_TEST_IMAGE"):
        return IMAGE_TAG
    repo_root = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", ".."),
    )
    source_id = _repo_source_id(repo_root)
    lock_path, stamp_path = _build_lock_paths(IMAGE_TAG)
    if _stamp_matches(stamp_path, source_id) and _docker_image_exists(IMAGE_TAG):
        return IMAGE_TAG
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w", encoding="utf-8") as lock:
        try:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)
        except ImportError:
            pass
        if _stamp_matches(stamp_path, source_id) and _docker_image_exists(IMAGE_TAG):
            return IMAGE_TAG
        result = subprocess.run(
            ["docker", "build", "-t", IMAGE_TAG, repo_root],
            capture_output=True, text=True, timeout=1200,
        )
        assert result.returncode == 0, (
            f"docker build failed:\n{result.stderr[-2000:]}"
        )
        stamp_path.write_text(f"{source_id}\n", encoding="utf-8")
    return IMAGE_TAG


@pytest.fixture
def container_name(request) -> Iterator[str]:
    """Generate a unique container name and ensure cleanup on test exit."""
    safe = request.node.name.replace("[", "_").replace("]", "_")
    name = f"hermes-test-{safe}"
    yield name
    subprocess.run(
        ["docker", "rm", "-f", name],
        capture_output=True, timeout=10,
    )


# ---------------------------------------------------------------------------
# docker_exec — default to the unprivileged hermes user
# ---------------------------------------------------------------------------
#
# Background: every OpenComputer runtime path inside the container drops to UID
# 10000 (the ``hermes`` user) via ``s6-setuidgid hermes``. ``docker exec``
# without ``-u`` runs as root, which is **not** representative of how
# production code executes. PR #30136 review caught a real regression
# this way — ``Path('/proc/1/exe').resolve()`` works as root and silently
# fails (PermissionError swallowed) for hermes, so a test that ran as root
# couldn't catch a feature that was inert for the actual runtime user.
#
# Tests in this directory MUST exercise the realistic user context. The
# helpers below run every probe under ``-u hermes`` unless a specific
# test explicitly opts into ``user="root"`` (rare — e.g. inspecting
# /proc/1/exe itself, chowning a volume).
# ---------------------------------------------------------------------------


def docker_exec(
    container: str,
    *args: str,
    user: str = "hermes",
    timeout: int = 30,
    extra_docker_args: tuple[str, ...] = (),
) -> subprocess.CompletedProcess[str]:
    """Run a command inside ``container`` as ``user`` (default: hermes).

    Returns the CompletedProcess with text=True, capture_output=True.

    Pass ``user="root"`` only when the test specifically needs root
    capabilities (e.g. reading /proc/1/exe, manipulating ownership).
    Most tests should use the default.
    """
    cmd = ["docker", "exec", "-u", user, *extra_docker_args, container, *args]
    return subprocess.run(
        cmd, capture_output=True, text=True, timeout=timeout,
    )


def docker_exec_sh(
    container: str,
    command: str,
    *,
    user: str = "hermes",
    timeout: int = 30,
) -> subprocess.CompletedProcess[str]:
    """Run ``sh -c <command>`` inside the container as ``user``."""
    return docker_exec(
        container, "sh", "-c", command, user=user, timeout=timeout,
    )


def docker_ready_timeout(default: float = DEFAULT_READY_TIMEOUT_S) -> float:
    """Return the docker cont-init readiness timeout for this test run."""
    raw = os.environ.get("HERMES_DOCKER_READY_TIMEOUT")
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def wait_for_container_ready(
    container: str,
    *,
    deadline_s: float | None = None,
    interval_s: float = 0.25,
) -> None:
    """Poll until the container has finished s6 cont-init (stage2 + reconcile).

    The readiness signal is ``profile=default`` appearing in
    ``/opt/data/logs/container-boot.log``, which the 02-reconcile-profiles
    cont-init script writes on every boot. That log entry fires AFTER
    stage2-hook.sh completes, so by the time it appears the full
    cont-init chain (UID remap, chown, config seeding, skills sync,
    browser discovery, config migration) has run.

    Raises ``TimeoutError`` if the container never becomes ready. Set
    ``HERMES_DOCKER_READY_TIMEOUT`` to raise the default deadline on
    slower CI/VM runners.
    """
    deadline_s = docker_ready_timeout() if deadline_s is None else deadline_s
    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        r = docker_exec(
            container,
            "sh", "-c",
            "cat /opt/data/logs/container-boot.log 2>/dev/null",
            timeout=5,
        )
        if r.returncode == 0 and "profile=default" in r.stdout:
            return
        time.sleep(interval_s)
    raise TimeoutError(
        f"container {container} did not finish cont-init within {deadline_s}s"
    )


def start_container(
    image: str,
    name: str,
    *env: str,
    cmd: str = "sleep infinity",
    timeout: int = 60,
) -> str:
    """Start a detached container and wait for cont-init to finish.

    Args:
        image: Docker image to run.
        name: Container name (cleanup is the caller's responsibility —
            typically handled by the ``container_name`` fixture).
        env: Env vars as ``KEY=VALUE`` strings, each passed via ``-e``.
        cmd: Container CMD (default ``sleep infinity``).
        timeout: ``docker run`` subprocess timeout.

    Returns the container name. Raises on ``docker run`` failure or if
    the container never finishes cont-init within the configured readiness
    deadline.
    """
    args = ["docker", "run", "-d", "--name", name]
    for e in env:
        args.extend(["-e", e])
    args.extend([image, *cmd.split()])
    subprocess.run(args, check=True, capture_output=True, timeout=timeout)
    wait_for_container_ready(name)
    return name


def restart_container(container: str, timeout: int = 60) -> None:
    """Restart a container and wait for cont-init to finish.

    Equivalent to ``docker restart <container>`` followed by
    :func:`wait_for_container_ready`.

    The readiness signal (``profile=default`` in
    ``/opt/data/logs/container-boot.log``) is append-only and persists
    across restarts, so we truncate it BEFORE restarting — otherwise
    ``wait_for_container_ready`` would match the stale line from the
    previous boot and return before cont-init runs on the new boot.
    """
    docker_exec(container, "sh", "-c",
                "truncate -s 0 /opt/data/logs/container-boot.log 2>/dev/null || true",
                user="root", timeout=5)
    subprocess.run(
        ["docker", "restart", container],
        check=True, capture_output=True, timeout=timeout,
    )
    wait_for_container_ready(container)


def poll_container(
    container: str,
    probe: str,
    *,
    deadline_s: float = 30.0,
    interval_s: float = 0.5,
    user: str = "hermes",
) -> tuple[bool, str]:
    """Repeatedly run ``probe`` inside the container until it exits 0 or
    ``deadline_s`` elapses.

    Returns ``(success, last_stdout)``. Useful for waiting on a process
    to appear, a port to open, a file to contain a string, etc.
    """
    end = time.monotonic() + deadline_s
    last = ""
    while time.monotonic() < end:
        r = docker_exec_sh(container, probe, user=user, timeout=10)
        last = r.stdout
        if r.returncode == 0:
            return True, last
        time.sleep(interval_s)
    return False, last


def wait_for_path(
    container: str,
    path: str,
    *,
    kind: str = "f",
    deadline_s: float = 30.0,
    interval_s: float = 0.25,
) -> bool:
    """Poll ``test -<kind> <path>`` inside the container until success or timeout.

    ``kind`` is the ``test`` flag: ``'f'`` for file, ``'d'`` for directory,
    ``'e'`` for existence. Returns ``True`` on success, ``False`` on timeout.
    """
    return poll_container(
        container, f"test -{kind} {path}",
        deadline_s=deadline_s, interval_s=interval_s,
    )[0]


def wait_for_log(
    container: str,
    log_path: str,
    needle: str,
    *,
    deadline_s: float = 30.0,
    interval_s: float = 0.25,
) -> str:
    """Poll until a log file inside the container contains ``needle``.

    Returns the full log on success.
    """
    end = time.monotonic() + deadline_s
    last = ""
    while time.monotonic() < end:
        r = docker_exec_sh(
            container, f"cat {log_path} 2>/dev/null", timeout=5,
        )
        if r.returncode == 0:
            last = r.stdout
            if needle in last:
                return last
        time.sleep(interval_s)
    raise AssertionError(f"Didn't see `{needle}` in {log_path} within {deadline_s} in container {container}")



def wait_for_docker_logs(
    container: str, needle: str, *, deadline_s: float = 30.0, interval_s: float = 0.5,
) -> str:
    """Poll ``docker logs`` until ``needle`` appears or deadline expires.

    Returns the full docker logs on success.
    """
    end = time.monotonic() + deadline_s
    last = ""
    while time.monotonic() < end:
        r = subprocess.run(
            ["docker", "logs", container],
            capture_output=True, text=True, timeout=10,
        )
        last = r.stdout + r.stderr
        if needle in last:
            return last
        time.sleep(interval_s)
    raise AssertionError(f"Didn't see `{needle}` in docker logs within {deadline_s} in container {container}")
