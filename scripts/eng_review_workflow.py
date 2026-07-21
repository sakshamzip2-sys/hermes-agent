#!/usr/bin/env python3
"""Run the bounded dynamic review against a deterministically pinned candidate."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import secrets
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

if Path(__file__).name != "__main__.py":
    repo_root = Path(__file__).resolve().parents[1]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))

from plugins.oc_orchestrator.evaluation import (  # noqa: E402
    build_review_receipt,
    candidate_code_digest,
    redact_evaluation_text,
)
from plugins.oc_orchestrator.evaluation.core import ReviewContext  # noqa: E402


_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MAX_CHANGED_FILES = 128
_FILE_BATCH_SIZE = 8
_TRUSTED_GIT_OPTIONS = (
    "--no-replace-objects",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
)
_EVALUATION_SUITE = "opencomputer.engineering"
_REVIEW_GIT_MCP_SERVER = "review_git"
_REVIEW_GIT_MCP_TOOLS = {
    "mcp__review_git__git_diff",
    "mcp__review_git__git_show",
    "mcp__review_git__git_spec",
}
REVIEW_RUNTIME_SCHEMA_VERSION = 1
_CLAUDE_TOOLS = {"Workflow", *_REVIEW_GIT_MCP_TOOLS}
_MANIFEST_JSON_TOKEN = "__OC_REVIEW_MANIFEST_JSON__"
_MANIFEST_SHA_TOKEN = "__OC_REVIEW_MANIFEST_SHA256__"
_GIT_TOOLS_TOKEN = "__OC_REVIEW_GIT_TOOLS__"
_RUNTIME_METADATA_ENV = "OC_ENGINEERING_REVIEW_RUNTIME_METADATA"
_RUNTIME_PAYLOAD_ENV = "OC_ENGINEERING_REVIEW_RUNTIME_PAYLOAD"
_SYSTEMD_RUN = Path("/usr/bin/systemd-run")
_SYSTEMCTL = Path("/usr/bin/systemctl")
_PRLIMIT = Path("/usr/bin/prlimit")
_CGROUP_SYSTEM_SLICE = Path("/sys/fs/cgroup/system.slice")
_REVIEW_UNIT_RE = re.compile(r"^opencomputer-review-[0-9]+-[0-9a-f]{16}$")
_MAX_SPEC_BYTES = 1048576
_MAX_STATUS_BYTES = 1
_MAX_CHANGED_PATH_BYTES = 2 * 1024 * 1024
_MAX_DIFF_BYTES = 64 * 1024 * 1024
_MAX_CLAUDE_STREAM_BYTES = 16 * 1024 * 1024
_MAX_WORKFLOW_ARTIFACT_BYTES = 8 * 1024 * 1024
_MAX_AUDIT_BYTES = 4 * 1024 * 1024
_MAX_REVIEW_RANGE_COMMITS = 1024
_MAX_REVIEW_RANGE_OBJECTS = 250000
_MAX_REVIEW_OBJECT_LIST_BYTES = 64 * 1024 * 1024
_MAX_REVIEW_PACK_BYTES = 512 * 1024 * 1024
_REVIEW_MEMORY_MAX_BYTES = 1024 * 1024 * 1024
_REVIEW_TASKS_MAX = 64
_CONTROL_PLANE_PATHS = (
    "plugins/__init__.py",
    "plugins/oc_orchestrator/__init__.py",
    "plugins/oc_orchestrator/evaluation/__init__.py",
    "plugins/oc_orchestrator/evaluation/core.py",
    "profile_templates/engineering/runtime/eng_review_workflow",
    "profile_templates/engineering/skills/eng-review/workflows/engineering-review.js",
    "scripts/eng_review_workflow.py",
)
_RUNTIME_METADATA_KEYS = {
    "schema_version",
    "operator_root",
    "approved_control_plane_commit",
    "python_executable",
    "git_executable",
    "claude_executable",
    "bwrap_executable",
    "ssh_executable",
    "scp_executable",
}
_SAFE_EXECUTABLE_RE = re.compile(r"^/[A-Za-z0-9._/@%+=:,~-]+$")
_SAFE_ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")
_CLAUDE_PROFILE_ENV_KEYS = {
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "NO_PROXY",
}


class _ReviewTermination(BaseException):
    def __init__(self, signum: int):
        super().__init__(signum)
        self.signum = signum


def _raise_review_termination(signum: int, _frame: Any) -> None:
    signal.signal(signum, signal.SIG_IGN)
    raise _ReviewTermination(signum)


def _current_euid() -> int:
    getter = getattr(os, "geteuid", None)
    if getter is None:
        raise ValueError("POSIX ownership checks are required for engineering review")
    return int(getter())


@dataclass(frozen=True)
class ReviewRuntime:
    profile_home: Path
    operator_root: Path
    workflow: Path
    python_executable: Path
    git_executable: Path
    claude_executable: Path
    bwrap_executable: Path
    ssh_executable: Path
    scp_executable: Path
    approved_control_plane_commit: str = ""


def _trusted_regular_file(
    path: Path,
    *,
    label: str,
    owner_only: bool = False,
    executable: bool = False,
) -> None:
    if not path.is_absolute() or path.is_symlink():
        raise ValueError(f"{label} is missing or unsafe")
    metadata = path.lstat()
    current_euid = _current_euid()
    allowed_owners = {current_euid} if owner_only else {0, current_euid}
    unsafe_mode = 0o077 if owner_only else 0o022
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid not in allowed_owners
        or metadata.st_mode & unsafe_mode
        or (executable and not metadata.st_mode & 0o111)
    ):
        raise ValueError(f"{label} ownership or mode is unsafe")


def _trusted_executable(value: Any, *, label: str) -> Path:
    if not isinstance(value, str) or not _SAFE_EXECUTABLE_RE.fullmatch(value):
        raise ValueError(f"{label} path is not an absolute safe path")
    path = Path(value)
    if path.resolve(strict=True) != path:
        raise ValueError(f"{label} path contains a symlink")
    _trusted_regular_file(path, label=label, executable=True)
    parent = path.parent
    if parent.is_symlink():
        raise ValueError(f"{label} parent is unsafe")
    parent_metadata = parent.stat()
    current_euid = _current_euid()
    if (
        not stat.S_ISDIR(parent_metadata.st_mode)
        or parent_metadata.st_uid not in {0, current_euid}
        or parent_metadata.st_mode & 0o022
    ):
        raise ValueError(f"{label} parent ownership or mode is unsafe")
    return path


def _trusted_python_ancestors(path: Path) -> None:
    current_euid = _current_euid()
    for ancestor in (path.parent, *path.parent.parents):
        ancestor_metadata = ancestor.lstat()
        sticky_root = bool(
            ancestor_metadata.st_uid == 0
            and ancestor_metadata.st_mode & stat.S_ISVTX
        )
        if (
            ancestor.is_symlink()
            or not stat.S_ISDIR(ancestor_metadata.st_mode)
            or ancestor_metadata.st_uid not in {0, current_euid}
            or ancestor_metadata.st_mode & 0o022
            and not sticky_root
        ):
            raise ValueError("Python executable ancestor ownership or mode is unsafe")


def _trusted_python(value: Any) -> Path:
    """Validate a venv Python symlink chain without trusting symlinked ancestors."""
    if not isinstance(value, str) or not _SAFE_EXECUTABLE_RE.fullmatch(value):
        raise ValueError("Python executable path is not an absolute safe path")
    path = Path(value)
    if not path.is_absolute() or path.parent.is_symlink():
        raise ValueError("Python executable path is unsafe")
    metadata = path.lstat()
    current_euid = _current_euid()
    if stat.S_ISLNK(metadata.st_mode):
        current = path
        seen: set[Path] = set()
        for _hop in range(8):
            current_absolute = current.absolute()
            if current_absolute in seen:
                raise ValueError("Python executable symlink chain is cyclic")
            seen.add(current_absolute)
            current_metadata = current.lstat()
            if not stat.S_ISLNK(current_metadata.st_mode):
                break
            if current_metadata.st_uid not in {0, current_euid}:
                raise ValueError("Python executable symlink ownership is unsafe")
            raw_target = Path(os.readlink(current))
            current = (
                raw_target
                if raw_target.is_absolute()
                else current.parent / raw_target
            )
            if current.parent.absolute() != current.parent.resolve(strict=True):
                raise ValueError("Python executable symlink target path is unsafe")
            _trusted_python_ancestors(current)
        else:
            raise ValueError("Python executable symlink chain is too deep")
        if stat.S_ISLNK(current.lstat().st_mode):
            raise ValueError("Python executable symlink chain is too deep")
    elif not stat.S_ISREG(metadata.st_mode):
        raise ValueError("Python executable is not a regular file")
    _trusted_python_ancestors(path)
    _trusted_executable(
        os.fspath(path.resolve(strict=True)),
        label="Python executable target",
    )
    return path


def _load_operator_runtime() -> ReviewRuntime:
    raw_metadata_path = os.environ.pop(_RUNTIME_METADATA_ENV, "")
    raw_payload = os.environ.pop(_RUNTIME_PAYLOAD_ENV, "")
    metadata_path = Path(raw_metadata_path)
    if not raw_metadata_path or not metadata_path.is_absolute() or not raw_payload:
        raise ValueError("review wrapper must be invoked through the installed launcher")
    _trusted_regular_file(
        metadata_path,
        label="review runtime metadata",
        owner_only=True,
    )
    runtime_dir = metadata_path.parent
    if runtime_dir.is_symlink():
        raise ValueError("review runtime directory is unsafe")
    runtime_metadata = runtime_dir.stat()
    current_euid = _current_euid()
    if (
        not stat.S_ISDIR(runtime_metadata.st_mode)
        or runtime_metadata.st_uid != current_euid
        or runtime_metadata.st_mode & 0o022
    ):
        raise ValueError("review runtime directory ownership or mode is unsafe")
    try:
        payload = json.loads(raw_payload)
    except json.JSONDecodeError as exc:
        raise ValueError("review runtime metadata payload is unreadable") from exc
    if (
        not isinstance(payload, dict)
        or set(payload) != _RUNTIME_METADATA_KEYS
        or payload.get("schema_version") != REVIEW_RUNTIME_SCHEMA_VERSION
    ):
        raise ValueError("review runtime metadata has an invalid schema")

    root_file = runtime_dir / "operator-root"
    _trusted_regular_file(root_file, label="operator root pin", owner_only=True)
    root_lines = root_file.read_text(encoding="utf-8").splitlines()
    if not root_lines:
        raise ValueError("engineering operator root is invalid")
    root_value = root_lines[0].strip()
    if not root_value or not Path(root_value).is_absolute():
        raise ValueError("engineering operator root is invalid")

    operator_value = payload.get("operator_root")
    if not isinstance(operator_value, str) or not Path(operator_value).is_absolute():
        raise ValueError("engineering operator root is invalid")
    operator_root = Path(operator_value)
    approved_control_plane_commit = payload.get("approved_control_plane_commit")
    if not isinstance(approved_control_plane_commit, str) or not _SHA_RE.fullmatch(
        approved_control_plane_commit
    ):
        raise ValueError("approved review control plane commit is invalid")
    if Path(root_value).resolve(strict=True) != operator_root.resolve(strict=True):
        raise ValueError("engineering operator root metadata is not pinned")
    canonical_operator_root = operator_root.resolve(strict=True)
    if (
        operator_root.is_symlink()
        or canonical_operator_root != operator_root
    ):
        raise ValueError("engineering operator root is not the pinned checkout")
    operator_metadata = operator_root.stat()
    if (
        not stat.S_ISDIR(operator_metadata.st_mode)
        or operator_metadata.st_uid not in {0, current_euid}
        or operator_metadata.st_mode & 0o022
    ):
        raise ValueError("engineering operator checkout ownership or mode is unsafe")
    git_marker = operator_root / ".git"
    if git_marker.is_symlink() or not git_marker.exists():
        raise ValueError("engineering operator checkout is not a Git worktree")
    git_metadata = git_marker.lstat()
    if (
        not (stat.S_ISREG(git_metadata.st_mode) or stat.S_ISDIR(git_metadata.st_mode))
        or git_metadata.st_uid not in {0, current_euid}
        or git_metadata.st_mode & 0o022
    ):
        raise ValueError("engineering operator Git metadata is unsafe")

    python_executable = _trusted_python(payload.get("python_executable"))
    git_executable = _trusted_executable(payload.get("git_executable"), label="Git executable")
    claude_executable = _trusted_executable(
        payload.get("claude_executable"),
        label="Claude executable",
    )
    bwrap_executable = _trusted_executable(
        payload.get("bwrap_executable"),
        label="bubblewrap executable",
    )
    ssh_executable = _trusted_executable(payload.get("ssh_executable"), label="SSH executable")
    scp_executable = _trusted_executable(payload.get("scp_executable"), label="SCP executable")
    root_result = _git(
        operator_root,
        "rev-parse",
        "--show-toplevel",
        check=False,
        executable=git_executable,
    )
    if root_result.returncode != 0:
        raise ValueError("engineering operator checkout could not be verified")
    actual_root = Path(root_result.stdout.decode().strip()).resolve()
    if actual_root != operator_root.resolve():
        raise ValueError("engineering operator checkout root is invalid")

    workflow = (
        operator_root
        / "profile_templates"
        / "engineering"
        / "skills"
        / "eng-review"
        / "workflows"
        / "engineering-review.js"
    )
    if workflow.resolve(strict=True) != workflow:
        raise ValueError("review workflow template path is unsafe")
    _trusted_regular_file(workflow, label="review workflow template")
    workflow_parent = workflow.parent.stat()
    if (
        workflow_parent.st_uid not in {0, current_euid}
        or workflow_parent.st_mode & 0o022
    ):
        raise ValueError("review workflow directory ownership or mode is unsafe")
    profile_home = runtime_dir.parent
    if profile_home.is_symlink() or not profile_home.is_dir():
        raise ValueError("engineering profile home is unsafe")
    profile_metadata = profile_home.stat()
    if profile_metadata.st_uid != current_euid or profile_metadata.st_mode & 0o022:
        raise ValueError("engineering profile home ownership or mode is unsafe")
    return ReviewRuntime(
        profile_home=profile_home,
        operator_root=operator_root,
        workflow=workflow,
        python_executable=python_executable,
        git_executable=git_executable,
        claude_executable=claude_executable,
        bwrap_executable=bwrap_executable,
        ssh_executable=ssh_executable,
        scp_executable=scp_executable,
        approved_control_plane_commit=approved_control_plane_commit,
    )


def _canonical_json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def _git_env() -> dict[str, str]:
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    environment.update(
        {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_OPTIONAL_LOCKS": "0",
        }
    )
    return environment


def _load_profile_env(profile_home: Path, allowed_keys: set[str]) -> dict[str, str]:
    path = profile_home / ".env"
    if not path.exists():
        return {}
    _trusted_regular_file(path, label="profile environment", owner_only=True)
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key not in allowed_keys or not _SAFE_ENV_KEY_RE.fullmatch(key):
            continue
        value = value.strip()
        if (
            len(value) >= 2
            and value[0] == value[-1]
            and value[0] in {"'", '"'}
        ):
            value = value[1:-1]
        values[key] = value
    return values


def _reviewer_child_environment(
    runtime: ReviewRuntime,
    isolated_home: Path,
) -> dict[str, str]:
    """Build the minimal child environment without exposing the profile home.

    Authentication values may be required to start Claude, so they remain in
    the process environment. The reviewer receives no shell or general
    filesystem tools; its only repository surface is a narrow MCP server whose
    subprocess environment is separately scrubbed.
    """
    isolated_home.mkdir(mode=0o700)
    environment = _load_profile_env(
        runtime.profile_home,
        _CLAUDE_PROFILE_ENV_KEYS,
    )
    environment.update(
        {
            "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
            # Claude's generic scrub forces dontAsk back to default even with
            # an explicit allowlist. This reviewer has no shell tools, and its
            # only subprocess (the MCP server) is independently launched by
            # /usr/bin/env -i with no authentication variables.
            "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "0",
            "HOME": os.fspath(isolated_home),
            "HERMES_HOME": os.fspath(isolated_home),
            "XDG_CONFIG_HOME": os.fspath(isolated_home / ".config"),
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
            "MCP_CONNECTION_NONBLOCKING": "0",
            "PATH": os.pathsep.join(
                dict.fromkeys(
                    (
                        os.fspath(runtime.git_executable.parent),
                        "/usr/bin",
                        "/bin",
                    )
                )
            ),
            "TZ": os.environ.get("TZ", "UTC"),
        }
    )
    return environment


def _build_claude_command(
    runtime: ReviewRuntime,
    *,
    prompt: str,
    model: str,
    reviewer_mcp_server: Path,
    budget: float,
) -> list[str]:
    """Build the reviewer command with no shell or host-filesystem tools."""
    env_executable = Path("/usr/bin/env")
    _trusted_regular_file(
        env_executable,
        label="environment scrubber",
        executable=True,
    )
    python_executable = _trusted_python(os.fspath(runtime.python_executable))
    isolated_mcp_home = reviewer_mcp_server.parent / "mcp-home"
    mcp_config = json.dumps(
        {
            "mcpServers": {
                _REVIEW_GIT_MCP_SERVER: {
                    "type": "stdio",
                    "alwaysLoad": True,
                    "command": os.fspath(env_executable),
                    "args": [
                        "-i",
                        f"HOME={isolated_mcp_home}",
                        "LANG=C.UTF-8",
                        "LC_ALL=C.UTF-8",
                        "PATH=/usr/bin:/bin",
                        "TZ=UTC",
                        os.fspath(python_executable),
                        "-I",
                        os.fspath(reviewer_mcp_server),
                    ],
                }
            }
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return [
        os.fspath(runtime.claude_executable),
        "-p",
        prompt,
        "--model",
        model,
        "--effort",
        "xhigh",
        "--tools",
        ",".join(sorted(_CLAUDE_TOOLS)),
        "--allowedTools",
        ",".join(sorted(_CLAUDE_TOOLS)),
        "--permission-mode",
        "dontAsk",
        "--setting-sources",
        "local",
        "--disable-slash-commands",
        "--strict-mcp-config",
        "--mcp-config",
        mcp_config,
        "--no-chrome",
        "--output-format",
        "stream-json",
        "--verbose",
        "--max-budget-usd",
        str(budget),
        "--no-session-persistence",
    ]


def _git(
    repo: Path,
    *args: str,
    check: bool = True,
    executable: str | Path = "git",
    input_bytes: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    result = subprocess.run(
        (os.fspath(executable), *_TRUSTED_GIT_OPTIONS, *args),
        cwd=repo,
        stdin=subprocess.DEVNULL if input_bytes is None else None,
        input=input_bytes,
        capture_output=True,
        env=_git_env(),
        timeout=120,
        check=False,
    )
    if check and result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"git {' '.join(args)} failed: {detail}")
    return result


def _limit_review_pack_file() -> None:
    import resource

    soft_cap, hard_cap = resource.getrlimit(resource.RLIMIT_FSIZE)
    bounded = _MAX_REVIEW_PACK_BYTES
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


def _pack_review_objects(
    operator_repo: Path,
    pack_root: Path,
    object_ids: set[str],
    *,
    git_executable: str | Path,
) -> str:
    pack_directory = pack_root.parent
    try:
        result = subprocess.run(
            (
                os.fspath(git_executable),
                *_TRUSTED_GIT_OPTIONS,
                "pack-objects",
                "--quiet",
                os.fspath(pack_root),
            ),
            cwd=operator_repo,
            input=("\n".join(sorted(object_ids)) + "\n").encode("ascii"),
            capture_output=True,
            env=_git_env(),
            timeout=120,
            preexec_fn=_limit_review_pack_file,
            check=False,
        )
        if result.returncode != 0:
            raise ValueError("review object pack exceeds the bounded size limit")
        total_bytes = sum(
            path.stat().st_size
            for path in pack_directory.iterdir()
            if path.is_file() and not path.is_symlink()
        )
        if total_bytes > _MAX_REVIEW_PACK_BYTES:
            raise ValueError("review object pack exceeds the bounded size limit")
        packed = result.stdout.decode("ascii", errors="strict").strip()
        if not _SHA_RE.fullmatch(packed):
            raise ValueError("review object pack is malformed")
        return packed
    except BaseException:
        _clear_review_pack_directory(pack_directory)
        raise


def _kill_and_reap(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        process.kill()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _git_stdout_bounded(
    repo: Path,
    *args: str,
    executable: str | Path,
    max_bytes: int,
    retain: bool,
    limit_label: str,
) -> tuple[bytes, str]:
    """Stream Git stdout through a hard memory bound and incremental digest."""
    with tempfile.TemporaryFile() as stderr_file:
        process = subprocess.Popen(
            (os.fspath(executable), *_TRUSTED_GIT_OPTIONS, *args),
            cwd=repo,
            env=_git_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=stderr_file,
        )
        if process.stdout is None:
            _kill_and_reap(process)
            raise ValueError("Git output pipe is unavailable")
        digest = hashlib.sha256()
        payload = bytearray()
        total = 0
        deadline = time.monotonic() + 120
        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ)
        try:
            while True:
                remaining_time = deadline - time.monotonic()
                if remaining_time <= 0:
                    _kill_and_reap(process)
                    raise ValueError(f"git {' '.join(args)} timed out")
                if not selector.select(remaining_time):
                    _kill_and_reap(process)
                    raise ValueError(f"git {' '.join(args)} timed out")
                chunk = os.read(
                    process.stdout.fileno(),
                    min(65536, max_bytes + 1 - total),
                )
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    _kill_and_reap(process)
                    raise ValueError(f"{limit_label} exceeds the bounded size limit")
                digest.update(chunk)
                if retain:
                    payload.extend(chunk)
        except BaseException:
            _kill_and_reap(process)
            raise
        finally:
            selector.close()
            process.stdout.close()
        remaining_time = deadline - time.monotonic()
        try:
            returncode = process.wait(timeout=max(0.001, remaining_time))
        except subprocess.TimeoutExpired as exc:
            _kill_and_reap(process)
            raise ValueError(f"git {' '.join(args)} timed out") from exc
        if returncode != 0:
            stderr_file.seek(0)
            detail = stderr_file.read(65537).decode("utf-8", errors="replace").strip()
            raise ValueError(f"git {' '.join(args)} failed: {detail}")
        return bytes(payload), digest.hexdigest()


def _read_owner_file_bounded(path: Path, *, max_bytes: int, label: str) -> bytes:
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
    descriptor = os.open(path, flags)
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != _current_euid()
            or metadata.st_mode & 0o022
        ):
            raise ValueError(f"{label} ownership or mode is unsafe")
        if metadata.st_size > max_bytes:
            raise ValueError(f"{label} exceeds the bounded size limit")
        payload = bytearray()
        while len(payload) <= max_bytes:
            chunk = os.read(descriptor, min(65536, max_bytes + 1 - len(payload)))
            if not chunk:
                break
            payload.extend(chunk)
        if len(payload) > max_bytes:
            raise ValueError(f"{label} exceeds the bounded size limit")
        return bytes(payload)
    finally:
        os.close(descriptor)


def _resolve_commit(repo: Path, revision: str, *, git_executable: str | Path) -> str:
    value = _git(
        repo,
        "rev-parse",
        "--verify",
        f"{revision}^{{commit}}",
        executable=git_executable,
    ).stdout.decode().strip()
    if not _SHA_RE.fullmatch(value):
        raise ValueError(f"revision {revision!r} did not resolve to a full commit")
    return value


def build_manifest(
    *,
    repo: Path,
    repository: str,
    base: str,
    head: str,
    spec: Path,
    git_executable: str | Path = "git",
) -> dict[str, Any]:
    repo = repo.resolve()
    if not (repo / ".git").exists():
        raise ValueError("review repository is not a Git worktree")
    base_sha = _resolve_commit(repo, base, git_executable=git_executable)
    head_sha = _resolve_commit(repo, head, git_executable=git_executable)
    current_head = _resolve_commit(repo, "HEAD", git_executable=git_executable)
    if current_head != head_sha:
        raise ValueError("review head does not match the checked-out HEAD")
    if (
        _git(
            repo,
            "merge-base",
            "--is-ancestor",
            base_sha,
            head_sha,
            check=False,
            executable=git_executable,
        ).returncode
        != 0
    ):
        raise ValueError("review base is not an ancestor of head")

    spec_path = spec if spec.is_absolute() else repo / spec
    if spec_path.is_symlink():
        raise ValueError("review spec must not be a symlink")
    spec_path = spec_path.resolve()
    try:
        spec_relative = spec_path.relative_to(repo).as_posix()
    except ValueError as exc:
        raise ValueError("review spec must be inside the candidate repository") from exc
    if any(character in spec_relative for character in "\x00\r\n"):
        raise ValueError("review spec path contains unsafe characters")
    try:
        spec_metadata = spec_path.lstat()
    except FileNotFoundError as exc:
        raise ValueError("review spec is unavailable") from exc
    if (
        not stat.S_ISREG(spec_metadata.st_mode)
        or spec_metadata.st_uid != _current_euid()
        or spec_metadata.st_mode & 0o022
    ):
        raise ValueError("review spec ownership or mode is unsafe")

    tree_entry = _git(
        repo,
        "--literal-pathspecs",
        "ls-tree",
        "-z",
        "--full-tree",
        head_sha,
        "--",
        spec_relative,
        executable=git_executable,
    ).stdout
    entries = [entry for entry in tree_entry.split(b"\0") if entry]
    expected_status = (
        b"" if entries else b"?? " + spec_relative.encode("utf-8") + b"\0"
    )
    try:
        status, _ = _git_stdout_bounded(
            repo,
            "status",
            "--porcelain=v1",
            "-z",
            "--ignore-submodules=none",
            "--untracked-files=all",
            executable=git_executable,
            max_bytes=max(_MAX_STATUS_BYTES, len(expected_status)),
            retain=True,
            limit_label="review worktree status",
        )
    except ValueError as exc:
        if entries:
            raise ValueError(
                "review worktree must be clean so the candidate is exact"
            ) from exc
        raise ValueError(
            "review worktree may contain only the untracked operator-bound specification"
        ) from exc
    if entries:
        if len(entries) != 1 or b"\t" not in entries[0] or status:
            raise ValueError("review worktree must be clean so the candidate is exact")
        metadata, raw_path = entries[0].split(b"\t", 1)
        metadata_parts = metadata.decode("ascii", errors="strict").split()
        if (
            len(metadata_parts) != 3
            or metadata_parts[0] not in {"100644", "100755"}
            or metadata_parts[1] != "blob"
            or not _SHA_RE.fullmatch(metadata_parts[2])
            or raw_path.decode("utf-8", errors="strict") != spec_relative
        ):
            raise ValueError("review spec must be a regular Git blob at the exact review head")
        spec_blob_sha: str | None = metadata_parts[2]
        spec_origin = "head-blob"
        spec_bytes, _ = _git_stdout_bounded(
            repo,
            "cat-file",
            "blob",
            spec_blob_sha,
            executable=git_executable,
            max_bytes=_MAX_SPEC_BYTES,
            retain=True,
            limit_label="review spec",
        )
    else:
        if status != expected_status:
            raise ValueError(
                "review worktree may contain only the untracked operator-bound specification"
            )
        spec_blob_sha = None
        spec_origin = "operator-bound"
        spec_bytes = _read_owner_file_bounded(
            spec_path,
            max_bytes=_MAX_SPEC_BYTES,
            label="review spec",
        )
    try:
        spec_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ValueError("review spec must be valid UTF-8 text") from exc
    if b"\0" in spec_bytes:
        raise ValueError("review spec must not contain NUL bytes")

    changed_raw, _ = _git_stdout_bounded(
        repo,
        "diff",
        "--name-only",
        "-z",
        "--ignore-submodules=none",
        f"{base_sha}...{head_sha}",
        executable=git_executable,
        max_bytes=_MAX_CHANGED_PATH_BYTES,
        retain=True,
        limit_label="candidate changed-file list",
    )
    changed_files = [item.decode("utf-8") for item in changed_raw.split(b"\0") if item]
    if not changed_files:
        raise ValueError("candidate has no changed files to review")
    if len(changed_files) > _MAX_CHANGED_FILES:
        raise ValueError(
            f"candidate changes {len(changed_files)} files; split it into reviews of at most "
            f"{_MAX_CHANGED_FILES} files"
        )
    _, diff_sha256 = _git_stdout_bounded(
        repo,
        "diff",
        "--binary",
        "--no-ext-diff",
        "--no-textconv",
        "--ignore-submodules=none",
        f"{base_sha}...{head_sha}",
        executable=git_executable,
        max_bytes=_MAX_DIFF_BYTES,
        retain=False,
        limit_label="candidate diff",
    )
    tree_sha = _git(
        repo,
        "rev-parse",
        f"{head_sha}^{{tree}}",
        executable=git_executable,
    ).stdout.decode().strip()
    if not _SHA_RE.fullmatch(tree_sha):
        raise ValueError("candidate tree did not resolve to a full SHA")

    manifest: dict[str, Any] = {
        "schemaVersion": 1,
        "repository": repository,
        "base": base_sha,
        "head": head_sha,
        "tree": tree_sha,
        "candidateCodeDigest": candidate_code_digest(
            repository,
            base_sha,
            head_sha,
            tree_sha,
        ),
        "spec": spec_relative,
        "specBlobSha": spec_blob_sha,
        "specOrigin": spec_origin,
        "specSha256": hashlib.sha256(spec_bytes).hexdigest(),
        "diffSha256": diff_sha256,
        "materialFiles": changed_files,
        "totalChangedFiles": len(changed_files),
    }
    # The manifest digest binds only location-independent candidate identity
    # (repo/base/head/tree/spec/diff/files). Two clean worktrees with identical
    # content therefore produce the same digest, so review and security receipts
    # validate across equivalent checkouts at different absolute paths.
    manifest["manifestSha256"] = hashlib.sha256(_canonical_json(manifest)).hexdigest()
    # The absolute worktree path is the runtime binding the rendered workflow
    # uses to inspect the candidate. It is added AFTER the digest so a relocated
    # (but otherwise identical) worktree never perturbs the receipt context.
    manifest["worktree"] = str(repo)
    return manifest


def _load_bound_spec(
    repo: Path,
    manifest: dict[str, Any],
    *,
    git_executable: str | Path,
) -> bytes:
    """Reload the exact spec bytes bound by the manifest."""
    blob = manifest["specBlobSha"]
    if blob is not None:
        payload, _ = _git_stdout_bounded(
            repo,
            "cat-file",
            "blob",
            blob,
            executable=git_executable,
            max_bytes=_MAX_SPEC_BYTES,
            retain=True,
            limit_label="review spec",
        )
    else:
        spec_path = repo / manifest["spec"]
        if spec_path.is_symlink():
            raise ValueError("review spec must not be a symlink")
        metadata = spec_path.lstat()
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != _current_euid()
            or metadata.st_mode & 0o022
        ):
            raise ValueError("review spec ownership or mode is unsafe")
        payload = _read_owner_file_bounded(
            spec_path,
            max_bytes=_MAX_SPEC_BYTES,
            label="review spec",
        )
    if hashlib.sha256(payload).hexdigest() != manifest["specSha256"]:
        raise ValueError("review spec changed after the candidate was bound")
    return payload


def _validate_expected_spec_digest(manifest: dict[str, Any], expected: str) -> None:
    if (
        not _SHA256_RE.fullmatch(expected)
        or manifest["specSha256"] != expected
    ):
        raise ValueError("review spec does not match the planner handoff digest")


def _materialize_candidate(
    operator_repo: Path,
    base_sha: str,
    head_sha: str,
    destination: Path,
    *,
    git_executable: str | Path = "git",
) -> Path:
    """Bind an owner-only object repository to the exact head without a checkout.

    A real checkout can execute repository-local clean/smudge/process filters.
    A registered worktree also mutates ``operator_repo/.git/worktrees``, which
    invalidates a signed release while a review is running. This independent
    repository contains an exact pack for the validated base-to-head range and
    the full base snapshot, so it neither depends on mutable source objects nor
    copies history older than the review boundary.
    """
    destination.mkdir(mode=0o700)
    _git(
        destination,
        "init",
        "--quiet",
        executable=git_executable,
    )
    parent_output = _git(
        operator_repo,
        "show",
        "-s",
        "--format=%P",
        base_sha,
        executable=git_executable,
    ).stdout.decode("utf-8", errors="strict").strip()
    base_parents = parent_output.split() if parent_output else []
    if any(not _SHA_RE.fullmatch(parent) for parent in base_parents):
        raise ValueError("review base parent set is malformed")
    exclusions = tuple(f"^{parent}" for parent in base_parents)
    graph_bytes, _ = _git_stdout_bounded(
        operator_repo,
        "rev-list",
        "--parents",
        head_sha,
        *exclusions,
        executable=git_executable,
        max_bytes=_MAX_REVIEW_OBJECT_LIST_BYTES,
        retain=True,
        limit_label="review commit range",
    )
    graph_output = graph_bytes.decode("ascii", errors="strict")
    graph: dict[str, tuple[str, ...]] = {}
    for line in graph_output.splitlines():
        parts = line.split()
        if not parts or any(not _SHA_RE.fullmatch(value) for value in parts):
            raise ValueError("review commit range is malformed")
        graph[parts[0]] = tuple(parts[1:])
    if (
        base_sha not in graph
        or head_sha not in graph
        or not 0 < len(graph) <= _MAX_REVIEW_RANGE_COMMITS
    ):
        raise ValueError("review commit range exceeds the bounded limit")

    boundary_parents = {
        parent
        for parents in graph.values()
        for parent in parents
        if parent not in graph
    }
    object_ids: set[str] = {*graph, *boundary_parents}
    # Commit objects preserve ancestry. Only the exact base/head snapshots are
    # inspectable by the reviewer, so do not copy tree/blob objects reachable
    # solely from intermediate commits. Otherwise a candidate can add and
    # delete a huge blob while keeping the final diff small, exhausting disk
    # during pack creation.
    for revision in (base_sha, head_sha):
        root_tree = _git(
            operator_repo,
            "rev-parse",
            f"{revision}^{{tree}}",
            executable=git_executable,
        ).stdout.decode("ascii", errors="strict").strip()
        if not _SHA_RE.fullmatch(root_tree):
            raise ValueError("review snapshot tree is malformed")
        object_ids.add(root_tree)
        snapshot, _ = _git_stdout_bounded(
            operator_repo,
            "ls-tree",
            "-r",
            "-t",
            "-z",
            "--full-tree",
            revision,
            executable=git_executable,
            max_bytes=_MAX_REVIEW_OBJECT_LIST_BYTES,
            retain=True,
            limit_label="review snapshot",
        )
        for entry in (item for item in snapshot.split(b"\0") if item):
            try:
                metadata, _path = entry.split(b"\t", 1)
                _mode, kind, raw_object_id = metadata.split()
                object_id = raw_object_id.decode("ascii", errors="strict")
            except (UnicodeDecodeError, ValueError) as error:
                raise ValueError("review snapshot is malformed") from error
            if kind not in {b"blob", b"tree", b"commit"} or not _SHA_RE.fullmatch(
                object_id
            ):
                raise ValueError("review snapshot is malformed")
            if kind != b"commit":
                object_ids.add(object_id)
    if len(object_ids) > _MAX_REVIEW_RANGE_OBJECTS:
        raise ValueError("review object range exceeds the bounded limit")

    pack_root = destination / ".git" / "objects" / "pack" / "review"
    _pack_review_objects(
        operator_repo,
        pack_root,
        object_ids,
        git_executable=git_executable,
    )
    if boundary_parents:
        shallow = destination / ".git" / "shallow"
        shallow.write_text("\n".join(sorted(boundary_parents)) + "\n", encoding="ascii")
        os.chmod(shallow, 0o400)
    _git(
        destination,
        "update-ref",
        "--no-deref",
        "HEAD",
        head_sha,
        executable=git_executable,
    )
    checked_out = _resolve_commit(destination, "HEAD", git_executable=git_executable)
    if checked_out != head_sha:
        raise ValueError("candidate checkout HEAD does not match the bound head")
    if (
        _git(
            destination,
            "merge-base",
            "--is-ancestor",
            base_sha,
            head_sha,
            check=False,
            executable=git_executable,
        ).returncode
        != 0
    ):
        raise ValueError("candidate object repository lost the reviewed ancestry")
    if {entry.name for entry in destination.iterdir()} != {".git"}:
        raise ValueError("candidate object worktree unexpectedly contains checked-out files")
    return destination


def _remove_candidate(
    operator_repo: Path,
    destination: Path,
    *,
    git_executable: str | Path = "git",
) -> None:
    """Remove the independent candidate repository or fail closed."""
    del operator_repo, git_executable
    try:
        metadata = destination.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(metadata.st_mode):
        destination.unlink()
        raise ValueError("ephemeral candidate repository path was replaced")
    try:
        shutil.rmtree(destination)
    except OSError as exc:
        raise ValueError("failed to remove the ephemeral candidate repository") from exc
    if destination.exists():
        raise ValueError("failed to remove the ephemeral candidate repository")


def _remove_candidate_preserving_termination(
    operator_repo: Path,
    destination: Path,
    *,
    primary_error: BaseException | None,
    git_executable: str | Path = "git",
) -> None:
    try:
        _remove_candidate(
            operator_repo,
            destination,
            git_executable=git_executable,
        )
    except BaseException as cleanup_error:
        if isinstance(primary_error, _ReviewTermination):
            raise primary_error from cleanup_error
        raise


def render_workflow(
    template: str,
    manifest: dict[str, Any],
    *,
    git_tools: str,
) -> str:
    if (
        template.count(_MANIFEST_JSON_TOKEN) != 1
        or template.count(_MANIFEST_SHA_TOKEN) != 1
        or template.count(_GIT_TOOLS_TOKEN) != 1
    ):
        raise ValueError("workflow template does not contain exactly one candidate binding")
    manifest_json = _canonical_json(manifest).decode("utf-8")
    escaped_manifest = json.dumps(manifest_json, ensure_ascii=True)[1:-1]
    escaped_tools = json.dumps(git_tools, ensure_ascii=True)[1:-1]
    return (
        template.replace(_MANIFEST_JSON_TOKEN, escaped_manifest)
        .replace(_MANIFEST_SHA_TOKEN, manifest["manifestSha256"])
        .replace(_GIT_TOOLS_TOKEN, escaped_tools)
    )


def _write_reviewer_git_wrapper(
    destination: Path,
    *,
    repo: Path,
    git_executable: Path,
    base: str,
    head: str,
    material_files: list[str],
    spec_path: str,
    spec_file: Path | None = None,
    spec_sha256: str | None = None,
) -> None:
    """Create the only Git entry point exposed to the untrusted reviewer."""
    repo = repo.resolve(strict=True)
    git_executable = git_executable.resolve(strict=True)
    if spec_file is None:
        source = (repo / spec_path).resolve(strict=True)
        payload = source.read_bytes()
        private_spec = destination.with_name(f".{destination.name}.bound-spec")
        descriptor = os.open(
            private_spec,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o400,
        )
        try:
            remaining = memoryview(payload)
            while remaining:
                written = os.write(descriptor, remaining)
                if written <= 0:
                    raise OSError("short bound specification write")
                remaining = remaining[written:]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        spec_file = private_spec
    spec_file = spec_file.resolve(strict=True)
    spec_sha256 = spec_sha256 or hashlib.sha256(spec_file.read_bytes()).hexdigest()
    wrapper = f"""#!{Path(sys.executable).resolve()}
