"""Exact-candidate evaluation inside a disposable local directory."""

from __future__ import annotations

import atexit
import hashlib
import os
import re
import resource
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

from .core import (
    CandidateIdentity,
    CleanupReceipt,
    EvaluationRequest,
    HostExecution,
    HostLease,
)


_DEFAULT_OPERATOR_ROOT = Path(__file__).resolve().parents[3]
_OPERATOR_PYTEST = (
    "@python",
    "-I",
    "-m",
    "pytest",
    "-c",
    "/operator/pyproject.toml",
    "--rootdir=/operator",
    "--import-mode=importlib",
    "-o",
    "pythonpath=/workspace",
)
_SUITES: dict[str, tuple[tuple[str, ...], ...]] = {
    "opencomputer.release": (
        ("@python", "/operator/scripts/eng_eval_local_smoke.py"),
        ("@ruff", "check", "--no-cache", "--config", "/operator/pyproject.toml", "/workspace"),
    ),
    "opencomputer.engineering": (
        ("@python", "/operator/scripts/eng_eval_local_smoke.py"),
        ("@ruff", "check", "--no-cache", "--config", "/operator/pyproject.toml", "/workspace"),
    ),
    "opencomputer.evaluator": (
        ("@python", "/operator/scripts/eng_eval_local_smoke.py"),
        (
            "@ruff",
            "check",
            "--no-cache",
            "--config",
            "/operator/pyproject.toml",
            "/workspace/plugins/oc_orchestrator/evaluation",
            "/workspace/scripts",
        ),
    ),
}
_MAX_CAPTURE_BYTES = 2 * 1024 * 1024
_TRUSTED_GIT_OPTIONS = (
    "--no-replace-objects",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
)

_CANDIDATE_PYTEST = (
    "@python",
    "-I",
    "-m",
    "pytest",
    "-c",
    "/operator/pyproject.toml",
    "--rootdir=/workspace",
    "--import-mode=importlib",
    "-o",
    "pythonpath=/workspace",
    "-p",
    "no:cacheprovider",
)

_TEST_FILE_RE = re.compile(r"(?:^|/)(?:test_[^/]+|[^/]+_test)\.py$")


def _git_environment() -> dict[str, str]:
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


def _git_command(git_executable: str, *arguments: str) -> tuple[str, ...]:
    return (git_executable, *_TRUSTED_GIT_OPTIONS, *arguments)


@dataclass(frozen=True)
class _OperatorSnapshot:
    root: Path
    sha256: str
    head_commit: str
    head_tree: str


# Process-local, content-addressed cache of extracted operator snapshots. The
# expensive `git archive` + extract of an immutable commit is memoized per
# (source, HEAD commit, HEAD tree); the cheap dirtiness check still runs on every
# construction so a dirty checkout always fails closed.
_OPERATOR_SNAPSHOT_CACHE: dict[tuple[str, str, str], _OperatorSnapshot] = {}
_OPERATOR_SNAPSHOT_LOCK = threading.Lock()


