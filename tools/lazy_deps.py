"""
Lazy dependency installer for opt-in OpenComputer backends.

Many OpenComputer features (Mistral TTS, ElevenLabs TTS, Honcho memory, Bedrock,
Slack, Matrix, etc.) require Python packages that not every user needs. The
historical approach was to bundle them all under ``pyproject.toml`` extras
(``hermes-agent[all]``) and install them eagerly at setup time. That has
two problems:

1. **Fragility.** When one extra's transitive dependency becomes
   unavailable on PyPI (quarantined for malware, yanked, broken upload),
   the *entire* ``[all]`` resolve fails and fresh installs silently fall
   back to a stripped tier — losing 10+ unrelated extras at once.

2. **Bloat.** A user who only ever talks to one provider pulls hundreds
   of packages they will never import.

The lazy-install pattern fixes both. Backends call :func:`ensure` at the
top of their first-import path. If the deps are missing, ``ensure`` checks
the ``security.allow_lazy_installs`` config flag (default true) and runs
a venv-scoped pip install. If the user has explicitly disabled lazy
installs, ``ensure`` raises :class:`FeatureUnavailable` with a clear
remediation hint pointing at ``oc tools`` or the manual pip command.

Security model:

* **Venv-scoped by default.** Installs target ``sys.executable`` in the
  active venv. We never touch the system Python.
* **Durable-target mode (immutable images).** When the deployment seals the
  agent's own venv (the Docker image sets ``HERMES_DISABLE_LAZY_INSTALLS=1``
  and makes ``/opt/hermes`` read-only), setting
  ``HERMES_LAZY_INSTALL_TARGET`` redirects lazy installs to a writable
  directory on the durable data volume (e.g. ``/opt/data/lazy-packages``).
  A fully installed generation beneath that directory is **appended to the
  end of ``sys.path``** — never prepended, never exported via ``PYTHONPATH`` —
  so the agent's own
  site-packages wins every name collision. A package installed this way can
  only ADD new importable modules; it can never shadow, downgrade, or break
  a module the core already ships. The worst a bad/incompatible backend
  package can do is fail to import and report itself unavailable — the agent
  core stays healthy. This is the structural guarantee that a lazily
  installed package cannot brick Hermes, which is what made it safe to seal
  the venv in the first place. Compiled-wheel safety across image rebuilds
  is handled by an ABI/Python-version stamp on the target subdir (see
  :func:`_ensure_target_ready`).
* **PyPI by package name only.** Specs may be ``"package>=1.0,<2"`` etc.
  We do NOT support ``--index-url`` overrides, ``git+https://``, file:
  paths, or any other input that could be hijacked by a malicious config.
* **Allowlist.** Only specs that appear in :data:`LAZY_DEPS` can be
  installed via this path. A typo in feature name doesn't get the user
  install-anything semantics.
* **Opt-out.** Setting ``security.allow_lazy_installs: false`` in
  ``config.yaml`` disables runtime installs in BOTH modes. Users in
  restricted networks or strict security postures can pin themselves to
  whatever was installed at setup time.
* **Offline detection.** If the install fails (offline, mirror down,
  PyPI 404 / quarantine), we surface the failure as
  :class:`FeatureUnavailable` with the actual pip stderr — no silent
  retries, no caching of bad state.

Adding a new backend:

1. Add an entry to :data:`LAZY_DEPS` with the package specs.
2. At the top of the backend module's import path, call
   ``ensure("feature.name")`` inside a try/except that converts
   :class:`FeatureUnavailable` to a useful runtime error.
"""

from __future__ import annotations

import errno
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import sysconfig
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterator, Optional

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None

try:
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover - POSIX
    _msvcrt = None

logger = logging.getLogger(__name__)


# =============================================================================
# Allowlist of lazy-installable backends.
#
# Keys are dot-separated feature names ("namespace.backend"). Values are
# tuples of pip-installable specs that match the corresponding extra in
# pyproject.toml. The framework enforces that only specs from this map
# can flow into the pip install command.
# =============================================================================


LAZY_DEPS: dict[str, tuple[str, ...]] = {
    # ─── Inference providers ───────────────────────────────────────────────
    # Native Anthropic SDK — needed when provider=anthropic (not via
    # OpenRouter / aggregators which use the openai SDK).
    "provider.anthropic": ("anthropic==0.87.0",),  # CVE-2026-34450, CVE-2026-34452
    # AWS Bedrock provider
    "provider.bedrock": ("boto3==1.42.89",),
    # Google Vertex AI provider — OAuth2 token minting for the Gemini
    # OpenAI-compatible endpoint. Only loaded when provider=vertex is selected;
    # google-auth is NOT in [all] so plain installs don't carry it.
    "provider.vertex": ("google-auth==2.55.1",),
    # Microsoft Foundry — Entra ID auth (managed identity, workload identity,
    # service principal, az login, VS Code, azd, PowerShell). Only loaded
    # when model.auth_mode=entra_id is selected; key-based azure-foundry
    # users never pay this import.
    "provider.azure_identity": ("azure-identity==1.25.3",),

    # ─── Web search backends ───────────────────────────────────────────────
    "search.exa": ("exa-py==2.10.2",),
    "search.firecrawl": ("firecrawl-py==4.17.0",),
    "search.parallel": ("parallel-web==0.4.2",),

    # ─── TTS providers ─────────────────────────────────────────────────────
    # Pinned to exact versions to match pyproject.toml's no-ranges policy
    # (see comment at top of [project.dependencies]). When bumping, update
    # both this map AND the corresponding extra in pyproject.toml.
    #
    # mistralai pin tracks the `mistral` extra in pyproject.toml. PyPI
    # quarantined the project 2026-05-12 (malicious 2.4.6, Mini Shai-Hulud);
    # 2.4.6 was removed and clean releases resumed (2.4.7, 2.4.8). Voxtral
    # STT + TTS share the same SDK.
    "tts.mistral": ("mistralai==2.4.8",),
    "tts.edge": ("edge-tts==7.2.7",),
    "tts.elevenlabs": ("elevenlabs==1.59.0",),

    # ─── Speech-to-text providers ──────────────────────────────────────────
    "stt.mistral": ("mistralai==2.4.8",),
    "stt.faster_whisper": (
        "faster-whisper==1.2.1",
        "sounddevice==0.5.5",
        "numpy==2.4.3",
    ),

    # ─── Image generation backends ─────────────────────────────────────────
    "image.fal": ("fal-client==0.13.1",),

    # ─── Memory providers ──────────────────────────────────────────────────
    "memory.honcho": ("honcho-ai==2.0.1",),
    "memory.hindsight": ("hindsight-client==0.6.1",),
    # supermemory + mem0 are opt-in cloud memory providers with their own
    # SDKs. On the published Docker image the agent venv is sealed
    # (HERMES_DISABLE_LAZY_INSTALLS=1) and lazy installs are redirected to the
    # durable target — so, like honcho/hindsight, these MUST go through
    # ensure() to be installable there. Without an allowlist entry + an
    # ensure() call at the import site, the SDK never installs on a hosted
    # instance and the provider silently reports itself unavailable.
    "memory.supermemory": ("supermemory==3.50.0",),
    "memory.mem0": ("mem0ai==2.0.10",),

    # ─── Observability backends ────────────────────────────────────────────
    "observability.langfuse": ("langfuse==4.9.1",),

    # ─── Messaging platforms (lazy-installable on demand) ──────────────────
    "platform.telegram": ("python-telegram-bot[webhooks]==22.6",),
    # brotlicffi gives aiohttp a working 2-arg Decompressor.process() for
    # Discord CDN's Brotli-encoded attachments. Without it, aiohttp falls
    # back to google's `Brotli` package (1-arg API), and any .txt/.md/.doc
    # uploaded to the Discord gateway fails to decode at att.read() with
    # "Can not decode content-encoding: br" — see #12511 / #15744.
    "platform.discord": (
        "discord.py[voice]==2.7.1",
        "brotlicffi==1.2.0.1",
        # discord.py pulls aiohttp transitively (>=3.7.4,<4) as its HTTP
        # backbone. Pin the patched floor here too so the lazy Discord path
        # can't keep an already-installed vulnerable aiohttp satisfying that
        # range — mirrors the messaging extra and platform.slack.
        "aiohttp==3.14.1",  # CVE-2026-34513/34518/34519/34520/34525 + 34993(RCE)/47265
    ),
    "platform.slack": (
        "slack-bolt==1.27.0",
        "slack-sdk==3.40.1",
        "aiohttp==3.14.1",  # CVE-2026-34513/34518/34519/34520/34525 + 34993(RCE)/47265
    ),
    "platform.matrix": (
        "mautrix[encryption]==0.21.0",
        "aiosqlite==0.22.1",
        "asyncpg==0.31.0",
        "aiohttp-socks==0.11.0",
        # mautrix (aiohttp>=3,<4) and aiohttp-socks (aiohttp>=3.10.0) only cap
        # aiohttp transitively, so a vulnerable already-installed aiohttp still
        # satisfies both — pin the patched floor here too, like platform.discord.
        "aiohttp==3.14.1",  # CVE-2026-34513/34518/34519/34520/34525 + 34993(RCE)/47265
    ),
    "platform.dingtalk": (
        "dingtalk-stream==0.24.3",
        "alibabacloud-dingtalk==2.2.42",
        "qrcode==7.4.2",
    ),
    "platform.feishu": (
        "lark-oapi==1.6.8",
        "qrcode==7.4.2",
    ),
    # WeCom callback-mode adapter — parses untrusted XML POST bodies. Pulls
    # defusedxml only; aiohttp/httpx are core dependencies of every messaging
    # adapter and ship via `platform.discord` / `platform.slack` / etc.
    "platform.wecom_callback": ("defusedxml==0.7.1",),
    # Microsoft Teams adapter — microsoft-teams-apps pulls a heavy tree
    # (microsoft-teams-api/cards/common, dependency-injector, msal). Lazy-
    # installed on demand like every other messaging platform; also exposed
    # as the `teams` extra in pyproject for packagers / explicit installs.
    "platform.teams": ("microsoft-teams-apps==2.0.13.4", "aiohttp==3.14.1"),  # aiohttp 3.14.1: CVE-2026-34993(RCE)/47265 + 34513/34518/34519/34520/34525

    # ─── Terminal backends ─────────────────────────────────────────────────
    "terminal.modal": ("modal==1.3.4",),
    "terminal.daytona": ("daytona==0.155.0",),
    "terminal.e2b": ("e2b>=1.2.0",),  # E2B Firecracker microVM sandboxes (cloud or self-hosted)

    # ─── Skills ────────────────────────────────────────────────────────────
    "skill.google_workspace": (
        "google-api-python-client==2.194.0",
        "google-auth-oauthlib==1.3.1",
        "google-auth-httplib2==0.3.1",
    ),
    "skill.youtube": ("youtube-transcript-api==1.2.4",),

    # ─── Tools ─────────────────────────────────────────────────────────────
    # ACP adapter (VS Code / Zed / JetBrains integration)
    "tool.acp": ("agent-client-protocol==0.9.0",),
    # Dashboard (`oc dashboard`)
    "tool.dashboard": (
        "fastapi==0.133.1",
        "uvicorn[standard]==0.41.0",
        "starlette==1.0.1",  # CVE-2026-48710 (BadHost) — keep lazy-install in sync with pyproject [web]
        "python-multipart==0.0.27",  # FastAPI UploadFile/Form for streaming uploads (NS-501)
    ),
    # Vision image-resize recovery (Pillow). Pillow is now a CORE dependency
    # (pyproject `dependencies`), so this entry is a belt-and-suspenders fallback
    # for stripped/source-build installs that somehow dropped it. The vision
    # call site uses prompt=False so it can never raise a blocking input()
    # prompt mid-session (#40490).
    "tool.vision": ("Pillow==12.2.0",),
    # Computer Use (cua-driver) — the MCP client SDK used to spawn and talk
    # to the cua-driver process over stdio. Matches the `mcp` / `computer-use`
    # extras in pyproject.toml. The one-liner installer pulls this in via
    # `[all]`; lazy-installing here covers lean / partial / broken-extra
    # installs so computer_use never dead-ends on `No module named 'mcp'`.
    "tool.computer_use": (
        "mcp==1.26.0",
        "starlette==1.0.1",  # CVE-2026-48710 — keep in sync with pyproject [computer-use]
    ),
    # HF Agent Trace Viewer upload (hermes trace upload / /upload-trace).
    "tool.trace_upload": ("huggingface-hub==1.2.3",),
}