from __future__ import annotations

import hashlib
import os
import stat
import sys
from pathlib import Path

REPO = Path({str(repo)!r})
GIT = {os.fspath(git_executable)!r}
BASE = {base!r}
HEAD = {head!r}
MATERIAL_FILES = {material_files!r}
SPEC_PATH = {spec_path!r}
SPEC_FILE = Path({os.fspath(spec_file)!r})
SPEC_SHA256 = {spec_sha256!r}
ALLOWED_COMMANDS = {{"diff", "show", "spec"}}
COMMON_INSPECTION_OPTIONS = {{
    "--abbrev",
    "--binary",
    "--check",
    "--compact-summary",
    "--find-copies",
    "--find-copies-harder",
    "--find-renames",
    "--full-index",
    "--histogram",
    "--ignore-all-space",
    "--ignore-blank-lines",
    "--ignore-cr-at-eol",
    "--ignore-space-at-eol",
    "--ignore-space-change",
    "--irreversible-delete",
    "--minimal",
    "--name-only",
    "--name-status",
    "--no-abbrev",
    "--no-color",
    "--no-ext-diff",
    "--no-patch",
    "--no-renames",
    "--no-textconv",
    "--numstat",
    "--patch",
    "--patch-with-raw",
    "--patch-with-stat",
    "--patience",
    "--raw",
    "--rename-empty",
    "--shortstat",
    "--stat",
    "--summary",
    "--word-diff",
    "-C",
    "-D",
    "-M",
    "-p",
    "-s",
    "-u",
}}
ALLOWED_EXACT_OPTIONS = {{
    "diff": COMMON_INSPECTION_OPTIONS,
    "show": COMMON_INSPECTION_OPTIONS
    | {{
        "--abbrev-commit",
        "--decorate",
        "--no-abbrev-commit",
        "--no-decorate",
        "--no-notes",
        "--oneline",
        "--parents",
        "--show-notes",
    }},
}}
COMMON_INSPECTION_PREFIXES = (
    "--abbrev=",
    "--anchored=",
    "--color-moved=",
    "--color-moved-ws=",
    "--diff-algorithm=",
    "--diff-filter=",
    "--dirstat=",
    "--dirstat-by-file=",
    "--dst-prefix=",
    "--find-copies=",
    "--find-renames=",
    "--inter-hunk-context=",
    "--line-prefix=",
    "--relative=",
    "--src-prefix=",
    "--stat=",
    "--stat-count=",
    "--stat-graph-width=",
    "--stat-name-width=",
    "--stat-width=",
    "--submodule=",
    "--unified=",
    "--word-diff=",
    "--word-diff-regex=",
)
ALLOWED_OPTION_PREFIXES = {{
    "diff": COMMON_INSPECTION_PREFIXES,
    "show": COMMON_INSPECTION_PREFIXES
    + (
        "--date=",
        "--decorate=",
        "--encoding=",
        "--format=",
        "--notes=",
        "--pretty=",
    ),
}}