def _build_operator_snapshot(source: Path, *, git_executable: str) -> _OperatorSnapshot:
    """Return an immutable snapshot of the operator harness built from clean
    committed Git bytes.

    Only committed, tracked files are captured, so ignored files (a stray
    ``.env``) and the ``.git`` directory never enter the mounted harness. Fails
    closed on a dirty operator checkout or an incomplete snapshot (identity
    mismatch), matching the remote harness archive.
    """
    status = subprocess.run(
        _git_command(
            git_executable,
            "-C",
            os.fspath(source),
            "status",
            "--porcelain=v1",
            "-z",
        ),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        env=_git_environment(),
        timeout=120,
        check=False,
    )
    if status.returncode != 0:
        raise RuntimeError("operator harness status could not be determined")
    if status.stdout:
        raise RuntimeError("operator harness checkout must be clean before local evaluation")
    head = subprocess.run(
        _git_command(
            git_executable,
            "-C",
            os.fspath(source),
            "rev-parse",
            "HEAD",
            "HEAD^{tree}",
        ),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        env=_git_environment(),
        text=True,
        timeout=60,
        check=False,
    )
    identity = head.stdout.split()
    if head.returncode != 0 or len(identity) != 2:
        raise RuntimeError("operator harness HEAD could not be resolved")
    head_commit, head_tree = identity
    key = (os.fspath(source), head_commit, head_tree)
    with _OPERATOR_SNAPSHOT_LOCK:
        cached = _OPERATOR_SNAPSHOT_CACHE.get(key)
        if (
            cached is not None
            and cached.root.is_dir()
            and (cached.root / "pyproject.toml").is_file()
        ):
            return cached
        parent = Path(tempfile.mkdtemp(prefix="oc-operator-snapshot-"))
        os.chmod(parent, 0o700)
        try:
            archive = parent / "operator.tar"
            build = subprocess.run(
                _git_command(
                    git_executable,
                    "-C",
                    os.fspath(source),
                    "archive",
                    "--format=tar",
                    f"--output={archive}",
                    "HEAD",
                ),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                env=_git_environment(),
                timeout=300,
                check=False,
            )
            if build.returncode != 0:
                raise RuntimeError("operator harness archive failed")
            sha256 = _file_sha256(archive)
            root = parent / "operator"
            root.mkdir(mode=0o700)
            with tarfile.open(archive, "r:") as tar:
                try:
                    tar.extractall(root, filter="data")
                except TypeError:
                    # Python < 3.12 lacks the extraction filter; the bytes come
                    # from a trusted operator checkout's own git archive.
                    tar.extractall(root)
            archive.unlink(missing_ok=True)
            if not (root / "pyproject.toml").is_file():
                raise RuntimeError("operator harness snapshot is incomplete")
            snapshot = _OperatorSnapshot(
                root=root.resolve(),
                sha256=sha256,
                head_commit=head_commit,
                head_tree=head_tree,
            )
        except BaseException:
            shutil.rmtree(parent, ignore_errors=True)
            raise
        _OPERATOR_SNAPSHOT_CACHE[key] = snapshot
        atexit.register(shutil.rmtree, parent, ignore_errors=True)
        return snapshot


def _limit_candidate_resources() -> None:
    limits = (
        (resource.RLIMIT_CORE, 0),
        (resource.RLIMIT_FSIZE, 512 * 1024 * 1024),
        (resource.RLIMIT_NOFILE, 1024),
        (resource.RLIMIT_NPROC, 512),
        (resource.RLIMIT_AS, 8 * 1024 * 1024 * 1024),
    )
    for limit, maximum in limits:
        try:
            soft_cap, hard_cap = resource.getrlimit(limit)
            bounded = maximum if hard_cap == resource.RLIM_INFINITY else min(maximum, hard_cap)
            resource.setrlimit(limit, (bounded, hard_cap))
        except (OSError, ValueError):
            continue


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _current_euid() -> int:
    getter = getattr(os, "geteuid", None)
    if getter is None:
        raise ValueError("POSIX ownership checks are required for local evaluation")
    return int(getter())


def _run(command: tuple[str, ...], *, cwd: Path, timeout: int) -> tuple[int, str]:
    with tempfile.TemporaryFile() as output:
        try:
            completed = subprocess.run(
                command,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                timeout=timeout,
                start_new_session=True,
                preexec_fn=_limit_candidate_resources,
                check=False,
            )
            return_code = completed.returncode
        except subprocess.TimeoutExpired:
            return_code = 124
            output.write(b"\nEVALUATION_TIMEOUT\n")
        output.flush()
        size = output.tell()
        output.seek(max(0, size - _MAX_CAPTURE_BYTES))
        text = output.read().decode("utf-8", errors="replace")
        if size > _MAX_CAPTURE_BYTES:
            text = "[earlier output truncated]\n" + text
        return return_code, text