# Conservative regex for spec validation — package name plus optional
# version range. Reject anything that looks like a URL, file path, or shell
# metacharacter.
_SAFE_SPEC = re.compile(
    r"^[A-Za-z0-9_][A-Za-z0-9_.\-]*"        # package name
    r"(?:\[[A-Za-z0-9_,\-]+\])?"            # optional [extras]
    r"(?:[<>=!~]=?[A-Za-z0-9_.\-+,*<>=!~]+)?"  # optional version specifier
    r"$"
)


class FeatureUnavailable(RuntimeError):
    """A lazily-installable feature is missing and cannot be made available.

    Either the deps were never installed and the user has disabled lazy
    installs, or the install attempt failed.
    """

    def __init__(self, feature: str, missing: tuple[str, ...], reason: str):
        self.feature = feature
        self.missing = missing
        self.reason = reason
        super().__init__(self._format())

    def _format(self) -> str:
        spec_list = " ".join(repr(s) for s in self.missing)
        return (
            f"Feature {self.feature!r} unavailable: {self.reason}. "
            f"To enable manually: uv pip install {spec_list}  "
            f"(or: pip install {spec_list})."
        )


@dataclass(frozen=True)
class _InstallResult:
    success: bool
    stdout: str
    stderr: str


# =============================================================================
# Internals
# =============================================================================


# Environment variable that redirects lazy installs away from the (sealed)
# agent venv and into a writable directory on a durable volume. Set by the
# Docker image to /opt/data/lazy-packages. This is an internal bridge var,
# not user-facing config: the user-facing knob remains
# security.allow_lazy_installs in config.yaml. When unset, lazy installs go
# into the active venv as before.
_LAZY_TARGET_ENV = "HERMES_LAZY_INSTALL_TARGET"
_LAZY_UV_ENV = "HERMES_LAZY_INSTALL_UV"

# Name of the stamp file written into the target dir recording the Python
# X.Y + ABI it was populated for. If a container rebuild bumps the
# interpreter, compiled wheels (.so) in the durable store would be ABI-
# incompatible; we detect the mismatch and wipe the store so packages get
# re-resolved against the new interpreter rather than importing a stale .so.
_TARGET_STAMP_NAME = ".python-abi"
_TARGET_STAMP_PENDING_NAME = ".python-abi.pending"
_TARGET_LOCK_NAME = ".install.lock"
_TARGET_INSTALLING_NAME = ".installing"
_TARGET_RETIRED_NAME = ".retired"
_TARGET_GENERATIONS_NAME = ".generations"
_TARGET_ACTIVE_NAME = ".active-generation"
_TARGET_ACTIVE_PENDING_NAME = ".active-generation.pending"
_GENERATION_LEASE_NAME = ".generation.lease"
_GENERATION_RE = re.compile(r"^[0-9a-f]{32}$")
_ABI_STAMP_RE = re.compile(r"^[0-9]+\.[0-9]+:[^\x00\r\n]{0,512}$")
_MAX_GENERATIONS = 3
_WINDOWS_LEASE_SLOTS = 256
_GENERATION_LEASES: dict[Path, tuple[int, int | None]] = {}


def _python_abi_tag() -> str:
    """A stable token identifying the running interpreter's ABI.

    Combines the X.Y version with the EXT_SUFFIX (which encodes the ABI
    tag and platform, e.g. ``cpython-313-x86_64-linux-gnu``). Two
    interpreters that can share compiled wheels produce the same token.
    """
    ver = f"{sys.version_info.major}.{sys.version_info.minor}"
    ext = sysconfig.get_config_var("EXT_SUFFIX") or ""
    return f"{ver}:{ext}"


def _lazy_install_target() -> Optional[Path]:
    """Return the durable install-target dir, or None for venv-scoped mode.

    Returns a path only when :data:`_LAZY_TARGET_ENV` is set to a non-empty
    value. The directory is created on demand by :func:`_ensure_target_ready`.
    """
    raw = os.environ.get(_LAZY_TARGET_ENV, "").strip()
    if not raw:
        return None
    return Path(raw)


def _lazy_uv_bin() -> Optional[str]:
    """Resolve an optional trusted uv path for durable-target installs."""
    raw = os.environ.get(_LAZY_UV_ENV, "").strip()
    if not raw:
        return shutil.which("uv")
    path = Path(raw)
    error = _validate_secure_absolute_path(path, final_kind="file")
    if error is not None:
        return None
    if not os.access(path, os.X_OK):
        return None
    return str(path)


def _configured_lazy_uv_error() -> Optional[str]:
    raw = os.environ.get(_LAZY_UV_ENV, "").strip()
    if raw and _lazy_uv_bin() is None:
        return "configured durable installer is unavailable or unsafe"
    return None


def _native_privileged_path_validation_available() -> bool:
    return os.name != "nt"