def reject() -> int:
    print("review Git command is outside the read-only policy", file=sys.stderr)
    return 2


def emit_spec() -> int:
    if not SPEC_FILE.is_absolute() or SPEC_FILE.is_symlink():
        return reject()
    metadata = SPEC_FILE.lstat()
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.geteuid()
        or metadata.st_mode & 0o077
    ):
        return reject()
    descriptor = os.open(SPEC_FILE, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        payload = b""
        while len(payload) <= {_MAX_SPEC_BYTES}:
            chunk = os.read(descriptor, min(65536, {_MAX_SPEC_BYTES} + 1 - len(payload)))
            if not chunk:
                break
            payload += chunk
    finally:
        os.close(descriptor)
    if (
        len(payload) > {_MAX_SPEC_BYTES}
        or hashlib.sha256(payload).hexdigest() != SPEC_SHA256
    ):
        return reject()
    remaining = memoryview(payload)
    while remaining:
        written = os.write(sys.stdout.fileno(), remaining)
        if written <= 0:
            return reject()
        remaining = remaining[written:]
    return 0


def main() -> int:
    args = sys.argv[1:]
    if len(args) < 3 or args[0] != "-C":
        return reject()
    candidate_root = Path(args[1])
    if not candidate_root.is_absolute() or candidate_root.resolve() != REPO:
        return reject()
    command = args[2]
    command_args = args[3:]
    if command not in ALLOWED_COMMANDS:
        return reject()
    if command == "diff":
        if len(command_args) != 1 or not command_args[0].isdigit():
            return reject()
        batch_index = int(command_args[0])
        start = batch_index * {_FILE_BATCH_SIZE}
        files = MATERIAL_FILES[start:start + {_FILE_BATCH_SIZE}]
        if not files or batch_index < 0:
            return reject()
        command_args = ["--binary", f"{{BASE}}..{{HEAD}}", "--", *files]
    elif command == "show":
        if len(command_args) != 2 or command_args[0] not in {{"base", "head"}}:
            return reject()
        revision, path = command_args
        if path not in MATERIAL_FILES:
            return reject()
        bound_sha = BASE if revision == "base" else HEAD
        command_args = [f"{{bound_sha}}:{{path}}"]
    elif command == "spec":
        if command_args:
            return reject()
        return emit_spec()
    after_separator = False
    for argument in command_args:
        if not argument or any(character in argument for character in "\\x00\\r\\n"):
            return reject()
        if argument == "--":
            after_separator = True
            continue
        if not after_separator and argument.startswith("-"):
            if argument.startswith("--pretty=") and not argument.startswith(
                ("--pretty=format:", "--pretty=tformat:")
            ):
                return reject()
            if argument not in ALLOWED_EXACT_OPTIONS[command] and not any(
                argument.startswith(prefix)
                for prefix in ALLOWED_OPTION_PREFIXES[command]
            ):
                return reject()
            if "%G" in argument:
                return reject()
            continue
        operand = Path(argument)
        if operand.is_absolute() or ".." in operand.parts:
            return reject()

    safe_command_options = ()
    if command in {{"diff", "show"}}:
        safe_command_options = (
            "--no-ext-diff",
            "--no-textconv",
            "--ignore-submodules=none",
        )
    environment = {{
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_LITERAL_PATHSPECS": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_PAGER": "cat",
        "HOME": os.fspath(REPO),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
        "PAGER": "cat",
        "PATH": os.pathsep.join((os.fspath(Path(GIT).parent), "/usr/bin", "/bin")),
        "TZ": os.environ.get("TZ", "UTC"),
    }}
    os.execve(
        GIT,
        (
            GIT,
            "--no-optional-locks",
            "--literal-pathspecs",
            "-c",
            "core.pager=cat",
            "-c",
            "color.ui=false",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.attributesFile=/dev/null",
            "-c",
            "core.excludesFile=/dev/null",
            "-c",
            "diff.orderFile=/dev/null",
            "-c",
            "gpg.program=false",
            "-c",
            "gpg.ssh.program=false",
            "-c",
            "gpg.x509.program=false",
            "-c",
            "mailmap.blob=",
            "-c",
            "mailmap.file=",
            "-C",
            os.fspath(REPO),
            command,
            *safe_command_options,
            *command_args,
        ),
        environment,
    )


if __name__ == "__main__":
    raise SystemExit(main())
"""
    destination.write_text(wrapper, encoding="utf-8")
    destination.chmod(0o500)


def _write_reviewer_mcp_server(
    destination: Path,
    *,
    reviewer_git: Path,
    repo: Path,
    material_files: list[str],
    audit_log: Path,
    spec_path: str,
    spec_sha256: str,
    spec_audit_log: Path,
    evidence_seed: str,
) -> None:
    """Create a narrow stdio MCP facade over the hardened Git wrapper.

    Claude Code treats several read-only shell commands as implicitly allowed,
    even in ``dontAsk`` mode. Exposing Bash would therefore let candidate
    instructions read the reviewer's authentication environment. This server
    keeps Bash out of the model tool surface and accepts only structured
    manifest-bound parameters for two read-only Git operations.
    """
    reviewer_git = reviewer_git.resolve(strict=True)
    repo = repo.resolve(strict=True)
    audit_log = audit_log.resolve()
    spec_audit_log = spec_audit_log.resolve()
    server = f"""#!{Path(sys.executable).resolve()}
from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import selectors
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

WRAPPER = Path({os.fspath(reviewer_git)!r})
REPO = Path({os.fspath(repo)!r})
AUDIT_LOG = Path({os.fspath(audit_log)!r})
SPEC_AUDIT_LOG = Path({os.fspath(spec_audit_log)!r})
EVIDENCE_SEED = {evidence_seed!r}
MATERIAL_FILES = {material_files!r}
SPEC_PATH = {spec_path!r}
SPEC_SHA256 = {spec_sha256!r}
BATCH_SIZE = {_FILE_BATCH_SIZE}
MAX_OUTPUT_BYTES = 4194304
FORBIDDEN_ENV = {{
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "OC_REVIEW_ATTESTATION_KEY",
}}


def fail(message: str) -> RuntimeError:
    return RuntimeError(message)


def trusted_file(path: Path, *, executable: bool = False) -> None:
    if not path.is_absolute() or path.is_symlink():
        raise fail("review MCP configuration is unsafe")
    metadata = path.lstat()
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.geteuid()
        or metadata.st_mode & 0o077
        or (executable and not metadata.st_mode & 0o100)
    ):
        raise fail("review MCP configuration is unsafe")