def _safe_evidence_label(value: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", value).strip(".-")
    return safe or "gate"


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def _is_pytest_command(command: tuple[str, ...]) -> bool:
    if not command:
        return False
    if Path(command[0]).name.startswith("pytest"):
        return True
    return any(
        item == "-m" and index + 1 < len(command) and command[index + 1] == "pytest"
        for index, item in enumerate(command)
    )


def _validate_pytest_junit(path: Path) -> str | None:
    """Return an error string when a zero-exit pytest gate lacks final evidence."""
    if not path.is_file():
        return "missing_junitxml"
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError:
        return "malformed_junitxml"

    suites = [root] if root.tag == "testsuite" else list(root.findall(".//testsuite"))
    total = failures = errors = 0
    for suite in suites:
        try:
            total += int(suite.attrib.get("tests", "0") or "0")
            failures += int(suite.attrib.get("failures", "0") or "0")
            errors += int(suite.attrib.get("errors", "0") or "0")
        except ValueError:
            return "invalid_junitxml_counts"
    if total <= 0:
        return "empty_junitxml"
    if failures or errors:
        return "junitxml_contains_failures"
    return None


class LocalBundleHost:
    """Clone a signed-off git bundle into a disposable directory and run a fixed suite."""

    def __init__(
        self,
        bundle_path: Path | str,
        artifact_path: Path | str,
        *,
        workspace_root: Path | str,
        operator_root: Path | str = _DEFAULT_OPERATOR_ROOT,
        sandbox_binary: Path | str | None = None,
        git_executable: Path | str = "git",
    ) -> None:
        self.bundle_path = Path(bundle_path).resolve()
        self.artifact_path = Path(artifact_path).resolve()
        self._git_executable = str(git_executable)
        operator_source = Path(operator_root).resolve()
        if operator_source.is_symlink() or not (operator_source / "pyproject.toml").is_file():
            raise ValueError("operator evaluation root is missing or unsafe")
        self._operator_source = operator_source
        # Only the immutable snapshot of clean committed bytes is ever mounted;
        # the live checkout's ignored files (.env) and .git never reach /operator.
        snapshot = _build_operator_snapshot(operator_source, git_executable=self._git_executable)
        self.operator_root = snapshot.root
        self._operator_sha256 = snapshot.sha256
        raw_workspace_root = Path(workspace_root).expanduser()
        if raw_workspace_root.is_symlink():
            raise ValueError("local evaluation workspace root must not be a symlink")
        raw_workspace_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if raw_workspace_root.is_symlink():
            raise ValueError("local evaluation workspace root must not be a symlink")
        self.workspace_root = raw_workspace_root.resolve()
        metadata = self.workspace_root.stat()
        if metadata.st_uid != _current_euid() or metadata.st_mode & 0o077:
            raise ValueError("local evaluation workspace root ownership or mode is unsafe")
        self.workspace_root.chmod(0o700)
        self._roots: dict[str, Path] = {}
        self._observed: dict[str, CandidateIdentity] = {}
        self._candidate_tests: dict[str, tuple[str, ...]] = {}
        self._sandbox_binary = str(sandbox_binary) if sandbox_binary is not None else shutil.which("bwrap")
        self._active_venv = Path(sys.prefix).resolve()

    def acquire(self, request: EvaluationRequest) -> HostLease:
        self._validate_inputs(request)
        root = self._root_for(request)
        try:
            root.mkdir(mode=0o700)
        except FileExistsError as exc:
            raise RuntimeError("local evaluation workspace already exists; cleanup is required") from exc
        checkout = root / "candidate"
        try:
            inputs = root / "inputs"
            inputs.mkdir(mode=0o700)
            bundle_copy = inputs / "candidate.bundle"
            artifact_copy = inputs / "candidate.tar"
            shutil.copyfile(self.bundle_path, bundle_copy)
            shutil.copyfile(self.artifact_path, artifact_copy)
            bundle_copy.chmod(0o600)
            artifact_copy.chmod(0o600)
            bundle_digest = _file_sha256(bundle_copy)
            artifact_digest = _file_sha256(artifact_copy)
            if bundle_digest != request.candidate.bundle_sha256:
                raise ValueError("copied candidate bundle digest does not match the request")
            if artifact_digest != request.candidate.artifact_sha256:
                raise ValueError("copied candidate artifact digest does not match the request")
            clone = subprocess.run(
                _git_command(
                    self._git_executable,
                    "clone",
                    "--no-checkout",
                    str(bundle_copy),
                    str(checkout),
                ),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                env=_git_environment(),
                text=True,
                timeout=120,
                check=False,
            )
            if clone.returncode != 0:
                raise RuntimeError(f"bundle clone failed: {clone.stderr.strip()}")
            checkout_result = subprocess.run(
                _git_command(
                    self._git_executable,
                    "checkout",
                    "--detach",
                    request.candidate.commit_sha,
                ),
                cwd=checkout,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                env=_git_environment(),
                text=True,
                timeout=60,
                check=False,
            )
            if checkout_result.returncode != 0:
                raise RuntimeError(f"candidate checkout failed: {checkout_result.stderr.strip()}")
            commit, tree = self._verify_checkout(checkout, request)
            candidate_tests = self._candidate_changed_tests(checkout, request)
            self._assert_checkout_immutable(checkout, request)
        except BaseException:
            shutil.rmtree(root, ignore_errors=True)
            raise
        lease_id = f"local-{request.run_id}"
        self._roots[lease_id] = root
        self._candidate_tests[lease_id] = candidate_tests
        self._observed[lease_id] = CandidateIdentity(
            repository=request.candidate.repository,
            base_sha=request.candidate.base_sha,
            commit_sha=commit,
            tree_sha=tree,
            bundle_sha256=bundle_digest,
            artifact_sha256=artifact_digest,
        )
        return HostLease(id=lease_id, host="local-sandbox")

    def execute(self, lease: HostLease, request: EvaluationRequest) -> HostExecution:
        root = self._roots.get(lease.id)
        if root is None:
            raise RuntimeError("unknown local evaluation lease")
        commands = _SUITES.get(request.suite)
        if commands is None:
            raise ValueError(f"suite {request.suite!r} is not allowlisted")
        checkout = root / "candidate"
        exit_codes: list[int] = []
        # The operator-harness digest identifies the exact committed bytes mounted
        # at /operator, aligning local evidence with the remote harness proof.
        outputs: list[str] = [f"OC_OPERATOR_HARNESS_SHA256 {self._operator_sha256}"]
        for index, raw_command in enumerate(commands):
            gate_checkout = checkout
            self._assert_checkout_immutable(gate_checkout, request)
            return_code, output = self._run_sandboxed(
                gate_checkout,
                root,
                raw_command,
                request,
                evidence_label=f"operator-{index}",
            )
            self._assert_checkout_immutable(gate_checkout, request)
            self._assert_checkout_immutable(checkout, request)
            exit_codes.append(return_code)
            outputs.append(f"## operator-check\n$ {' '.join(raw_command)}\n{output}")
        candidate_tests = self._candidate_tests.get(lease.id) or ()
        if candidate_tests:
            candidate_checkout = self._fresh_gate_checkout(root, request, "candidate-tests")
            self._assert_checkout_immutable(candidate_checkout, request)
            return_code, output = self._run_candidate_tests_sandboxed(
                candidate_checkout,
                root,
                candidate_tests,
                request,
            )
            self._assert_checkout_immutable(candidate_checkout, request)
            self._assert_checkout_immutable(checkout, request)
            exit_codes.append(return_code)
            verdict = "PASS-UNTRUSTED" if return_code == 0 else "FAIL"
            outputs.append(
                "## candidate-tests\n"
                + f"$ pytest {' '.join(candidate_tests)}\n{output}\n"
                + f"OC_EVAL_CANDIDATE_TESTS_UNTRUSTED {verdict} "
                "candidate-owned tests ran in the networkless local sandbox; a nonzero "
                "exit fails evaluation, while a zero exit is supplemental untrusted "
                "evidence and cannot prove acceptance without the operator-owned gates"
            )
        observed = self._observed[lease.id]
        return HostExecution(
            candidate_digest=observed.digest,
            command_exit_codes=tuple(exit_codes),
            output="\n".join(outputs),
        )

    def _run_sandboxed(
        self,
        checkout: Path,
        root: Path,
        raw_command: tuple[str, ...],
        request: EvaluationRequest,
        *,
        evidence_label: str,
    ) -> tuple[int, str]:
        command = self._resolve_operator_command(raw_command)
        junit_path: Path | None = None
        if _is_pytest_command(command):
            return (
                91,
                "OC_EVAL_OPERATOR_PYTEST_UNTRUSTED "
                "local_sandbox cannot prove same-process pytest evidence for "
                "candidate-executing operator tests; run a trusted external "
                f"evaluator or out-of-process operator checks ({evidence_label})",
            )
        sandbox_command = self._sandbox_command(checkout, command)
        return_code, output = _run(
            sandbox_command,
            cwd=root,
            timeout=request.policy.ttl_seconds,
        )
        if output.lstrip().startswith("bwrap:"):
            raise RuntimeError(f"local sandbox failed: {output.strip()}")
        if junit_path is not None and return_code == 0:
            evidence_error = _validate_pytest_junit(junit_path)
            if evidence_error is not None:
                return (
                    90,
                    f"{output}\nOC_EVAL_PYTEST_EVIDENCE_INVALID {evidence_error}",
                )
            output = f"{output}\nOC_EVAL_PYTEST_JUNIT {junit_path.name} verified"
        return return_code, output

    def _run_candidate_tests_sandboxed(
        self,
        checkout: Path,
        root: Path,
        candidate_tests: tuple[str, ...],
        request: EvaluationRequest,
    ) -> tuple[int, str]:
        """Run changed candidate tests as a mandatory but untrusted sandbox gate."""
        command = self._resolve_operator_command(
            (*_CANDIDATE_PYTEST, *(f"/workspace/{path}" for path in candidate_tests))
        )
        sandbox_command = self._sandbox_command(checkout, command)
        return_code, output = _run(
            sandbox_command,
            cwd=root,
            timeout=request.policy.ttl_seconds,
        )
        if output.lstrip().startswith("bwrap:"):
            raise RuntimeError(f"local candidate-test sandbox failed: {output.strip()}")
        return return_code, output

    def release(self, lease: HostLease) -> CleanupReceipt:
        root = self._roots.pop(lease.id, None)
        self._observed.pop(lease.id, None)
        self._candidate_tests.pop(lease.id, None)
        if root is None:
            return CleanupReceipt(
                attempted=False,
                confirmed_absent=False,
                detail="local lease identity was not found",
            )
        shutil.rmtree(root, ignore_errors=False)
        return CleanupReceipt(
            attempted=True,
            confirmed_absent=not root.exists(),
            detail="disposable checkout removed" if not root.exists() else "checkout remains",
        )

    def recover(
        self,
        request: EvaluationRequest,
        cleanup_claim: dict[str, str] | None = None,
    ) -> CleanupReceipt:
        del cleanup_claim
        root = self._root_for(request)
        self._roots.pop(f"local-{request.run_id}", None)
        self._observed.pop(f"local-{request.run_id}", None)
        self._candidate_tests.pop(f"local-{request.run_id}", None)
        existed = root.exists()
        if existed:
            shutil.rmtree(root, ignore_errors=False)
        return CleanupReceipt(
            attempted=True,
            confirmed_absent=not root.exists(),
            detail=(
                "orphaned disposable checkout removed"
                if existed and not root.exists()
                else "disposable checkout already absent"
            ),
        )

    def _root_for(self, request: EvaluationRequest) -> Path:
        root = (self.workspace_root / request.run_id).resolve()
        if root.parent != self.workspace_root:
            raise ValueError("local evaluation workspace escaped its trusted root")
        return root

    def _candidate_changed_tests(
        self,
        checkout: Path,
        request: EvaluationRequest,
    ) -> tuple[str, ...]:
        """Test files the candidate added or changed between base and head.

        These are the candidate's own acceptance tests. The operator suite is run
        separately from the pinned harness, so this can only add a mandatory
        supplemental gate, never weaken the operator gate.
        """
        result = subprocess.run(
            _git_command(
                self._git_executable,
                "-C",
                os.fspath(checkout),
                "diff",
                "--name-only",
                "-z",
                request.candidate.base_sha,
                request.candidate.commit_sha,
            ),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=_git_environment(),
            timeout=60,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError("candidate change set could not be determined")
        names = [item.decode("utf-8", errors="replace") for item in result.stdout.split(b"\0") if item]
        selected: list[str] = []
        for name in names:
            if not name.startswith("tests/") or not _TEST_FILE_RE.search(name):
                continue
            path = checkout / name
            try:
                metadata = path.lstat()
            except FileNotFoundError:
                # Deleted tests remain review evidence but cannot be executed.
                continue
            if not stat.S_ISREG(metadata.st_mode):
                raise RuntimeError(f"candidate test is not a regular file: {name}")
            if not _is_relative_to(path.resolve(), checkout.resolve()):
                raise RuntimeError(f"candidate test escaped the checkout: {name}")
            selected.append(name)
        return tuple(selected)

    def _resolve_operator_command(self, command: tuple[str, ...]) -> tuple[str, ...]:
        if not command:
            raise ValueError("operator suite contained an empty command")
        if command[0] == "@python":
            return (str(self._active_venv / "bin" / "python"), *command[1:])
        if command[0] == "@ruff":
            return (str(self._active_venv / "bin" / "ruff"), *command[1:])
        return command

    def _validate_inputs(self, request: EvaluationRequest) -> None:
        if not self._sandbox_binary:
            raise RuntimeError("bubblewrap is required for local_sandbox evaluation")
        if sys.prefix == sys.base_prefix or not (self._active_venv / "bin" / "activate").is_file():
            raise RuntimeError("local_sandbox evaluation requires an active virtualenv")
        if not self.bundle_path.is_file():
            raise ValueError("candidate bundle does not exist")
        if not self.artifact_path.is_file():
            raise ValueError("candidate artifact does not exist")
        if _file_sha256(self.bundle_path) != request.candidate.bundle_sha256:
            raise ValueError("candidate bundle digest does not match the request")
        if _file_sha256(self.artifact_path) != request.candidate.artifact_sha256:
            raise ValueError("candidate artifact digest does not match the request")

    def _verify_checkout(self, checkout: Path, request: EvaluationRequest) -> tuple[str, str]:
        values: dict[str, str] = {}
        for name, revision in (
            ("commit", "HEAD"),
            ("tree", "HEAD^{tree}"),
        ):
            result = subprocess.run(
                _git_command(self._git_executable, "rev-parse", revision),
                cwd=checkout,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                env=_git_environment(),
                text=True,
                timeout=30,
                check=False,
            )
            if result.returncode != 0:
                raise RuntimeError(f"could not resolve candidate {name}: {result.stderr.strip()}")
            values[name] = result.stdout.strip()
        if values["commit"] != request.candidate.commit_sha:
            raise ValueError("checked-out commit does not match the candidate")
        if values["tree"] != request.candidate.tree_sha:
            raise ValueError("checked-out tree does not match the candidate")
        base = subprocess.run(
            _git_command(
                self._git_executable,
                "merge-base",
                "--is-ancestor",
                request.candidate.base_sha,
                "HEAD",
            ),
            cwd=checkout,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=_git_environment(),
            text=True,
            timeout=30,
            check=False,
        )
        if base.returncode != 0:
            raise ValueError("candidate base is missing or is not an ancestor of head")
        return values["commit"], values["tree"]

    def _assert_checkout_immutable(
        self, checkout: Path, request: EvaluationRequest
    ) -> None:
        """Prove candidate execution changed neither Git identity nor worktree bytes."""
        self._verify_checkout(checkout, request)
        status = subprocess.run(
            _git_command(
                self._git_executable,
                "-C",
                os.fspath(checkout),
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=all",
            ),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=_git_environment(),
            timeout=60,
            check=False,
        )
        if status.returncode != 0 or status.stdout:
            raise RuntimeError("candidate checkout changed during evaluation")

    def _fresh_gate_checkout(
        self, root: Path, request: EvaluationRequest, label: str
    ) -> Path:
        """Materialize fresh committed bytes for each candidate-executing gate."""
        gate_root = root / "gates"
        gate_root.mkdir(mode=0o700, exist_ok=True)
        checkout = gate_root / _safe_evidence_label(label)
        if checkout.exists():
            raise RuntimeError("candidate gate checkout already exists")
        clone = subprocess.run(
            _git_command(
                self._git_executable,
                "clone",
                "--no-checkout",
                os.fspath(root / "inputs" / "candidate.bundle"),
                os.fspath(checkout),
            ),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=_git_environment(),
            text=True,
            timeout=120,
            check=False,
        )
        if clone.returncode != 0:
            raise RuntimeError(f"candidate gate clone failed: {clone.stderr.strip()}")
        checked_out = subprocess.run(
            _git_command(
                self._git_executable,
                "-C",
                os.fspath(checkout),
                "checkout",
                "--detach",
                request.candidate.commit_sha,
            ),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=_git_environment(),
            text=True,
            timeout=60,
            check=False,
        )
        if checked_out.returncode != 0:
            raise RuntimeError(
                f"candidate gate checkout failed: {checked_out.stderr.strip()}"
            )
        self._assert_checkout_immutable(checkout, request)
        return checkout

    def _sandbox_command(self, checkout: Path, command: tuple[str, ...]) -> tuple[str, ...]:
        if not self._sandbox_binary:
            raise RuntimeError("bubblewrap is required for local_sandbox evaluation")
        executable = Path(command[0])
        if (
            executable.is_absolute()
            and executable.parent.name == "bin"
            and executable.parent.parent.resolve() == self._active_venv
        ):
            command = (f"/opt/oc-eval-venv/bin/{executable.name}", *command[1:])
        runtime_binds = self._python_runtime_binds()
        sandbox = [
            self._sandbox_binary,
            "--unshare-all",
            "--die-with-parent",
            "--new-session",
            "--cap-drop",
            "ALL",
            "--ro-bind",
            "/usr",
            "/usr",
            "--symlink",
            "usr/bin",
            "/bin",
            "--symlink",
            "usr/lib",
            "/lib",
            "--symlink",
            "usr/lib64",
            "/lib64",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            "/tmp",
            "--tmpfs",
            "/scratch",
            "--dir",
            "/scratch/home",
            "--dir",
            "/scratch/tmp",
            "--dir",
            "/scratch/cache",
            "--dir",
            "/etc",
            "--dir",
            "/home",
            "--dir",
            "/home/eval",
            "--ro-bind",
            str(checkout),
            "/workspace",
            "--ro-bind",
            str(self._active_venv),
            "/opt/oc-eval-venv",
            "--ro-bind",
            str(self.operator_root),
            "/operator",
        ]
        sandbox.extend(runtime_binds)
        for path in ("/etc/passwd", "/etc/group", "/etc/nsswitch.conf", "/etc/localtime"):
            if Path(path).is_file():
                sandbox.extend(("--ro-bind", path, path))
        sandbox.extend(
            (
                "--clearenv",
                "--setenv",
                "HOME",
                "/scratch/home",
                "--setenv",
                "TMPDIR",
                "/scratch/tmp",
                "--setenv",
                "XDG_CACHE_HOME",
                "/scratch/cache",
                "--setenv",
                "PATH",
                "/opt/oc-eval-venv/bin:/usr/local/bin:/usr/bin:/bin",
                "--setenv",
                "TZ",
                "UTC",
                "--setenv",
                "LANG",
                "C.UTF-8",
                "--setenv",
                "LC_ALL",
                "C.UTF-8",
                "--setenv",
                "PYTHONHASHSEED",
                "0",
                "--setenv",
                "PYTHONDONTWRITEBYTECODE",
                "1",
                "--setenv",
                "PYTHONNOUSERSITE",
                "1",
                "--chdir",
                "/workspace",
                "--",
                *command,
            )
        )
        return tuple(sandbox)

    def _python_runtime_binds(self) -> list[str]:
        """Expose the trusted interpreter backing the active venv.

        uv-managed virtualenvs can use absolute symlinks such as
        ``.venv/bin/python -> /root/.local/share/uv/python/.../bin/python``.
        Inside bubblewrap, ``/workspace/.venv`` is mounted but that absolute
        target is not, so exec fails unless the immutable runtime prefix is
        mounted read-only too.
        """
        prefixes: list[Path] = []
        venv_python = self._active_venv / "bin" / "python"
        try:
            link_target = venv_python.readlink()
        except OSError:
            link_target = None
        if link_target is not None and link_target.is_absolute():
            prefixes.append(link_target.parent.parent)
        for raw in (sys.base_prefix, os.path.realpath(sys.executable)):
            path = Path(raw).resolve()
            if path.name.startswith("python") and path.parent.name == "bin":
                path = path.parent.parent
            prefixes.append(path)

        seen_dirs: set[str] = set()
        seen_binds: set[str] = set()
        args: list[str] = []
        for prefix in prefixes:
            try:
                resolved = prefix.resolve(strict=True)
            except OSError:
                continue
            if _is_relative_to(resolved, Path("/usr")) or resolved == self._active_venv:
                continue
            bind_key = os.fspath(prefix)
            if bind_key in seen_binds:
                continue
            seen_binds.add(bind_key)
            for parent in reversed(prefix.parents):
                if parent == Path("/"):
                    continue
                parent_key = os.fspath(parent)
                if parent_key in seen_dirs:
                    continue
                seen_dirs.add(parent_key)
                args.extend(("--dir", parent_key))
            args.extend(("--ro-bind", bind_key, bind_key))
        return args