def _validate_secure_absolute_path(
    path: Path, *, final_kind: str, allow_missing_leaf: bool = False
) -> Optional[str]:
    """Reject symlinked or replaceable components in a privileged path."""
    if not path.is_absolute() or Path(os.path.abspath(path)) != path:
        return f"path must be absolute and normalized: {path}"
    if not _native_privileged_path_validation_available():
        return (
            "native Windows ACL validation is unavailable for privileged "
            f"durable paths: {path}"
        )
    effective_uid_getter = getattr(os, "geteuid", None)
    effective_uid = (
        int(effective_uid_getter()) if effective_uid_getter is not None else None
    )
    current = Path(path.anchor)
    for index, component in enumerate(path.parts[1:]):
        current /= component
        leaf = index == len(path.parts[1:]) - 1
        try:
            metadata = current.lstat()
        except FileNotFoundError:
            if allow_missing_leaf and leaf:
                return None
            return f"path is unavailable: {current}"
        except OSError as exc:
            return f"path metadata is unavailable: {current}: {exc}"
        if stat.S_ISLNK(metadata.st_mode):
            return f"path contains a symlink: {current}"
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        if reparse_flag and getattr(metadata, "st_file_attributes", 0) & reparse_flag:
            return f"path contains a reparse point: {current}"
        is_junction = getattr(current, "is_junction", None)
        if is_junction is not None:
            try:
                if is_junction():
                    return f"path contains a junction: {current}"
            except OSError as exc:
                return f"path junction metadata is unavailable: {current}: {exc}"
        if effective_uid is not None:
            if metadata.st_uid not in {0, effective_uid}:
                return f"path has an untrusted owner: {current}"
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
                return f"path is group/world writable: {current}"
        if not leaf and not stat.S_ISDIR(metadata.st_mode):
            return f"path ancestor is not a directory: {current}"
        if leaf:
            expected = stat.S_ISREG if final_kind == "file" else stat.S_ISDIR
            if not expected(metadata.st_mode):
                return f"path is not a {final_kind}: {current}"
    return None