def validate_startup() -> None:
    trusted_file(WRAPPER, executable=True)
    if REPO.is_symlink() or not REPO.is_dir():
        raise fail("review MCP candidate is unsafe")
    metadata = REPO.stat()
    if metadata.st_uid != os.geteuid() or metadata.st_mode & 0o077:
        raise fail("review MCP candidate is unsafe")
    if FORBIDDEN_ENV.intersection(os.environ):
        raise fail("review MCP inherited a forbidden authentication environment")
    AUDIT_LOG.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    for audit_path in (AUDIT_LOG, SPEC_AUDIT_LOG):
        if audit_path.exists():
            trusted_file(audit_path)


def run_git(command: str, *arguments: str) -> bytes:
    environment = {{
        "HOME": os.fspath(REPO),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
        "PATH": os.pathsep.join((os.fspath(WRAPPER.parent), "/usr/bin", "/bin")),
        "TZ": os.environ.get("TZ", "UTC"),
    }}
    process = subprocess.Popen(
        (os.fspath(WRAPPER), "-C", os.fspath(REPO), command, *arguments),
        cwd=REPO,
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    if process.stdout is None:
        process.kill()
        process.wait()
        raise fail("review Git output pipe is unavailable")
    deadline = time.monotonic() + 120
    output = bytearray()
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)
    try:
        while True:
            remaining_time = deadline - time.monotonic()
            if remaining_time <= 0 or not selector.select(remaining_time):
                process.kill()
                process.wait()
                raise fail("review Git command timed out")
            chunk = os.read(
                process.stdout.fileno(),
                min(65536, MAX_OUTPUT_BYTES + 1 - len(output)),
            )
            if not chunk:
                break
            output.extend(chunk)
            if len(output) > MAX_OUTPUT_BYTES:
                process.kill()
                process.wait()
                raise fail("review Git output is too large; narrow the requested paths")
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
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
        raise fail("review Git command timed out")
    if returncode != 0:
        raise fail("review Git command was rejected or failed")
    return bytes(output)


def append_audit(path: Path, record: dict[str, Any]) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    descriptor = os.open(path, flags, 0o600)
    try:
        metadata = os.fstat(descriptor)
        if metadata.st_uid != os.geteuid() or metadata.st_mode & 0o077:
            raise fail("review MCP audit log is unsafe")
        payload = json.dumps(record, sort_keys=True, separators=(",", ":")) + "\\n"
        remaining = memoryview(payload.encode("utf-8"))
        while remaining:
            written = os.write(descriptor, remaining)
            if written <= 0:
                raise fail("review MCP audit log write was incomplete")
            remaining = remaining[written:]
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def build_server():
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP(
        "review-git",
        instructions=(
            "Read-only inspection of the exact Git-derived review candidate. "
            "No shell, filesystem, network, environment, or mutation tools exist."
        ),
    )

    @mcp.tool()
    def git_diff(batch_index: int) -> str:
        \"\"\"Inspect one manifest-bound candidate diff batch by zero-based index.\"\"\"
        if isinstance(batch_index, bool) or not isinstance(batch_index, int):
            raise fail("batch_index must be an integer")
        start = batch_index * BATCH_SIZE
        files = MATERIAL_FILES[start:start + BATCH_SIZE]
        if batch_index < 0 or not files:
            raise fail("batch_index is outside the manifest")
        content = run_git("diff", str(batch_index))
        digest = hashlib.sha256(content).hexdigest()
        nonce = hashlib.sha256(
            f"{{EVIDENCE_SEED}}:{{secrets.token_hex(32)}}:{{batch_index}}:{{digest}}".encode()
        ).hexdigest()
        record = {{
            "batchIndex": batch_index,
            "contentSha256": digest,
            "evidenceNonce": nonce,
            "files": files,
        }}
        append_audit(AUDIT_LOG, record)
        return json.dumps({{**record, "diff": content.decode("utf-8", errors="replace")}})

    @mcp.tool()
    def git_show(revision: str, path: str) -> str:
        \"\"\"Read one manifest file from the bound base or head revision.\"\"\"
        if revision not in {{"base", "head"}} or path not in MATERIAL_FILES:
            raise fail("revision or path is outside the manifest")
        return run_git("show", revision, path).decode("utf-8", errors="replace")

    @mcp.tool()
    def git_spec() -> str:
        \"\"\"Read the exact committed review specification and return audit evidence.\"\"\"
        content = run_git("spec")
        digest = hashlib.sha256(content).hexdigest()
        if digest != SPEC_SHA256:
            raise fail("review specification digest does not match the manifest")
        nonce = hashlib.sha256(
            f"{{EVIDENCE_SEED}}:{{secrets.token_hex(32)}}:spec:{{SPEC_PATH}}:{{digest}}".encode()
        ).hexdigest()
        record = {{
            "specPath": SPEC_PATH,
            "specSha256": digest,
            "evidenceNonce": nonce,
        }}
        append_audit(SPEC_AUDIT_LOG, record)
        return json.dumps({{
            **record,
            "spec": content.decode("utf-8", errors="strict"),
        }})

    return mcp