def _has_write_permission_bit(path: Path) -> bool:
    try:
        return bool(path.stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
    except OSError:
        return True


def _nearest_existing_parent(path: Path) -> Path:
    cur = path if path.exists() else path.parent
    while not cur.exists() and cur != cur.parent:
        cur = cur.parent
    return cur


def _is_filesystem_root(path: Path) -> bool:
    return path == path.parent


def _fsync_directory(path: Path) -> None:
    """Durably publish directory-entry changes where the platform supports it."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        if os.name == "nt":
            return
        raise
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _validate_control_file(path: Path, *, label: str) -> Optional[str]:
    error = _validate_secure_absolute_path(path, final_kind="file")
    if error is not None:
        return f"{label} is unsafe: {error}"
    try:
        metadata = path.stat()
    except OSError as exc:
        return f"{label} metadata is unavailable: {exc}"
    if metadata.st_nlink != 1:
        return f"{label} must have exactly one link"
    if getattr(os, "geteuid", None) is not None and metadata.st_mode & (
        stat.S_IRWXG | stat.S_IRWXO
    ):
        return f"{label} permissions are unsafe"
    return None


def _remove_target_children(target: Path, *, preserve: set[str]) -> None:
    for child in list(target.iterdir()):
        if child.name in preserve:
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


def _publish_abi_stamp(target: Path, value: str) -> None:
    """Publish a complete ABI stamp atomically, leaving no accepted partial file."""
    stamp = target / _TARGET_STAMP_NAME
    pending = target / _TARGET_STAMP_PENDING_NAME
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(pending, flags, 0o600)
    try:
        fchmod = getattr(os, "fchmod", None)
        if fchmod is not None:
            fchmod(fd, 0o600)
        payload = value.encode("utf-8")
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short write while publishing ABI stamp")
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(pending, stamp)
    _fsync_directory(target)


def _target_sidecar(target: Path, suffix: str) -> Path:
    return target.parent / f".{target.name}{suffix}"


def _target_lock_path(target: Path) -> Path:
    return _target_sidecar(target, _TARGET_LOCK_NAME)


def _target_retired_path(target: Path) -> Path:
    return _target_sidecar(target, _TARGET_RETIRED_NAME)


def _lock_windows_byte(fd: int) -> None:
    if _msvcrt is None:  # pragma: no cover - caller guards this
        raise RuntimeError("Windows file locking is unavailable")
    while True:
        try:
            _msvcrt.locking(fd, _msvcrt.LK_NBLCK, 1)
            return
        except OSError as exc:
            if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise
            time.sleep(0.05)


@contextmanager
def _durable_target_install_lock(target: Path) -> Iterator[None]:
    """Serialize validation and package installation for one durable store."""
    if _is_filesystem_root(target):
        raise RuntimeError("filesystem roots cannot be durable install targets")
    parent_error = _validate_secure_absolute_path(
        target.parent, final_kind="directory"
    )
    if parent_error is not None:
        raise RuntimeError(f"durable install target parent is unsafe: {parent_error}")

    lock_path = _target_lock_path(target)
    if lock_path.exists() or lock_path.is_symlink():
        lock_error = _validate_secure_absolute_path(lock_path, final_kind="file")
        if lock_error is not None:
            raise RuntimeError(f"durable install lock is unsafe: {lock_error}")
    fd = os.open(
        lock_path,
        os.O_RDWR
        | os.O_CREAT
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0),
        0o600,
    )
    locked = False
    try:
        fchmod = getattr(os, "fchmod", None)
        if fchmod is not None:
            fchmod(fd, 0o600)
        metadata = os.fstat(fd)
        effective_uid_getter = getattr(os, "geteuid", None)
        effective_uid = (
            int(effective_uid_getter())
            if effective_uid_getter is not None
            else None
        )
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise RuntimeError("durable install lock is not a regular file")
        if effective_uid is not None and (
            metadata.st_uid not in {0, effective_uid}
            or metadata.st_mode & (stat.S_IRWXG | stat.S_IRWXO)
        ):
            raise RuntimeError("durable install lock ownership or mode is unsafe")
        if _fcntl is not None:
            _fcntl.flock(fd, _fcntl.LOCK_EX)
        elif _msvcrt is not None:
            if metadata.st_size == 0:
                os.write(fd, b"\0")
                os.fsync(fd)
            os.lseek(fd, 0, os.SEEK_SET)
            _lock_windows_byte(fd)
        else:
            raise RuntimeError("cross-process file locking is unavailable")
        locked = True
        retired = _target_retired_path(target)
        if retired.exists() or retired.is_symlink():
            retired_error = _validate_control_file(
                retired, label="durable install retirement marker"
            )
            if retired_error is not None:
                raise RuntimeError(retired_error)
            raise RuntimeError(f"durable install target has been retired: {target}")
        target.mkdir(mode=0o700, exist_ok=True)
        target_error = _validate_secure_absolute_path(
            target, final_kind="directory"
        )
        if target_error is not None:
            raise RuntimeError(f"durable install target is unsafe: {target_error}")
        yield
    finally:
        try:
            if locked:
                if _fcntl is not None:
                    _fcntl.flock(fd, _fcntl.LOCK_UN)
                elif _msvcrt is not None:
                    os.lseek(fd, 0, os.SEEK_SET)
                    _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)


def _ensure_target_ready(target: Path) -> Optional[str]:
    """Create the target dir and validate its ABI stamp.

    An absent target or an empty target is initialized with a stamp. A
    non-empty unstamped target is refused because it has not been proven to
    be an application-owned lazy store. If a valid existing stamp records a
    different interpreter ABI than the one now running (e.g. the container
    image was rebuilt onto a newer Python), the directory's contents are
    wiped and the stamp rewritten, so stale compiled wheels can't be
    imported against an incompatible interpreter.

    Returns ``None`` on success, or an error string if the directory can't
    be created / written (e.g. read-only mount, permission error).
    """
    if _is_filesystem_root(target):
        return f"lazy install target {target} is unsafe: filesystem roots are forbidden"
    path_error = _validate_secure_absolute_path(
        target, final_kind="directory", allow_missing_leaf=True
    )
    if path_error is not None:
        return f"lazy install target {target} is unsafe: {path_error}"
    writable_probe = target if target.exists() else _nearest_existing_parent(target)
    if not _has_write_permission_bit(writable_probe):
        return f"lazy install target {target} is not writable: permission bits deny write on {writable_probe}"

    want = _python_abi_tag()
    stamp = target / _TARGET_STAMP_NAME
    pending_stamp = target / _TARGET_STAMP_PENDING_NAME
    installing = target / _TARGET_INSTALLING_NAME
    initialized_store = False
    try:
        if target.exists():
            path_error = _validate_secure_absolute_path(
                target, final_kind="directory"
            )
            if path_error is not None:
                return f"lazy install target {target} is unsafe: {path_error}"
            try:
                if stamp.exists() or stamp.is_symlink():
                    initialized_store = True
                    stamp_error = _validate_secure_absolute_path(
                        stamp, final_kind="file"
                    )
                    if stamp_error is not None:
                        return f"lazy install target {target} is unsafe: {stamp_error}"
                    have = stamp.read_text(encoding="utf-8").strip()
                    if _ABI_STAMP_RE.fullmatch(have) is None:
                        return (
                            f"lazy install target {target} has an invalid ABI stamp; "
                            "refusing destructive cleanup"
                        )
                    if pending_stamp.exists() or pending_stamp.is_symlink():
                        pending_error = _validate_control_file(
                            pending_stamp, label="pending ABI stamp"
                        )
                        if pending_error is not None:
                            return (
                                f"lazy install target {target} is unsafe: "
                                f"{pending_error}"
                            )
                        pending_stamp.unlink()
                        _fsync_directory(target)
                else:
                    children = [
                        child
                        for child in target.iterdir()
                        if child.name != _TARGET_LOCK_NAME
                    ]
                    if len(children) == 1 and children[0] == pending_stamp:
                        pending_error = _validate_control_file(
                            pending_stamp, label="pending ABI stamp"
                        )
                        if pending_error is not None:
                            return f"lazy install target {target} is unsafe: {pending_error}"
                        pending_stamp.unlink()
                        _fsync_directory(target)
                    elif children:
                        return (
                            f"lazy install target {target} is a non-empty, "
                            "uninitialized directory; refusing destructive cleanup"
                        )
                    have = want
            except FileNotFoundError:
                return (
                    f"lazy install target {target} changed while its ABI stamp "
                    "was being validated"
                )
            except OSError as exc:
                return (
                    f"lazy install target {target} ABI stamp is unreadable: {exc}"
                )
            if have != want:
                logger.info(
                    "Lazy install target %s has ABI stamp %r but running ABI "
                    "is %r; publishing an empty generation for the new ABI.",
                    target, have, want,
                )
                _prune_unreferenced_generations(target)
                if _generation_count(target) >= _MAX_GENERATIONS:
                    return (
                        f"lazy install target {target} reached its generation "
                        "limit during ABI migration; restart after older users exit"
                    )
                stage = _prepare_install_generation(
                    target, copy_active=False
                )
                try:
                    _publish_active_generation(target, stage)
                    _publish_abi_stamp(target, want)
                finally:
                    if stage.exists():
                        shutil.rmtree(stage)
                return None
            elif initialized_store:
                if installing.exists() or installing.is_symlink():
                    installing_error = _validate_control_file(
                        installing, label="install transaction marker"
                    )
                    if installing_error is not None:
                        return (
                            f"lazy install target {target} is unsafe: "
                            f"{installing_error}"
                        )
                    generations = target / _TARGET_GENERATIONS_NAME
                    active_pointer = target / _TARGET_ACTIVE_NAME
                    if (
                        generations.exists()
                        or generations.is_symlink()
                        or active_pointer.exists()
                        or active_pointer.is_symlink()
                    ):
                        return (
                            f"lazy install target {target} has a legacy install "
                            "marker beside generation metadata; refusing cleanup"
                        )
                    _remove_target_children(
                        target,
                        preserve={
                            _TARGET_STAMP_NAME,
                            _TARGET_LOCK_NAME,
                            _TARGET_INSTALLING_NAME,
                        },
                    )
                    installing.unlink()
                    _fsync_directory(target)
                active_pending = target / _TARGET_ACTIVE_PENDING_NAME
                if active_pending.exists() or active_pending.is_symlink():
                    active_pending_error = _validate_control_file(
                        active_pending,
                        label="pending active-generation pointer",
                    )
                    if active_pending_error is not None:
                        return (
                            f"lazy install target {target} is unsafe: "
                            f"{active_pending_error}"
                        )
                    active_pending.unlink()
                    _fsync_directory(target)
                try:
                    _active_payload_path(target)
                except RuntimeError as exc:
                    return f"lazy install target {target} is unsafe: {exc}"
                return None
        target.mkdir(parents=True, exist_ok=True, mode=0o700)
        path_error = _validate_secure_absolute_path(target, final_kind="directory")
        if path_error is not None:
            return f"lazy install target {target} is unsafe: {path_error}"
        unexpected = [
            child
            for child in target.iterdir()
            if child.name != _TARGET_LOCK_NAME
        ]
        if unexpected:
            return (
                f"lazy install target {target} changed while it was being "
                "initialized; refusing destructive cleanup"
            )
        _publish_abi_stamp(target, want)
    except OSError as e:
        return f"lazy install target {target} is not writable: {e}"
    return None


def _active_payload_path(target: Path) -> Path:
    pointer = target / _TARGET_ACTIVE_NAME
    if not (pointer.exists() or pointer.is_symlink()):
        return target
    pointer_error = _validate_control_file(
        pointer, label="active-generation pointer"
    )
    if pointer_error is not None:
        raise RuntimeError(pointer_error)
    try:
        generation = pointer.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"active-generation pointer is unreadable: {exc}") from exc
    if _GENERATION_RE.fullmatch(generation) is None:
        raise RuntimeError("active-generation pointer has an invalid value")
    generations = target / _TARGET_GENERATIONS_NAME
    generations_error = _validate_secure_absolute_path(
        generations, final_kind="directory"
    )
    if generations_error is not None:
        raise RuntimeError(f"generation root is unsafe: {generations_error}")
    payload = generations / generation
    payload_error = _validate_secure_absolute_path(
        payload, final_kind="directory"
    )
    if payload_error is not None:
        raise RuntimeError(f"active package generation is unsafe: {payload_error}")
    return payload


def _copy_payload(source: Path, destination: Path) -> None:
    control_names = {
        _TARGET_STAMP_NAME,
        _TARGET_STAMP_PENDING_NAME,
        _TARGET_LOCK_NAME,
        _TARGET_INSTALLING_NAME,
        _TARGET_GENERATIONS_NAME,
        _TARGET_ACTIVE_NAME,
        _TARGET_ACTIVE_PENDING_NAME,
        _GENERATION_LEASE_NAME,
    }
    _validate_payload_tree_for_copy(source)
    for child in source.iterdir():
        if source.name != _TARGET_GENERATIONS_NAME and child.name in control_names:
            continue
        output = destination / child.name
        metadata = child.lstat()
        if _is_reparse_or_junction(child, metadata):
            raise RuntimeError(f"unsupported package-store reparse point: {child}")
        if stat.S_ISLNK(metadata.st_mode):
            os.symlink(
                os.readlink(child),
                output,
                target_is_directory=child.is_dir(),
            )
        elif stat.S_ISDIR(metadata.st_mode):
            shutil.copytree(child, output, symlinks=True)
        elif stat.S_ISREG(metadata.st_mode):
            shutil.copy2(child, output, follow_symlinks=False)
        else:
            raise RuntimeError(f"unsupported package-store entry: {child}")


def _is_reparse_or_junction(path: Path, metadata) -> bool:
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    if (
        reparse_flag
        and getattr(metadata, "st_file_attributes", 0) & reparse_flag
    ):
        return True
    is_junction = getattr(path, "is_junction", None)
    if is_junction is None:
        return False
    try:
        return bool(is_junction())
    except OSError as exc:
        raise RuntimeError(
            f"package-store junction metadata is unavailable: {path}: {exc}"
        ) from exc


def _validate_payload_tree_for_copy(root: Path) -> None:
    for entry in os.scandir(root):
        path = Path(entry.path)
        metadata = path.lstat()
        if _is_reparse_or_junction(path, metadata):
            raise RuntimeError(
                f"unsupported package-store reparse point: {path}"
            )
        if stat.S_ISLNK(metadata.st_mode) or stat.S_ISREG(metadata.st_mode):
            continue
        if stat.S_ISDIR(metadata.st_mode):
            _validate_payload_tree_for_copy(path)
            continue
        raise RuntimeError(f"unsupported package-store entry: {path}")


def _prepare_install_generation(
    target: Path, *, copy_active: bool = True
) -> Path:
    source = _active_payload_path(target) if copy_active else None
    prefix = f".{target.name}.install-"
    pattern = re.compile(rf"^{re.escape(prefix)}[0-9a-f]{{32}}$")
    for stale in target.parent.iterdir():
        if pattern.fullmatch(stale.name) is None:
            continue
        stale_error = _validate_secure_absolute_path(
            stale, final_kind="directory"
        )
        if stale_error is not None:
            raise RuntimeError(f"stale install staging path is unsafe: {stale_error}")
        shutil.rmtree(stale)
    stage = target.parent / f"{prefix}{os.urandom(16).hex()}"
    stage.mkdir(mode=0o700)
    try:
        stage_error = _validate_secure_absolute_path(
            stage, final_kind="directory"
        )
        if stage_error is not None:
            raise RuntimeError(f"install staging directory is unsafe: {stage_error}")
        if source is not None:
            _copy_payload(source, stage)
        return stage
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def _fsync_payload_tree(root: Path) -> None:
    for current, directories, files in os.walk(
        root, topdown=False, followlinks=False
    ):
        current_path = Path(current)
        for name in files:
            path = current_path / name
            metadata = path.lstat()
            if stat.S_ISLNK(metadata.st_mode):
                continue
            if not stat.S_ISREG(metadata.st_mode):
                raise RuntimeError(f"unsupported package-store entry: {path}")
            fd = os.open(
                path,
                os.O_RDONLY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0),
            )
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        for name in directories:
            path = current_path / name
            if path.is_symlink():
                continue
            _fsync_directory(path)
        _fsync_directory(current_path)


def _publish_active_generation(target: Path, stage: Path) -> Path:
    generations = target / _TARGET_GENERATIONS_NAME
    generations.mkdir(mode=0o700, exist_ok=True)
    generations_error = _validate_secure_absolute_path(
        generations, final_kind="directory"
    )
    if generations_error is not None:
        raise RuntimeError(f"generation root is unsafe: {generations_error}")
    generation = os.urandom(16).hex()
    destination = generations / generation
    lease = stage / _GENERATION_LEASE_NAME
    lease_fd = os.open(
        lease,
        os.O_RDWR
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0),
        0o600,
    )
    try:
        fchmod = getattr(os, "fchmod", None)
        if fchmod is not None:
            fchmod(lease_fd, 0o600)
        remaining = memoryview(b"\0" * _WINDOWS_LEASE_SLOTS)
        while remaining:
            written = os.write(lease_fd, remaining)
            if written <= 0:
                raise OSError("short write while initializing generation lease")
            remaining = remaining[written:]
        os.fsync(lease_fd)
    finally:
        os.close(lease_fd)
    _fsync_payload_tree(stage)
    os.rename(stage, destination)
    _fsync_directory(generations)

    pointer = target / _TARGET_ACTIVE_NAME
    pending = target / _TARGET_ACTIVE_PENDING_NAME
    if pending.exists() or pending.is_symlink():
        pending_error = _validate_control_file(
            pending, label="pending active-generation pointer"
        )
        if pending_error is not None:
            raise RuntimeError(pending_error)
        pending.unlink()
    fd = os.open(
        pending,
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0),
        0o600,
    )
    try:
        fchmod = getattr(os, "fchmod", None)
        if fchmod is not None:
            fchmod(fd, 0o600)
        payload = f"{generation}\n".encode("ascii")
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short write while publishing package generation")
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(pending, pointer)
    _fsync_directory(target)
    return destination


def _acquire_generation_lease(payload: Path) -> None:
    if _GENERATION_RE.fullmatch(payload.name) is None:
        return
    normalized = payload.resolve(strict=False)
    if normalized in _GENERATION_LEASES:
        return
    lease = payload / _GENERATION_LEASE_NAME
    lease_error = _validate_control_file(
        lease, label="active generation lease"
    )
    if lease_error is not None:
        raise RuntimeError(lease_error)
    fd = os.open(
        lease,
        os.O_RDWR
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0),
    )
    slot: int | None = None
    try:
        if _fcntl is not None:
            _fcntl.flock(fd, _fcntl.LOCK_SH)
        elif _msvcrt is not None:
            for candidate in range(_WINDOWS_LEASE_SLOTS):
                os.lseek(fd, candidate, os.SEEK_SET)
                try:
                    _msvcrt.locking(fd, _msvcrt.LK_NBLCK, 1)
                    slot = candidate
                    break
                except OSError as exc:
                    if exc.errno not in {
                        errno.EACCES,
                        errno.EAGAIN,
                        errno.EDEADLK,
                    }:
                        raise
            if slot is None:
                raise RuntimeError("all generation lease slots are occupied")
        else:
            raise RuntimeError("generation file locking is unavailable")
    except BaseException:
        os.close(fd)
        raise
    _GENERATION_LEASES[normalized] = (fd, slot)


def _try_exclusive_generation_lease(fd: int) -> bool:
    try:
        if _fcntl is not None:
            _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        elif _msvcrt is not None:
            os.lseek(fd, 0, os.SEEK_SET)
            _msvcrt.locking(fd, _msvcrt.LK_NBLCK, _WINDOWS_LEASE_SLOTS)
        else:
            raise RuntimeError("generation file locking is unavailable")
        return True
    except (BlockingIOError, OSError) as exc:
        if isinstance(exc, BlockingIOError) or exc.errno in {
            errno.EACCES,
            errno.EAGAIN,
            errno.EDEADLK,
        }:
            return False
        raise


def _unlock_exclusive_generation_lease(fd: int) -> None:
    if _fcntl is not None:
        _fcntl.flock(fd, _fcntl.LOCK_UN)
    elif _msvcrt is not None:
        os.lseek(fd, 0, os.SEEK_SET)
        _msvcrt.locking(fd, _msvcrt.LK_UNLCK, _WINDOWS_LEASE_SLOTS)


def _prune_unreferenced_generations(target: Path) -> None:
    generations = target / _TARGET_GENERATIONS_NAME
    if not (generations.exists() or generations.is_symlink()):
        return
    generations_error = _validate_secure_absolute_path(
        generations, final_kind="directory"
    )
    if generations_error is not None:
        raise RuntimeError(f"generation root is unsafe: {generations_error}")
    active = _active_payload_path(target).resolve(strict=False)
    removed = False
    for generation in list(generations.iterdir()):
        if _GENERATION_RE.fullmatch(generation.name) is None:
            raise RuntimeError(f"unexpected generation entry: {generation}")
        generation_error = _validate_secure_absolute_path(
            generation, final_kind="directory"
        )
        if generation_error is not None:
            raise RuntimeError(f"package generation is unsafe: {generation_error}")
        if generation.resolve(strict=False) == active:
            continue
        lease = generation / _GENERATION_LEASE_NAME
        lease_error = _validate_control_file(
            lease, label="inactive generation lease"
        )
        if lease_error is not None:
            raise RuntimeError(lease_error)
        fd = os.open(
            lease,
            os.O_RDWR
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0),
        )
        locked = False
        closed_for_windows_delete = False
        try:
            locked = _try_exclusive_generation_lease(fd)
            if not locked:
                continue
            if _fcntl is None and _msvcrt is not None:
                _unlock_exclusive_generation_lease(fd)
                locked = False
                os.close(fd)
                closed_for_windows_delete = True
            shutil.rmtree(generation)
            removed = True
        finally:
            try:
                if locked:
                    _unlock_exclusive_generation_lease(fd)
            finally:
                if not closed_for_windows_delete:
                    os.close(fd)
    if removed:
        _fsync_directory(generations)


def _generation_count(target: Path) -> int:
    generations = target / _TARGET_GENERATIONS_NAME
    if not (generations.exists() or generations.is_symlink()):
        return 0
    generations_error = _validate_secure_absolute_path(
        generations, final_kind="directory"
    )
    if generations_error is not None:
        raise RuntimeError(f"generation root is unsafe: {generations_error}")
    count = 0
    for generation in generations.iterdir():
        if _GENERATION_RE.fullmatch(generation.name) is None:
            raise RuntimeError(f"unexpected generation entry: {generation}")
        count += 1
    return count


def _activate_target_on_syspath(target: Path) -> None:
    """Append the active durable generation so its packages import.

    Appended to the END (never prepended) so the agent's own venv
    site-packages takes precedence on every name collision. Idempotent.
    The directory is appended directly instead of using ``site.addsitedir``.
    That deliberately prevents executable lines in untrusted ``.pth`` files
    from running inside the gateway process.
    """
    payload = _active_payload_path(target)
    _acquire_generation_lease(payload)
    generation_root = target / _TARGET_GENERATIONS_NAME
    filtered = []
    for entry in sys.path:
        normalized = Path(entry or os.curdir).resolve(strict=False)
        if normalized == target.resolve(strict=False) or normalized.is_relative_to(
            generation_root.resolve(strict=False)
        ):
            continue
        filtered.append(entry)
    filtered.append(str(payload))
    sys.path[:] = filtered
    # importlib.metadata caches the path-based distribution finder; clear it
    # so a just-activated dir is visible to version() checks this process.
    try:
        import importlib
        importlib.invalidate_caches()
    except Exception:
        pass


def activate_durable_lazy_target() -> None:
    """Public: wire the durable lazy-install target onto ``sys.path``.

    Safe no-op when :data:`_LAZY_TARGET_ENV` is unset or the directory does
    not yet exist. Called once early in process startup (before backends
    import) so packages installed into the durable store on a previous run
    are importable on this run. Never raises.
    """
    target = _lazy_install_target()
    if target is None:
        return
    try:
        if target.exists():
            with _durable_target_install_lock(target):
                if _ensure_target_ready(target) is None:
                    _prune_unreferenced_generations(target)
                    _activate_target_on_syspath(target)
    except Exception as e:  # pragma: no cover - defensive
        logger.debug("Failed to activate durable lazy target %s: %s", target, e)


def _allow_lazy_installs() -> bool:
    """Return whether lazy installs are permitted in this environment.

    Resolution order:

    1. ``security.allow_lazy_installs: false`` in config.yaml is an absolute
       opt-out — it disables installs in BOTH venv-scoped and durable-target
       modes. This is the user-facing kill switch.
    2. ``HERMES_DISABLE_LAZY_INSTALLS=1`` seals the *agent venv* (set by the
       immutable Docker image). It blocks venv-scoped installs — UNLESS a
       durable install target is configured, in which case installs are
       redirected there (a path that structurally cannot break the sealed
       venv) and are therefore allowed.

    Defaults to True. If config is unreadable we fail open (allow), because
    refusing to install would lock people out of their own backends; the
    decision to block is an explicit user opt-in.
    """
    # (1) Config kill switch wins in every mode.
    try:
        from hermes_cli.config import load_config
        cfg = load_config()
    except Exception:
        cfg = None
    if cfg is not None:
        sec = cfg.get("security") or {}
        if not bool(sec.get("allow_lazy_installs", True)):
            return False

    # (2) Sealed-venv env var: blocks ONLY when there is no safe durable
    # target to redirect into. With a target set, the install goes to the
    # data volume (append-only on sys.path), so the seal is preserved.
    if os.environ.get("HERMES_DISABLE_LAZY_INSTALLS") == "1":
        return _lazy_install_target() is not None

    return True


def _unsupported_feature_reason(feature: str) -> Optional[str]:
    """Return why a lazy feature cannot work on this host, or ``None``.

    This is a platform capability gate, not a security policy gate. It keeps
    known-impossible installs out of both first-use lazy installation and the
    ``hermes update`` lazy-refresh pass.
    """
    if sys.platform == "win32" and feature == "platform.matrix":
        return (
            "unsupported on Windows: Matrix E2EE depends on python-olm, "
            "which has no Windows wheel and requires make + libolm to build "
            "from sdist. Run Hermes under WSL to use Matrix on Windows."
        )
    return None


def _spec_is_safe(spec: str) -> bool:
    """Reject pip specs that contain URLs, paths, or shell metacharacters."""
    if not spec or len(spec) > 200:
        return False
    if any(ch in spec for ch in (";", "|", "&", "`", "$", "\n", "\r", "\t", "\\")):
        return False
    if spec.startswith(("-", "/", ".")) or "://" in spec or "@" in spec:
        return False
    return bool(_SAFE_SPEC.match(spec))


def _pkg_name_from_spec(spec: str) -> str:
    """Extract the bare package name from a pip spec.

    ``"slack-bolt>=1.18.0,<2"`` → ``"slack-bolt"``
    ``"mautrix[encryption]>=0.20"`` → ``"mautrix"``
    """
    m = re.match(r"^([A-Za-z0-9_][A-Za-z0-9_.\-]*)", spec)
    return m.group(1) if m else spec


def _specifier_from_spec(spec: str) -> str:
    """Extract just the version-specifier portion of a pip spec.

    ``"honcho-ai==2.0.1"`` → ``"==2.0.1"``
    ``"mautrix[encryption]>=0.20,<1"`` → ``">=0.20,<1"``
    ``"package"`` → ``""`` (no version constraint)
    """
    # Strip the package name + optional [extras] block.
    m = re.match(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]*(?:\[[A-Za-z0-9_,\-]+\])?", spec)
    if not m:
        return ""
    return spec[m.end():]


def _is_satisfied(spec: str) -> bool:
    """Is ``spec`` already satisfied in the current env?

    Checks both presence AND version. If the package is installed at a
    version outside the spec's range, returns False so the caller will
    upgrade/downgrade to the pinned version. This is what makes
    ``oc update`` propagate pin bumps in :data:`LAZY_DEPS` to already-
    installed backends instead of silently leaving stale versions in place.

    If ``packaging`` is unavailable for any reason (it's a transitive of
    pip so this should never happen), we fall back to a presence-only check
    so we err on the side of "don't churn".
    """
    pkg = _pkg_name_from_spec(spec)
    try:
        from importlib.metadata import PackageNotFoundError, version
    except ImportError:
        return False
    try:
        installed = version(pkg)
    except PackageNotFoundError:
        return False
    except Exception:
        return False

    spec_tail = _specifier_from_spec(spec)
    if not spec_tail:
        # Bare ``"package"`` — no version constraint, presence is enough.
        return True

    try:
        from packaging.specifiers import InvalidSpecifier, SpecifierSet
        from packaging.version import InvalidVersion, Version
    except ImportError:
        # packaging unavailable — fall back to "installed counts as satisfied".
        return True

    try:
        return Version(installed) in SpecifierSet(spec_tail)
    except (InvalidSpecifier, InvalidVersion, Exception):
        # Malformed spec or installed version we can't parse — don't churn.
        return True


def _staged_distributions(path: Path):
    from importlib.metadata import PathDistribution

    for metadata_path in path.iterdir():
        if not metadata_path.name.lower().endswith((".dist-info", ".egg-info")):
            continue
        error = _validate_secure_absolute_path(
            metadata_path, final_kind="directory"
        )
        if error is not None:
            raise RuntimeError(f"staged distribution metadata is unsafe: {error}")
        yield PathDistribution(metadata_path)


def _staged_record_path(stage: Path, relative) -> Path:
    raw = os.fspath(relative)
    if "\\" in raw or ":" in raw:
        raise RuntimeError(f"unsafe staged distribution record path: {relative}")
    relative_path = PurePosixPath(raw)
    if (
        relative_path.is_absolute()
        or not relative_path.parts
        or any(part in {"", ".", ".."} for part in relative_path.parts)
    ):
        raise RuntimeError(f"unsafe staged distribution record path: {relative}")
    candidate = stage.joinpath(relative_path)
    current = stage
    for component in relative_path.parts[:-1]:
        current /= component
        metadata = current.lstat()
        if (
            stat.S_ISLNK(metadata.st_mode)
            or _is_reparse_or_junction(current, metadata)
            or not stat.S_ISDIR(metadata.st_mode)
        ):
            raise RuntimeError(
                f"staged distribution record has an unsafe ancestor: {relative}"
            )
    return candidate


def _validate_staged_distribution_files(stage: Path) -> None:
    seen: set[str] = set()
    for distribution in _staged_distributions(stage):
        name = distribution.metadata["Name"] if distribution.metadata else None
        files = distribution.files
        if not name or files is None:
            raise RuntimeError("staged distribution lacks verifiable file metadata")
        normalized = re.sub(r"[-_.]+", "-", name).lower()
        if normalized in seen:
            raise RuntimeError(
                f"staged distribution metadata is duplicated: {name}"
            )
        seen.add(normalized)
        for relative in files:
            candidate = _staged_record_path(stage, relative)
            metadata = candidate.lstat()
            if (
                stat.S_ISLNK(metadata.st_mode)
                or _is_reparse_or_junction(candidate, metadata)
                or not (
                    stat.S_ISREG(metadata.st_mode)
                    or stat.S_ISDIR(metadata.st_mode)
                )
            ):
                raise RuntimeError(
                    f"staged distribution {name} has an unsafe recorded file"
                )


def _specs_satisfied_in_path(specs: tuple[str, ...], path: Path) -> bool:
    """Verify explicit install specs against distributions in one staged tree."""
    try:
        from packaging.specifiers import SpecifierSet
        from packaging.version import Version
    except ImportError:
        return False

    installed: dict[str, list[str]] = {}
    try:
        for distribution in _staged_distributions(path):
            name = distribution.metadata["Name"] if distribution.metadata else None
            if name and distribution.version:
                normalized = re.sub(r"[-_.]+", "-", name).lower()
                installed.setdefault(normalized, []).append(distribution.version)
        for spec in specs:
            name = re.sub(r"[-_.]+", "-", _pkg_name_from_spec(spec)).lower()
            versions = installed.get(name, [])
            if len(versions) != 1:
                return False
            version = versions[0]
            constraint = _specifier_from_spec(spec)
            if constraint and Version(version) not in SpecifierSet(constraint):
                return False
    except Exception:
        return False
    return True


def _remove_staged_distributions(stage: Path, specs: tuple[str, ...]) -> None:
    """Remove copied versions of explicit specs before a clean staged install."""
    wanted = {
        re.sub(r"[-_.]+", "-", _pkg_name_from_spec(spec)).lower()
        for spec in specs
    }
    stage_root = stage.resolve(strict=True)
    for distribution in list(_staged_distributions(stage)):
        name = distribution.metadata["Name"] if distribution.metadata else None
        if not name or re.sub(r"[-_.]+", "-", name).lower() not in wanted:
            continue
        files = distribution.files
        raw_metadata_root = getattr(distribution, "_path", None)
        if files is None or raw_metadata_root is None:
            raise RuntimeError(f"cannot safely replace staged distribution {name}")
        metadata_root = Path(raw_metadata_root)
        candidates: list[Path] = []
        for relative in files:
            candidates.append(_staged_record_path(stage, relative))
        resolved_metadata = metadata_root.resolve(strict=False)
        if not resolved_metadata.is_relative_to(stage_root):
            raise RuntimeError(f"staged distribution metadata escapes its target: {name}")
        for candidate in sorted(candidates, key=lambda item: len(item.parts), reverse=True):
            metadata = candidate.lstat()
            if _is_reparse_or_junction(candidate, metadata):
                raise RuntimeError(
                    f"staged distribution {name} has an unsafe reparse point"
                )
            if stat.S_ISLNK(metadata.st_mode) or stat.S_ISREG(metadata.st_mode):
                candidate.unlink()
            elif stat.S_ISDIR(metadata.st_mode):
                candidate.rmdir()
            else:
                raise RuntimeError(f"staged distribution {name} has an unsafe file")
        if resolved_metadata.exists():
            shutil.rmtree(resolved_metadata)
        for parent in sorted(
            {candidate.parent for candidate in candidates},
            key=lambda item: len(item.parts),
            reverse=True,
        ):
            current = parent
            while current != stage_root and current.is_relative_to(stage_root):
                try:
                    current.rmdir()
                except OSError:
                    break
                current = current.parent


def _is_present(spec: str) -> bool:
    """Cheap presence-only check (package name installed at any version).

    Used by :func:`active_features` to detect backends the user has
    previously activated, regardless of whether the version pin moved.
    """
    pkg = _pkg_name_from_spec(spec)
    try:
        from importlib.metadata import PackageNotFoundError, version
    except ImportError:
        return False
    try:
        version(pkg)
        return True
    except PackageNotFoundError:
        return False
    except Exception:
        return False


def _core_constraints_file(
    exclude_target: Path | tuple[Path, ...] | None = None,
) -> Optional[Path]:
    """Write a pip constraints file pinning every package already importable
    in the core environment to its installed version.

    Passed as ``--constraint`` for durable-target installs so the resolver
    pins shared transitive deps (httpx, pydantic, aiohttp, …) to the exact
    versions the core venv already ships, instead of pulling newer copies
    into the durable store. Two payoffs:

    * The durable store stays minimal — only genuinely-new packages land
      there; shared deps resolve to "already satisfied" against core.
    * A backend that *requires* a version conflicting with core fails loudly
      at install time (resolver conflict) rather than silently installing a
      shadowed copy that can never win on sys.path anyway.

    Returns the path to a temp constraints file, or ``None`` if complete,
    unambiguous metadata cannot be produced. Durable installs treat ``None``
    as a hard failure.
    """
    try:
        from importlib.metadata import distributions
    except ImportError:
        return None
    try:
        import tempfile
        lines = []
        seen: dict[str, str] = {}
        excluded = (
            ()
            if exclude_target is None
            else (
                (exclude_target,)
                if isinstance(exclude_target, Path)
                else exclude_target
            )
        )
        normalized_targets = tuple(item.resolve(strict=False) for item in excluded)
        venv_root = Path(sys.prefix).resolve(strict=True)
        distribution_paths = []
        for entry in sys.path:
            normalized_entry = Path(entry or os.curdir).resolve(strict=False)
            if not normalized_entry.is_relative_to(venv_root):
                continue
            if any(
                normalized_entry == target
                or normalized_entry.is_relative_to(target)
                for target in normalized_targets
            ):
                continue
            distribution_paths.append(entry)
        installed = distributions(path=distribution_paths)
        for dist in installed:
            name = dist.metadata["Name"] if dist.metadata else None
            ver = dist.version
            if not name or not ver:
                raise RuntimeError("core distribution metadata is incomplete")
            key = re.sub(r"[-_.]+", "-", name).lower()
            if key in seen:
                raise RuntimeError(
                    f"duplicate core distribution metadata: {name}"
                )
            seen[key] = ver
            lines.append(f"{name}=={ver}")
        if not lines:
            return None
        fd, path = tempfile.mkstemp(prefix="hermes-core-constraints-", suffix=".txt")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(sorted(lines)) + "\n")
        return Path(path)
    except Exception as e:
        logger.debug("Could not build core constraints file: %s", e)
        return None


def _venv_pip_install(
    specs: tuple[str, ...],
    *,
    required_specs: tuple[str, ...] | None = None,
    timeout: int = 300,
) -> _InstallResult:
    if not specs:
        return _InstallResult(True, "", "")

    target = _lazy_install_target()
    install_specs = required_specs or specs
    if target is None:
        return _venv_pip_install_locked(install_specs, target=None, timeout=timeout)
    try:
        with _durable_target_install_lock(target):
            err = _ensure_target_ready(target)
            if err:
                return _InstallResult(False, "", err)
            _prune_unreferenced_generations(target)
            _activate_target_on_syspath(target)
            remaining = tuple(spec for spec in specs if not _is_satisfied(spec))
            if not remaining:
                return _InstallResult(True, "", "")
            if _generation_count(target) >= _MAX_GENERATIONS:
                return _InstallResult(
                    False,
                    "",
                    "durable package generation limit reached; restart the "
                    "gateway before installing more lazy backends",
                )
            stage = _prepare_install_generation(target)
            try:
                _remove_staged_distributions(stage, install_specs)
                result = _venv_pip_install_locked(
                    install_specs,
                    target=stage,
                    timeout=timeout,
                    constraint_excludes=(target, stage),
                )
                if not result.success:
                    return result
                _validate_staged_distribution_files(stage)
                if not _specs_satisfied_in_path(install_specs, stage):
                    return _InstallResult(
                        False,
                        result.stdout,
                        "installer reported success but staged package versions "
                        "do not satisfy the requested specs",
                    )
                try:
                    _publish_active_generation(target, stage)
                except BaseException:
                    _prune_unreferenced_generations(target)
                    raise
                _activate_target_on_syspath(target)
                return result
            finally:
                if stage.exists():
                    shutil.rmtree(stage)
    except (OSError, RuntimeError) as exc:
        return _InstallResult(
            False, "", f"durable install operation failed: {exc}"
        )


def _venv_pip_install_locked(
    specs: tuple[str, ...],
    *,
    target: Path | None,
    timeout: int,
    constraint_excludes: tuple[Path, ...] = (),
) -> _InstallResult:
    """Install ``specs`` using the uv → pip → ensurepip ladder.

    Two modes:

    * **Venv-scoped (default).** Installs into the active venv
      (``sys.executable``). Used on normal installs.
    * **Durable-target.** The caller supplies a private staging generation via
      ``--target`` and constrains shared deps to the core venv's versions (see
      :func:`_core_constraints_file`). Only the complete, atomically published
      generation is appended to ``sys.path``, so it cannot shadow core or expose
      partial installer output. Used by immutable releases to keep lazy installs
      off the sealed venv.

    Mirrors the strategy in ``hermes_cli.tools_config._pip_install`` but
    kept independent here so this module has no CLI dependency.
    """
    constraints: Optional[Path] = None

    if target is not None:
        configured_uv_error = _configured_lazy_uv_error()
        if configured_uv_error is not None:
            return _InstallResult(False, "", configured_uv_error)
        constraints = _core_constraints_file(
            constraint_excludes or (target,)
        )
        if constraints is None:
            return _InstallResult(
                False,
                "",
                "could not build sealed-core dependency constraints",
            )

    target_args: list[str] = []
    if target is not None:
        # --target tells both uv and pip to install into an arbitrary dir.
        target_args = ["--target", str(target), "--upgrade"]
    constraint_args: list[str] = []
    if constraints is not None:
        constraint_args = ["--constraint", str(constraints)]

    try:
        venv_root = Path(sys.executable).parent.parent
        from tools.environments.local import hermes_subprocess_env
        uv_env = hermes_subprocess_env(inherit_credentials=False)
        uv_env["VIRTUAL_ENV"] = str(venv_root)

        # Tier 1: uv (preferred — fast, doesn't need pip in the venv)
        uv_bin = _lazy_uv_bin()
        if uv_bin:
            try:
                r = subprocess.run(
                    [uv_bin, "pip", "install", *target_args, *constraint_args, *specs],
                    capture_output=True, text=True, timeout=timeout, env=uv_env,
                    stdin=subprocess.DEVNULL,
                )
                if r.returncode == 0:
                    return _InstallResult(True, r.stdout or "", r.stderr or "")
                logger.debug("uv pip install failed: %s", r.stderr)
                if target is not None:
                    return _InstallResult(
                        False, r.stdout or "", r.stderr or "uv install failed"
                    )
            except (subprocess.TimeoutExpired, FileNotFoundError) as e:
                logger.debug("uv invocation failed: %s", e)
                if target is not None:
                    return _InstallResult(False, "", f"uv install failed: {e}")

        # Tier 2: python -m pip (with ensurepip bootstrap if needed)
        pip_cmd = [sys.executable, "-m", "pip"]
        try:
            probe = subprocess.run(
                pip_cmd + ["--version"],
                capture_output=True, text=True, timeout=15,
                stdin=subprocess.DEVNULL,
            )
            if probe.returncode != 0:
                raise FileNotFoundError("pip not in venv")
        except (subprocess.TimeoutExpired, FileNotFoundError):
            if target is not None:
                return _InstallResult(
                    False,
                    "",
                    "pip is unavailable; refusing ensurepip because the active "
                    "environment is sealed and installs must remain in the durable target",
                )
            try:
                subprocess.run(
                    [sys.executable, "-m", "ensurepip", "--upgrade", "--default-pip"],
                    capture_output=True, text=True, timeout=120, check=True,
                    stdin=subprocess.DEVNULL,
                )
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
                return _InstallResult(False, "",
                                      f"pip not available and ensurepip failed: {e}")

        try:
            r = subprocess.run(
                pip_cmd + ["install", *target_args, *constraint_args, *specs],
                capture_output=True, text=True, timeout=timeout,
                stdin=subprocess.DEVNULL,
            )
            return _InstallResult(r.returncode == 0, r.stdout or "", r.stderr or "")
        except subprocess.TimeoutExpired as e:
            return _InstallResult(False, "", f"pip install timed out: {e}")
        except Exception as e:
            return _InstallResult(False, "", f"pip install failed: {e}")
    finally:
        if constraints is not None:
            try:
                constraints.unlink()
            except OSError:
                pass


# =============================================================================
# Public API
# =============================================================================


def feature_specs(feature: str) -> tuple[str, ...]:
    """Return the registered specs for a feature, or raise KeyError."""
    if feature not in LAZY_DEPS:
        raise KeyError(f"Unknown lazy feature: {feature!r}")
    return LAZY_DEPS[feature]


def feature_missing(feature: str) -> tuple[str, ...]:
    """Return the subset of specs for ``feature`` not currently installed."""
    return tuple(s for s in feature_specs(feature) if not _is_satisfied(s))


def ensure(feature: str, *, prompt: bool = True) -> None:
    """Make sure all packages for ``feature`` are importable.

    If they're missing, attempts to install them in the active venv. Raises
    :class:`FeatureUnavailable` if the user has disabled lazy installs or
    if the install attempt fails.

    ``prompt``: when True (default) and stdin is a TTY, asks the user to
    confirm before installing. Non-interactive callers (gateway, cron,
    batch) get prompt=False and skip the confirmation — config flag is
    the gate in that case.
    """
    if feature not in LAZY_DEPS:
        raise FeatureUnavailable(
            feature, (), f"feature {feature!r} not in LAZY_DEPS allowlist"
        )

    missing = feature_missing(feature)
    if not missing:
        return

    unsupported = _unsupported_feature_reason(feature)
    if unsupported:
        raise FeatureUnavailable(feature, missing, unsupported)

    # Validate every spec against the allowlist + safety regex. Belt and
    # braces — the keys-in-LAZY_DEPS check above already constrains this.
    for spec in missing:
        if not _spec_is_safe(spec):
            raise FeatureUnavailable(
                feature, missing,
                f"refusing to install unsafe spec {spec!r}"
            )

    if not _allow_lazy_installs():
        raise FeatureUnavailable(
            feature, missing,
            "lazy installs disabled (security.allow_lazy_installs=false)"
        )

    # Only show the interactive confirmation when we own a TTY and
    # prompt_toolkit isn't running.  A bare input() deadlocks when a
    # prompt_toolkit app owns the terminal because keystrokes route to
    # its event loop rather than stdin, so the prompt blocks forever.
    # Under the TUI we skip the prompt and proceed — lazy installs are
    # gated by security.allow_lazy_installs, so reaching here is
    # already user opt-in.
    _pt_active = False
    if "prompt_toolkit.application.current" in sys.modules:
        try:
            from prompt_toolkit.application.current import get_app_or_none
            _app = get_app_or_none()
            _pt_active = _app is not None and getattr(_app, "is_running", False)
        except Exception:
            _pt_active = False

    if prompt and not _pt_active and sys.stdin.isatty() and sys.stdout.isatty():
        spec_list = ", ".join(missing)
        try:
            answer = input(
                f"\nFeature {feature!r} requires: {spec_list}\n"
                f"Install into the active venv now? [Y/n] "
            ).strip().lower()
        except (EOFError, KeyboardInterrupt):
            answer = "n"
        if answer and answer not in {"y", "yes"}:
            raise FeatureUnavailable(
                feature, missing, "user declined install at prompt"
            )

    logger.info("Lazy-installing %s for feature %r", " ".join(missing), feature)
    result = _venv_pip_install(
        missing, required_specs=feature_specs(feature)
    )
    if not result.success:
        # Surface the actual pip error so the user can debug PyPI-side
        # issues (404 quarantine, network down, etc.).
        snippet = (result.stderr or result.stdout or "").strip()
        if snippet:
            # Clip to a readable size — pip can dump pages of resolution traces.
            snippet = snippet[-2000:]
        raise FeatureUnavailable(
            feature, missing,
            f"pip install failed: {snippet or 'no error output'}"
        )

    # Verify post-install. importlib.metadata caches per-process, so if we
    # just installed something the cache may not see it without a refresh.
    try:
        import importlib.metadata as _md
        if hasattr(_md, "_cache_clear"):
            _md._cache_clear()  # type: ignore[attr-defined]
    except Exception:
        pass

    still_missing = feature_missing(feature)
    if still_missing:
        raise FeatureUnavailable(
            feature, still_missing,
            "install reported success but packages still not importable "
            "(may require Python restart)"
        )

    logger.info("Lazy install complete for feature %r", feature)


def is_available(feature: str) -> bool:
    """Return True if the feature's deps are already satisfied."""
    if feature not in LAZY_DEPS:
        return False
    return not feature_missing(feature)