def main() -> int:
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    try:
        validate_startup()
        build_server().run()
    except KeyboardInterrupt:
        return 0
    except Exception:
        print("review Git MCP server failed closed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""
    destination.write_text(server, encoding="utf-8")
    destination.chmod(0o500)


def _load_inspection_audit(
    audit_log: Path,
    *,
    material_files: list[str],
) -> list[dict[str, Any]]:
    """Load every unique inspection call and require coverage of each diff batch."""
    if audit_log.is_symlink() or not audit_log.is_file():
        raise ValueError("review workflow omitted its Git inspection audit")
    metadata = audit_log.stat()
    if metadata.st_uid != _current_euid() or metadata.st_mode & 0o077:
        raise ValueError("review Git inspection audit ownership or mode is unsafe")
    records: list[dict[str, Any]] = []
    try:
        audit_text = _read_owner_file_bounded(
            audit_log,
            max_bytes=_MAX_AUDIT_BYTES,
            label="review Git inspection audit",
        ).decode("utf-8", errors="strict")
        for line in audit_text.splitlines():
            record = json.loads(line)
            if not isinstance(record, dict):
                raise ValueError
            records.append(record)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError("review Git inspection audit is malformed") from exc

    expected_batches = math.ceil(len(material_files) / _FILE_BATCH_SIZE)
    seen_nonces: set[str] = set()
    covered_batches: set[int] = set()
    for record in records:
        index = record.get("batchIndex")
        expected_files = material_files[index * _FILE_BATCH_SIZE:(index + 1) * _FILE_BATCH_SIZE] if isinstance(index, int) else []
        if (
            isinstance(index, bool)
            or not isinstance(index, int)
            or index < 0
            or index >= expected_batches
            or record.get("files") != expected_files
            or not _SHA256_RE.fullmatch(str(record.get("contentSha256", "")))
            or not _SHA256_RE.fullmatch(str(record.get("evidenceNonce", "")))
        ):
            raise ValueError("review Git inspection audit contains an invalid record")
        nonce = record["evidenceNonce"]
        if nonce in seen_nonces:
            raise ValueError("review Git inspection audit contains replayed evidence")
        seen_nonces.add(nonce)
        covered_batches.add(index)
    if covered_batches != set(range(expected_batches)):
        raise ValueError("review workflow did not inspect every manifest batch")
    return sorted(records, key=lambda record: (record["batchIndex"], record["evidenceNonce"]))


def _load_spec_audit(
    audit_log: Path,
    *,
    spec_path: str,
    spec_sha256: str,
) -> list[dict[str, Any]]:
    """Load every unique exact-spec inspection emitted by the MCP server."""
    if audit_log.is_symlink() or not audit_log.is_file():
        raise ValueError("review workflow omitted its Git specification audit")
    metadata = audit_log.stat()
    if metadata.st_uid != _current_euid() or metadata.st_mode & 0o077:
        raise ValueError("review Git specification audit ownership or mode is unsafe")
    try:
        audit_text = _read_owner_file_bounded(
            audit_log,
            max_bytes=_MAX_AUDIT_BYTES,
            label="review Git specification audit",
        ).decode("utf-8", errors="strict")
        records = [
            json.loads(line)
            for line in audit_text.splitlines()
        ]
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("review Git specification audit is malformed") from exc
    expected: list[dict[str, Any]] = []
    seen_nonces: set[str] = set()
    for record in records:
        if (
            not isinstance(record, dict)
            or record.get("specPath") != spec_path
            or record.get("specSha256") != spec_sha256
            or not _SHA256_RE.fullmatch(str(record.get("evidenceNonce", "")))
            or set(record) != {"specPath", "specSha256", "evidenceNonce"}
        ):
            raise ValueError("review Git specification audit contains an invalid record")
        nonce = record["evidenceNonce"]
        if nonce in seen_nonces:
            raise ValueError("review Git specification audit contains replayed evidence")
        seen_nonces.add(nonce)
        expected.append(record)
    if not expected:
        raise ValueError("review workflow did not inspect the committed specification")
    return sorted(expected, key=lambda record: record["evidenceNonce"])


def _validate_inspection_evidence(
    result: dict[str, Any],
    audit_records: list[dict[str, Any]],
    spec_records: list[dict[str, Any]],
) -> None:
    supplied = result.get("inspectionEvidence")
    if (
        not isinstance(supplied, list)
        or any(
            not isinstance(record, dict)
            or isinstance(record.get("batchIndex"), bool)
            or not isinstance(record.get("batchIndex"), int)
            or not isinstance(record.get("evidenceNonce"), str)
            for record in supplied
        )
        or sorted(
            supplied,
            key=lambda record: (record["batchIndex"], record["evidenceNonce"]),
        )
        != audit_records
    ):
        raise ValueError("workflow result is not bound to the Git inspection audit")
    supplied_specs = result.get("specEvidence")
    if (
        not isinstance(supplied_specs, list)
        or any(
            not isinstance(record, dict)
            or not isinstance(record.get("evidenceNonce"), str)
            for record in supplied_specs
        )
        or sorted(supplied_specs, key=lambda record: record["evidenceNonce"])
        != spec_records
    ):
        raise ValueError("workflow result is not bound to the Git specification audit")


def _review_scope_active(unit_name: str) -> bool:
    control_environment = {
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PATH": "/usr/bin:/bin",
        "TZ": "UTC",
    }
    completed = subprocess.run(
        (
            os.fspath(_SYSTEMCTL),
            "is-active",
            "--quiet",
            f"{unit_name}.scope",
        ),
        env=control_environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=10,
        check=False,
    )
    if completed.returncode == 0:
        return True
    if completed.returncode in {3, 4}:
        return False
    raise RuntimeError("failed to inspect the Claude review cgroup")


def _kill_review_scope(unit_name: str) -> None:
    if not _review_scope_active(unit_name):
        return
    control_environment = {
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PATH": "/usr/bin:/bin",
        "TZ": "UTC",
    }
    killed = subprocess.run(
        (
            os.fspath(_SYSTEMCTL),
            "kill",
            "--kill-whom=all",
            "--signal=SIGKILL",
            f"{unit_name}.scope",
        ),
        env=control_environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=10,
        check=False,
    )
    if killed.returncode != 0:
        # systemd may reap the transient scope between the initial status
        # check and the kill request. Treat that race as successful cleanup,
        # but retain fail-closed behavior while the scope is still active.
        if not _review_scope_active(unit_name):
            return
        raise RuntimeError("failed to kill the Claude review cgroup")


def _kill_review_cgroup_direct(unit_name: str) -> None:
    """Kill the review cgroup through the kernel when systemctl is unavailable."""
    if not _REVIEW_UNIT_RE.fullmatch(unit_name):
        raise RuntimeError("invalid Claude review cgroup name")
    scope = _CGROUP_SYSTEM_SLICE / f"{unit_name}.scope"
    try:
        metadata = scope.lstat()
    except FileNotFoundError:
        return
    if scope.is_symlink() or not stat.S_ISDIR(metadata.st_mode):
        raise RuntimeError("Claude review cgroup path is unsafe")
    kill_file = scope / "cgroup.kill"
    try:
        fd = os.open(kill_file, os.O_WRONLY | os.O_CLOEXEC)
        try:
            os.write(fd, b"1\n")
        finally:
            os.close(fd)
    except OSError as exc:
        raise RuntimeError("failed to kill the Claude review cgroup directly") from exc


def _run_claude_process(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: int,
) -> subprocess.CompletedProcess[str]:
    """Run Claude in a transient cgroup and remove descendants on every exit."""
    _trusted_regular_file(_SYSTEMD_RUN, label="systemd-run", executable=True)
    _trusted_regular_file(_SYSTEMCTL, label="systemctl", executable=True)
    _trusted_regular_file(_PRLIMIT, label="prlimit", executable=True)
    unit_name = f"opencomputer-review-{os.getpid()}-{secrets.token_hex(8)}"
    supervised_command = [
        os.fspath(_SYSTEMD_RUN),
        "--quiet",
        "--scope",
        "--collect",
        f"--unit={unit_name}",
        "--property=KillMode=control-group",
        f"--property=MemoryMax={_REVIEW_MEMORY_MAX_BYTES}",
        f"--property=TasksMax={_REVIEW_TASKS_MAX}",
        "--",
        os.fspath(_PRLIMIT),
        f"--fsize={_MAX_CLAUDE_STREAM_BYTES + 1}",
        "--",
        *command,
    ]
    with tempfile.TemporaryFile() as stdout_file, tempfile.TemporaryFile() as stderr_file:
        process = subprocess.Popen(
            supervised_command,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=stdout_file,
            stderr=stderr_file,
            text=True,
            start_new_session=True,
        )
        process_error: BaseException | None = None
        captured_stdout: str | bytes | None = None
        captured_stderr: str | bytes | None = None
        try:
            captured_stdout, captured_stderr = process.communicate(timeout=timeout)
        except BaseException as exc:
            process_error = exc
        cleanup_error: BaseException | None = None
        try:
            _kill_review_scope(unit_name)
        except BaseException as exc:
            cleanup_error = exc
            try:
                _kill_review_cgroup_direct(unit_name)
            except BaseException as direct_exc:
                cleanup_error = direct_exc
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)  # windows-footgun: ok -- Linux-only systemd fallback
            except ProcessLookupError:
                pass
            except BaseException as exc:
                if cleanup_error is None:
                    cleanup_error = exc
        try:
            if process.poll() is None:
                try:
                    captured_stdout, captured_stderr = process.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)  # windows-footgun: ok -- Linux-only systemd fallback
                    captured_stdout, captured_stderr = process.communicate(timeout=10)
        except BaseException as exc:
            if cleanup_error is None:
                cleanup_error = exc

        capture_error: BaseException | None = None
        stdout = ""
        stderr = ""
        try:
            captures: list[str] = []
            for handle, captured, label in (
                (stdout_file, captured_stdout, "Claude stdout"),
                (stderr_file, captured_stderr, "Claude stderr"),
            ):
                if captured is None:
                    handle.seek(0)
                    data = handle.read(_MAX_CLAUDE_STREAM_BYTES + 1)
                elif isinstance(captured, str):
                    data = captured.encode("utf-8")
                else:
                    data = captured
                if len(data) > _MAX_CLAUDE_STREAM_BYTES:
                    raise ValueError(f"{label} exceeds the bounded size limit")
                captures.append(data.decode("utf-8", errors="replace"))
            stdout, stderr = captures
        except BaseException as exc:
            capture_error = exc

        if cleanup_error is not None and isinstance(process_error, _ReviewTermination):
            raise process_error from cleanup_error
        if capture_error is not None and isinstance(process_error, _ReviewTermination):
            raise process_error from capture_error
        if cleanup_error is not None:
            raise RuntimeError("failed to clean up the Claude review cgroup") from (
                process_error or cleanup_error
            )
        if capture_error is not None:
            raise capture_error
        if isinstance(process_error, subprocess.TimeoutExpired):
            raise subprocess.TimeoutExpired(
                command,
                timeout,
                output=stdout or process_error.output,
                stderr=stderr or process_error.stderr,
            ) from process_error
        if process_error is not None:
            raise process_error
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def parse_workflow_result(stdout: str) -> dict[str, Any]:
    try:
        envelope = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise ValueError("Claude workflow output was not JSON") from exc
    value: Any = envelope
    if isinstance(envelope, dict) and "result" in envelope:
        value = envelope["result"]
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError("Claude workflow result was not structured JSON") from exc
    if not isinstance(value, dict):
        raise ValueError("Claude workflow result was not an object")
    return value


def parse_workflow_trace(
    stdout: str,
    *,
    rendered_path: Path,
    rendered_workflow: str,
    expected_cwd: Path,
    minimum_agents: int,
    expected_model: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError("Claude stream contained a non-JSON event") from exc
        if not isinstance(event, dict):
            raise ValueError("Claude stream contained a non-object event")
        events.append(event)

    init_events = [
        event
        for event in events
        if event.get("type") == "system" and event.get("subtype") == "init"
    ]
    if len(init_events) != 1:
        raise ValueError("Claude stream omitted its unique initialization event")
    init = init_events[0]
    if set(init.get("tools") or []) != _CLAUDE_TOOLS:
        raise ValueError("Claude initialized with an unexpected tool surface")
    mcp_servers = init.get("mcp_servers")
    if not isinstance(mcp_servers, list) or len(mcp_servers) != 1:
        raise ValueError("Claude initialization omitted its unique review MCP server")
    mcp_server = mcp_servers[0]
    if (
        not isinstance(mcp_server, dict)
        or mcp_server.get("name") != _REVIEW_GIT_MCP_SERVER
        or mcp_server.get("status") != "connected"
    ):
        raise ValueError("Claude review MCP server was not connected")
    if any(init.get(key) for key in ("slash_commands", "skills", "plugins")):
        raise ValueError("Claude initialized with unexpected customizations")
    # Bind the model Claude actually initialized with. The receipt attests that
    # the review ran on the requested model; a stream reporting a different
    # model (e.g. a cheaper fallback) must not be able to mint that receipt.
    observed_model = init.get("model")
    if observed_model is not None and not isinstance(observed_model, str):
        raise ValueError("Claude initialization reported a non-string model")
    # Fail closed: when a specific model was requested, the trace MUST prove it
    # actually initialized on that exact model. A missing key, ``null``, or ``""``
    # model field is treated identically to a mismatch -- an UNPROVEN model must
    # never mint the receipt, which would otherwise attest the requested model on
    # faith the stream never established.
    if expected_model is not None and not (
        isinstance(observed_model, str)
        and observed_model
        and observed_model == expected_model
    ):
        raise ValueError("Claude initialized with a model other than the requested one")
    try:
        actual_cwd = Path(str(init.get("cwd", ""))).resolve()
    except OSError as exc:
        raise ValueError("Claude initialization cwd was invalid") from exc
    if actual_cwd != expected_cwd.resolve():
        raise ValueError("Claude ran outside the operator-owned review directory")

    top_level_tool_uses: list[dict[str, Any]] = []
    for event in events:
        if event.get("type") != "assistant":
            continue
        message = event.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("content"), list):
            continue
        for item in message["content"]:
            if isinstance(item, dict) and item.get("type") == "tool_use":
                top_level_tool_uses.append(item)
    if len(top_level_tool_uses) != 1 or top_level_tool_uses[0].get("name") != "Workflow":
        raise ValueError("Claude stream must contain exactly one top-level tool call: Workflow")
    workflow_use = top_level_tool_uses[0]
    tool_use_id = str(workflow_use.get("id", ""))
    if not tool_use_id:
        raise ValueError("Workflow tool trace omitted its tool id")
    tool_input = workflow_use.get("input")
    script_path = tool_input.get("scriptPath") if isinstance(tool_input, dict) else None
    if not isinstance(script_path, str) or Path(script_path) != rendered_path:
        raise ValueError("Workflow tool trace did not use the rendered workflow path")

    starts = [
        event
        for event in events
        if event.get("type") == "system"
        and event.get("subtype") == "task_started"
        and event.get("tool_use_id") == tool_use_id
    ]
    if len(starts) != 1 or starts[0].get("prompt") != rendered_workflow:
        raise ValueError("Workflow task trace did not bind the exact rendered workflow")

    notifications = [
        event
        for event in events
        if event.get("type") == "system"
        and event.get("subtype") == "task_notification"
        and event.get("tool_use_id") == tool_use_id
    ]
    if len(notifications) != 1 or notifications[0].get("status") != "completed":
        raise ValueError("Workflow tool trace did not complete successfully")
    output_path = Path(str(notifications[0].get("output_file", "")))
    if not output_path.is_absolute() or output_path.is_symlink() or not output_path.is_file():
        raise ValueError("Workflow output artifact is missing or unsafe")
    output_stat = output_path.stat()
    if output_stat.st_uid != _current_euid() or output_stat.st_mode & 0o022:
        raise ValueError("Workflow output artifact ownership or mode is unsafe")
    try:
        output_bytes = _read_owner_file_bounded(
            output_path,
            max_bytes=_MAX_WORKFLOW_ARTIFACT_BYTES,
            label="Workflow output artifact",
        )
        output = json.loads(output_bytes)
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("Workflow output artifact was unreadable") from exc
    if not isinstance(output, dict) or not isinstance(output.get("result"), dict):
        raise ValueError("Workflow output artifact omitted its structured result")
    agent_count = output.get("agentCount")
    if not isinstance(agent_count, int) or agent_count < minimum_agents:
        raise ValueError("Workflow output did not prove the required dynamic agent fan-out")
    if not isinstance(output.get("workflowProgress"), list) or not output["workflowProgress"]:
        raise ValueError("Workflow output omitted phase progress")

    final_events = [event for event in events if event.get("type") == "result"]
    if (
        len(final_events) != 1
        or final_events[0].get("subtype") != "success"
        or final_events[0].get("is_error") is not False
    ):
        raise ValueError("Claude stream did not finish successfully")
    trace = {
        "agent_count": agent_count,
        "event_count": len(events),
        "stream_sha256": hashlib.sha256(stdout.encode("utf-8")).hexdigest(),
        "workflow_output_sha256": hashlib.sha256(output_bytes).hexdigest(),
        "tool_use_id": tool_use_id,
        "claude_code_version": init.get("claude_code_version"),
        "observed_model": observed_model if isinstance(observed_model, str) else None,
    }
    return output["result"], trace


def _claude_failure_detail(completed: subprocess.CompletedProcess[str]) -> str:
    raw = completed.stderr.strip() or completed.stdout.strip()
    if not raw:
        return "no diagnostic output"
    redacted_raw = redact_evaluation_text(raw)
    if len(redacted_raw) <= 16384:
        bounded = redacted_raw
    else:
        marker = "\n...[diagnostic stream truncated]...\n"
        bounded = (
            redacted_raw[:4096]
            + marker
            + redacted_raw[-(16384 - 4096 - len(marker)) :]
        )
    try:
        payload = json.loads(bounded)
    except json.JSONDecodeError:
        detail = bounded
    else:
        if isinstance(payload, dict):
            detail = json.dumps(
                {
                    key: payload[key]
                    for key in (
                        "subtype",
                        "api_error_status",
                        "result",
                        "errors",
                        "terminal_reason",
                    )
                    if key in payload
                },
                sort_keys=True,
            )
        else:
            detail = bounded
    redacted = redact_evaluation_text(detail)
    if len(redacted) <= 4096:
        return redacted
    marker = "\n...[diagnostic detail truncated]...\n"
    return redacted[:1024] + marker + redacted[-(4096 - 1024 - len(marker)) :]


def validate_workflow_result(result: dict[str, Any], manifest: dict[str, Any]) -> None:
    if result.get("candidateManifestSha256") != manifest["manifestSha256"]:
        raise ValueError("workflow result is not bound to the deterministic candidate manifest")
    if result.get("verdict") not in {"PASS", "REVISE", "REJECT", "BLOCKED"}:
        raise ValueError("workflow returned an unknown verdict")
    if not isinstance(result.get("verifiedFindings"), list) or not isinstance(
        result.get("unverified"), list
    ):
        raise ValueError("workflow result omitted verification accounting")
    if result["verdict"] == "PASS" and (result["verifiedFindings"] or result["unverified"]):
        raise ValueError("workflow PASS contains findings or unverified claims")


def _write_receipt(receipt: Any, destination: Path) -> str:
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(destination.parent, 0o700)
    data = _canonical_json(asdict(receipt)) + b"\n"
    temp = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, destination)
        os.chmod(destination, 0o600)
    finally:
        temp.unlink(missing_ok=True)
    return hashlib.sha256(data).hexdigest()


_WORKFLOW_BUDGETS = {"review": 8.0, "security": 10.0}
_MAX_WORKFLOW_TIMEOUT = 600


def _validated_workflow_limits(
    kind: str, requested_budget: float | None, requested_timeout: int
) -> tuple[float, int]:
    budget_limit = _WORKFLOW_BUDGETS[kind]
    budget = budget_limit if requested_budget is None else requested_budget
    if not 0 < budget <= budget_limit:
        raise ValueError(
            f"{kind} workflow budget must be between 0 and {budget_limit:g} USD"
        )
    if not 0 < requested_timeout <= _MAX_WORKFLOW_TIMEOUT:
        raise ValueError(
            f"{kind} workflow timeout must be between 1 and {_MAX_WORKFLOW_TIMEOUT} seconds"
        )
    return budget, requested_timeout


def _independent_control_plane_commit(
    runtime: ReviewRuntime,
    *,
    candidate_repo: Path,
    candidate_head: str,
) -> str:
    """Bind receipts to an operator-approved strict ancestor of the candidate."""
    result = _git(
        runtime.operator_root,
        "rev-parse",
        "HEAD",
        check=False,
        executable=runtime.git_executable,
    )
    if result.returncode != 0:
        raise ValueError("review control plane commit could not be verified")
    control_plane_commit = result.stdout.decode("ascii", errors="strict").strip()
    if not _SHA_RE.fullmatch(control_plane_commit):
        raise ValueError("review control plane commit is invalid")
    if control_plane_commit != runtime.approved_control_plane_commit:
        raise ValueError("review control plane is not the operator-approved commit")
    ancestry = _git(
        candidate_repo,
        "merge-base",
        "--is-ancestor",
        control_plane_commit,
        candidate_head,
        check=False,
        executable=runtime.git_executable,
    )
    if ancestry.returncode != 0 or control_plane_commit == candidate_head:
        raise ValueError(
            "review control plane must be an approved strict ancestor of the candidate"
        )
    try:
        status, _ = _git_stdout_bounded(
            runtime.operator_root,
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            executable=runtime.git_executable,
            max_bytes=_MAX_STATUS_BYTES,
            retain=True,
            limit_label="review control plane status",
        )
    except ValueError as exc:
        raise ValueError("review control plane worktree is not exact") from exc
    if status:
        raise ValueError("review control plane worktree is not exact")
    for relative in _CONTROL_PLANE_PATHS:
        tree_entry = _git(
            runtime.operator_root,
            "--literal-pathspecs",
            "ls-tree",
            "-z",
            "--full-tree",
            control_plane_commit,
            "--",
            relative,
            check=False,
            executable=runtime.git_executable,
        )
        entries = [entry for entry in tree_entry.stdout.split(b"\0") if entry]
        if tree_entry.returncode != 0 or len(entries) != 1 or b"\t" not in entries[0]:
            raise ValueError("review control plane path is not bound to its commit")
        metadata, raw_path = entries[0].split(b"\t", 1)
        parts = metadata.decode("ascii", errors="strict").split()
        if (
            len(parts) != 3
            or parts[0] not in {"100644", "100755"}
            or parts[1] != "blob"
            or not _SHA_RE.fullmatch(parts[2])
            or raw_path.decode("utf-8", errors="strict") != relative
        ):
            raise ValueError("review control plane path is not a regular committed blob")
        worktree_path = runtime.operator_root / relative
        if worktree_path.is_symlink() or not worktree_path.is_file():
            raise ValueError("review control plane path is unsafe")
        worktree_blob = _git(
            runtime.operator_root,
            "hash-object",
            "--no-filters",
            "--",
            relative,
            check=False,
            executable=runtime.git_executable,
        ).stdout.decode("ascii", errors="strict").strip()
        if worktree_blob != parts[2]:
            raise ValueError("review control plane bytes do not match the committed blob")
    return control_plane_commit