def feature_install_command(feature: str) -> Optional[str]:
    """Return the ``pip install`` command a user could run manually, or None."""
    if feature not in LAZY_DEPS:
        return None
    specs = LAZY_DEPS[feature]
    return "uv pip install " + " ".join(repr(s) for s in specs)


def active_features() -> list[str]:
    """Return the list of features the user has ever lazy-installed.

    A feature counts as "active" if at least one of its declared packages
    is currently installed in the venv (presence check, ignoring version).
    Features the user has never enabled stay quiet.

    Used by ``oc update`` to figure out which lazy backends need a
    refresh pass when pins move in :data:`LAZY_DEPS`.
    """
    active = []
    for feature, specs in LAZY_DEPS.items():
        if any(_is_present(s) for s in specs):
            active.append(feature)
    return active


def refresh_active_features(*, prompt: bool = False) -> dict[str, str]:
    """Re-run ``ensure`` for every feature the user has previously activated.

    Returns a ``{feature: status}`` map where status is one of:
        ``"current"``  — pins already satisfied, no install run
        ``"refreshed"`` — pins were stale, reinstall succeeded
        ``"failed: <reason>"`` — install attempt failed; caller decides
                                  whether to surface it (we don't raise)
        ``"skipped: <reason>"`` — gated off (config flag, user decline)

    Intended for ``oc update``. Never raises; lazy-install failures
    here must not block the rest of the update flow.
    """
    results: dict[str, str] = {}
    for feature in active_features():
        missing = feature_missing(feature)
        if not missing:
            results[feature] = "current"
            continue

        unsupported = _unsupported_feature_reason(feature)
        if unsupported:
            results[feature] = f"skipped: {unsupported}"
            continue

        try:
            ensure(feature, prompt=prompt)
            results[feature] = "refreshed"
        except FeatureUnavailable as e:
            # Distinguish "user opted out" or platform-incompatible features
            # from install failures so the update command can render the
            # right non-error message.
            if (
                "lazy installs disabled" in str(e)
                or "declined" in str(e)
                or e.reason.startswith("unsupported ")
            ):
                results[feature] = f"skipped: {e.reason}"
            else:
                results[feature] = f"failed: {e.reason}"
        except Exception as e:
            results[feature] = f"failed: {e}"
    return results


def ensure_and_bind(
    feature: str,
    importer: Callable[[], dict[str, Any]],
    target_globals: dict,
    *,
    prompt: bool = False,
) -> bool:
    """Ensure a feature is installed, then rebind names into the caller's globals.

    Combines :func:`ensure` with a post-install import step that rebinds
    module-level names.  This eliminates the error-prone pattern of manually
    listing every global that needs updating after lazy-install.

    ``importer`` is a zero-arg callable that returns a dict of
    ``{name: value}`` for all symbols the caller needs rebound.  It is called
    only after :func:`ensure` succeeds (or if the packages are already
    installed).

    Returns True on success, False if deps couldn't be installed or imported.

    Example usage in a platform adapter::

        def check_slack_requirements() -> bool:
            if SLACK_AVAILABLE:
                return True
            def _import():
                from slack_bolt.async_app import AsyncApp
                from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
                from slack_sdk.web.async_client import AsyncWebClient
                import aiohttp
                return {
                    "AsyncApp": AsyncApp,
                    "AsyncSocketModeHandler": AsyncSocketModeHandler,
                    "AsyncWebClient": AsyncWebClient,
                    "aiohttp": aiohttp,
                    "SLACK_AVAILABLE": True,
                }
            return ensure_and_bind("platform.slack", _import, globals(), prompt=False)
    """
    try:
        ensure(feature, prompt=prompt)
    except (FeatureUnavailable, Exception):
        return False

    try:
        bindings = importer()
    except ImportError:
        return False

    target_globals.update(bindings)
    return True