def _read_committed_control_plane_file(
    runtime: ReviewRuntime,
    *,
    control_plane_commit: str,
    relative: str,
) -> bytes:
    """Read once, then prove those exact in-memory bytes match the commit."""
    tree_entry = _git(
        runtime.operator_root,
        "--literal-pathspecs",
        "ls-tree",
        "-z",
        "--full-tree",
        control_plane_commit,
        "--",
        relative,
        executable=runtime.git_executable,
    ).stdout
    entries = [entry for entry in tree_entry.split(b"\0") if entry]
    if len(entries) != 1 or b"\t" not in entries[0]:
        raise ValueError("review control plane file is not bound to its commit")
    metadata, raw_path = entries[0].split(b"\t", 1)
    parts = metadata.decode("ascii", errors="strict").split()
    if (
        len(parts) != 3
        or parts[0] not in {"100644", "100755"}
        or parts[1] != "blob"
        or not _SHA_RE.fullmatch(parts[2])
        or raw_path.decode("utf-8", errors="strict") != relative
    ):
        raise ValueError("review control plane file is not a regular committed blob")
    source = runtime.operator_root / relative
    if source.is_symlink() or not source.is_file():
        raise ValueError("review control plane file is unsafe")
    payload = source.read_bytes()
    actual = _git(
        runtime.operator_root,
        "hash-object",
        "--stdin",
        executable=runtime.git_executable,
        input_bytes=payload,
    ).stdout.decode("ascii", errors="strict").strip()
    if actual != parts[2]:
        raise ValueError("review control plane file changed after commit validation")
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--spec", type=Path, default=Path("SPEC.md"))
    parser.add_argument("--expected-spec-sha256", required=True)
    parser.add_argument("--kind", choices=("review", "security"), required=True)
    parser.add_argument("--model", default="claude-opus-4-8")
    parser.add_argument("--max-budget-usd", type=float, default=None)
    parser.add_argument("--timeout", type=int, default=600)
    args = parser.parse_args()

    try:
        runtime = _load_operator_runtime()
        repo = args.repo.resolve()
        manifest = build_manifest(
            repo=repo,
            repository=args.repository,
            base=args.base,
            head=args.head,
            spec=args.spec,
            git_executable=runtime.git_executable,
        )
        spec_bytes = _load_bound_spec(
            repo,
            manifest,
            git_executable=runtime.git_executable,
        )
        _validate_expected_spec_digest(manifest, args.expected_spec_sha256)
        control_plane_commit = _independent_control_plane_commit(
            runtime,
            candidate_repo=repo,
            candidate_head=manifest["head"],
        )
        budget, workflow_timeout = _validated_workflow_limits(
            args.kind, args.max_budget_usd, args.timeout
        )
        attestation_key = os.environ.get("OC_REVIEW_ATTESTATION_KEY")
        if not attestation_key:
            raise ValueError("OC_REVIEW_ATTESTATION_KEY is required")

        workflow_bytes = _read_committed_control_plane_file(
            runtime,
            control_plane_commit=control_plane_commit,
            relative=(
                "profile_templates/engineering/skills/eng-review/workflows/"
                "engineering-review.js"
            ),
        )
        workflow_sha256 = hashlib.sha256(workflow_bytes).hexdigest()
        with tempfile.TemporaryDirectory(prefix="oc-review-workflow-") as directory:
            review_directory = Path(directory)
            reviewer_git = review_directory / "review-git"
            reviewer_mcp_server = review_directory / "review-git-mcp.py"
            inspection_audit = review_directory / "inspection-audit.jsonl"
            spec_audit = review_directory / "spec-audit.jsonl"
            spec_file = review_directory / "bound-spec.md"
            spec_file.write_bytes(spec_bytes)
            spec_file.chmod(0o400)
            evidence_seed = secrets.token_hex(32)
            candidate_repo = review_directory / (
                f"candidate-{os.path.basename(directory).rsplit('-', 1)[-1]}"
            )
            primary_error: BaseException | None = None
            try:
                # The reviewer must never see the mutable operator checkout.
                # Materialize the exact candidate tree from trusted Git objects
                # into an isolated, owner-only worktree and point the narrow Git
                # MCP facade and workflow manifest at it. See
                # _materialize_candidate for why this closes the ignored-file
                # review-influence hole.
                _materialize_candidate(
                    repo,
                    manifest["base"],
                    manifest["head"],
                    candidate_repo,
                    git_executable=runtime.git_executable,
                )
                if not _SAFE_EXECUTABLE_RE.fullmatch(os.fspath(candidate_repo)):
                    raise ValueError(
                        "review candidate path is unsafe for the command policy"
                    )
                _write_reviewer_git_wrapper(
                    reviewer_git,
                    repo=candidate_repo,
                    git_executable=runtime.git_executable,
                    base=manifest["base"],
                    head=manifest["head"],
                    material_files=manifest["materialFiles"],
                    spec_path=manifest["spec"],
                    spec_file=spec_file,
                    spec_sha256=manifest["specSha256"],
                )
                _write_reviewer_mcp_server(
                    reviewer_mcp_server,
                    reviewer_git=reviewer_git,
                    repo=candidate_repo,
                    material_files=manifest["materialFiles"],
                    audit_log=inspection_audit,
                    spec_path=manifest["spec"],
                    spec_sha256=manifest["specSha256"],
                    spec_audit_log=spec_audit,
                    evidence_seed=evidence_seed,
                )
                # ``worktree`` is a post-digest field, so repointing it to the
                # isolated checkout binds the reviewer to Git-derived bytes
                # without changing manifestSha256 or any receipt identity. The
                # canonical ``manifest`` (operator worktree) is left untouched so
                # the post-run drift re-check and the receipt stay byte-stable.
                render_manifest = {**manifest, "worktree": str(candidate_repo)}
                rendered = render_workflow(
                    workflow_bytes.decode("utf-8"),
                    render_manifest,
                    git_tools=", ".join(sorted(_REVIEW_GIT_MCP_TOOLS)),
                )
                rendered_path = review_directory / "engineering-review.js"
                rendered_path.write_text(rendered, encoding="utf-8")
                rendered_path.chmod(0o600)
                prompt = (
                    "ultracode: Use the Workflow tool to run the already-rendered workflow at "
                    f"{rendered_path}. Do not create or substitute another workflow. Return only its "
                    "structured result. The repository is read-only."
                )
                command = _build_claude_command(
                    runtime,
                    prompt=prompt,
                    model=args.model,
                    reviewer_mcp_server=reviewer_mcp_server,
                    budget=budget,
                )
                (review_directory / "mcp-home").mkdir(mode=0o700)
                child_env = _reviewer_child_environment(
                    runtime,
                    review_directory / "home",
                )
                completed = _run_claude_process(
                    command,
                    cwd=rendered_path.parent,
                    env=child_env,
                    timeout=workflow_timeout,
                )
                if completed.returncode != 0:
                    raise ValueError(
                        f"Claude workflow failed with exit {completed.returncode}: "
                        f"{_claude_failure_detail(completed)}"
                    )
                result, workflow_trace = parse_workflow_trace(
                    completed.stdout,
                    rendered_path=rendered_path,
                    rendered_workflow=rendered,
                    expected_cwd=rendered_path.parent,
                    minimum_agents=math.ceil(manifest["totalChangedFiles"] / _FILE_BATCH_SIZE) + 1,
                    expected_model=args.model,
                )
                inspection_records = _load_inspection_audit(
                    inspection_audit,
                    material_files=manifest["materialFiles"],
                )
                spec_record = _load_spec_audit(
                    spec_audit,
                    spec_path=manifest["spec"],
                    spec_sha256=manifest["specSha256"],
                )
                _validate_inspection_evidence(
                    result,
                    inspection_records,
                    spec_record,
                )
                workflow_trace["inspection_audit_sha256"] = hashlib.sha256(
                    _read_owner_file_bounded(
                        inspection_audit,
                        max_bytes=_MAX_AUDIT_BYTES,
                        label="review Git inspection audit",
                    )
                ).hexdigest()
                workflow_trace["spec_audit_sha256"] = hashlib.sha256(
                    _read_owner_file_bounded(
                        spec_audit,
                        max_bytes=_MAX_AUDIT_BYTES,
                        label="review Git specification audit",
                    )
                ).hexdigest()
            except BaseException as exc:
                primary_error = exc
                raise
            finally:
                _remove_candidate_preserving_termination(
                    repo,
                    candidate_repo,
                    primary_error=primary_error,
                    git_executable=runtime.git_executable,
                )
        validate_workflow_result(result, manifest)
        if build_manifest(
            repo=repo,
            repository=args.repository,
            base=manifest["base"],
            head=manifest["head"],
            spec=args.spec,
            git_executable=runtime.git_executable,
        ) != manifest:
            raise ValueError("candidate changed while the workflow was running")
        if result["verdict"] != "PASS":
            print(json.dumps(result, sort_keys=True))
            return 1

        receipt = build_review_receipt(
            kind=args.kind,
            candidate_code_digest=manifest["candidateCodeDigest"],
            context=ReviewContext(
                repository=manifest["repository"],
                spec_path=manifest["spec"],
                spec_sha256=manifest["specSha256"],
                candidate_manifest_sha256=manifest["manifestSha256"],
                workflow_sha256=workflow_sha256,
                model=args.model,
                evaluation_suite=_EVALUATION_SUITE,
            ),
            checks=[
                {
                    "name": "deterministic-candidate-manifest",
                    "passed": True,
                    "evidence": manifest["manifestSha256"],
                },
                {
                    "name": "dynamic-workflow-pass",
                    "passed": True,
                    "evidence": workflow_trace["workflow_output_sha256"],
                },
                {
                    "name": "independent-control-plane",
                    "passed": True,
                    "evidence": control_plane_commit,
                },
                {
                    "name": "claude-initialization-model",
                    "passed": True,
                    "evidence": workflow_trace.get("observed_model") or args.model,
                },
            ],
            details={
                "control_plane_commit": control_plane_commit,
                "manifest": manifest,
                "workflow_result": result,
                "workflow_trace": workflow_trace,
            },
            attestation_key=attestation_key,
        )
        receipt_path = (
            runtime.profile_home
            / "review-receipts"
            / f"{manifest['manifestSha256']}-{args.kind}.json"
        )
        receipt_sha = _write_receipt(receipt, receipt_path)
        print(
            json.dumps(
                {
                    "verdict": "PASS",
                    "candidate_manifest_sha256": manifest["manifestSha256"],
                    "control_plane_commit": control_plane_commit,
                    "evaluation_suite": _EVALUATION_SUITE,
                    "model": args.model,
                    "receipt_path": str(receipt_path),
                    "receipt_sha256": receipt_sha,
                    "spec_path": manifest["spec"],
                    "spec_sha256": manifest["specSha256"],
                    "workflow_sha256": workflow_sha256,
                },
                sort_keys=True,
            )
        )
        return 0
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(
            json.dumps({"verdict": "BLOCKED", "error": redact_evaluation_text(str(exc))}),
            file=sys.stderr,
        )
        return 2


def _run_main_with_signal_cleanup() -> int:
    previous = signal.signal(signal.SIGTERM, _raise_review_termination)
    try:
        return main()
    except _ReviewTermination as exc:
        signal.signal(exc.signum, signal.SIG_DFL)
        os.kill(os.getpid(), exc.signum)
        return 128 + exc.signum
    finally:
        if signal.getsignal(signal.SIGTERM) is _raise_review_termination:
            signal.signal(signal.SIGTERM, previous)


if __name__ == "__main__":
    raise SystemExit(_run_main_with_signal_cleanup())
