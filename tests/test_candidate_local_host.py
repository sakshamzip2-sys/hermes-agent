from __future__ import annotations

import base64
import hashlib
import importlib.util
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from plugins.oc_orchestrator.evaluation import (
    CandidateIdentity,
    EvaluationPolicy,
    EvaluationRequest,
    ReviewContext,
    build_review_receipt,
)
from plugins.oc_orchestrator.evaluation import local_host
from plugins.oc_orchestrator.evaluation.local_host import LocalBundleHost
from plugins.oc_orchestrator.evaluation import (
    EvaluationStatus,
    FileEvaluationStore,
    evaluate_candidate,
)


ATTESTATION_KEY = base64.urlsafe_b64encode(b"local-host-review-attestation-key!").decode()
REPO_ROOT = Path(__file__).resolve().parents[1]


def _fake_sandbox_binary() -> str:
    return shutil.which("true") or sys.executable


def _real_bwrap_or_skip() -> str:
    bwrap = shutil.which("bwrap")
    if not bwrap:
        pytest.skip("bubblewrap is required for the real local sandbox isolation check")
    return bwrap


def _run(*command: str, cwd: Path) -> str:
    result = subprocess.run(
        command,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_junit_for_command(
    command: tuple[str, ...],
    *,
    cwd: Path,
    tests: int = 1,
    failures: int = 0,
    errors: int = 0,
) -> None:
    for item in command:
        if item.startswith("--junitxml="):
            target = item.split("=", 1)[1]
            if target.startswith("/workspace/"):
                path = cwd / "candidate" / target.removeprefix("/workspace/")
            else:
                path = Path(target)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                (
                    '<?xml version="1.0" encoding="utf-8"?>'
                    f'<testsuite name="mock" tests="{tests}" '
                    f'failures="{failures}" errors="{errors}" skipped="0"></testsuite>'
                ),
                encoding="utf-8",
            )
            return


def _context(candidate: CandidateIdentity, suite: str) -> ReviewContext:
    return ReviewContext(
        repository=candidate.repository,
        spec_path="SPEC.md",
        spec_sha256="6" * 64,
        candidate_manifest_sha256="7" * 64,
        workflow_sha256="8" * 64,
        model="claude-opus-4-8",
        evaluation_suite=suite,
    )


def _receipts(candidate: CandidateIdentity, context: ReviewContext):
    return tuple(
        build_review_receipt(
            kind=kind,
            candidate_code_digest=candidate.code_digest,
            context=context,
            checks=[{"name": kind, "passed": True, "evidence": "verified"}],
            attestation_key=ATTESTATION_KEY,
        )
        for kind in ("review", "security")
    )


def _request_for(
    candidate: CandidateIdentity,
    *,
    suite: str = "opencomputer.evaluator",
) -> EvaluationRequest:
    context = _context(candidate, suite)
    return EvaluationRequest(
        run_id="eval-local-host-001",
        candidate=candidate,
        suite=suite,
        review_context=context,
        review_receipts=_receipts(candidate, context),
        policy=EvaluationPolicy(
            environment="local_sandbox",
            ttl_seconds=300,
            max_cost_micros=1,
        ),
    )


def _fixture(tmp_path: Path) -> tuple[EvaluationRequest, Path, Path]:
    repository = tmp_path / "source"
    repository.mkdir()
    _run("git", "init", "-q", cwd=repository)
    _run("git", "config", "user.name", "Eval Test", cwd=repository)
    _run("git", "config", "user.email", "eval@example.invalid", cwd=repository)
    tracked = repository / "tracked.txt"
    tracked.write_text("exact candidate\n", encoding="utf-8")
    _run("git", "add", "tracked.txt", cwd=repository)
    _run("git", "commit", "-qm", "candidate", cwd=repository)

    commit = _run("git", "rev-parse", "HEAD", cwd=repository)
    tree = _run("git", "rev-parse", "HEAD^{tree}", cwd=repository)
    bundle = tmp_path / "candidate.bundle"
    artifact = tmp_path / "candidate.tar"
    _run("git", "bundle", "create", str(bundle), "HEAD", cwd=repository)
    _run("git", "archive", "--format=tar", "-o", str(artifact), "HEAD", cwd=repository)

    candidate = CandidateIdentity(
        repository="Open-Computer-AI/OpenComputerV2",
        base_sha=commit,
        commit_sha=commit,
        tree_sha=tree,
        bundle_sha256=_sha256(bundle),
        artifact_sha256=_sha256(artifact),
    )
    request = _request_for(candidate)
    return request, bundle, artifact


def test_local_host_checks_exact_bundle_runs_fixed_suite_and_removes_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    request, bundle, artifact = _fixture(tmp_path)
    monkeypatch.setitem(
        local_host._SUITES,
        request.suite,
        ((sys.executable, "-c", "print('candidate suite ran')"),),
    )
    host = LocalBundleHost(
        bundle,
        artifact,
        workspace_root=tmp_path / "workspaces",
        operator_root=_operator_repo(tmp_path / "operator"),
        sandbox_binary=_fake_sandbox_binary(),
    )
    monkeypatch.setattr(local_host, "_run", lambda *_args, **_kwargs: (0, "candidate suite ran"))

    lease = host.acquire(request)
    root = host._roots[lease.id]
    execution = host.execute(lease, request)
    cleanup = host.release(lease)

    assert execution.candidate_digest == request.candidate.digest
    assert execution.command_exit_codes == (0,)
    assert "candidate suite ran" in execution.output
    assert cleanup.confirmed_absent is True
    assert not root.exists()


def test_local_host_uses_pinned_git_when_path_is_untrusted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    request, bundle, artifact = _fixture(tmp_path)
    operator = _operator_repo(tmp_path / "operator")
    git = shutil.which("git")
    assert git is not None
    host = LocalBundleHost(
        bundle,
        artifact,
        workspace_root=tmp_path / "workspaces",
        operator_root=operator,
        sandbox_binary=_fake_sandbox_binary(),
        git_executable=git,
    )
    monkeypatch.setenv("PATH", str(tmp_path / "definitely-missing"))

    lease = host.acquire(request)
    assert host._observed[lease.id].commit_sha == request.candidate.commit_sha
    assert host.release(lease).confirmed_absent is True


def test_local_operator_snapshot_ignores_git_replace_refs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    operator = _operator_repo(tmp_path / "operator")
    approved = _run("git", "rev-parse", "HEAD", cwd=operator)
    (operator / "pyproject.toml").write_text(
        "[project]\nname = \"substituted\"\n", encoding="utf-8"
    )
    _run("git", "commit", "-qam", "substituted", cwd=operator)
    substituted = _run("git", "rev-parse", "HEAD", cwd=operator)
    clean_env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    clean_env["GIT_NO_REPLACE_OBJECTS"] = "1"
    subprocess.run(
        ("git", "checkout", "--detach", approved), cwd=operator, env=clean_env, check=True
    )
    subprocess.run(("git", "replace", approved, substituted), cwd=operator, check=True)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "attacker-controlled-git-dir"))

    snapshot = local_host._build_operator_snapshot(operator, git_executable="git")

    assert "substituted" not in (snapshot.root / "pyproject.toml").read_text(encoding="utf-8")


def test_local_trusted_git_ignores_hostile_home_and_xdg_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request, bundle, artifact = _fixture(tmp_path)
    operator = _operator_repo(tmp_path / "operator")
    hook_marker = tmp_path / "hook-ran"
    fsmonitor_marker = tmp_path / "fsmonitor-ran"
    hooks = tmp_path / "hostile-hooks"
    hooks.mkdir()
    post_checkout = hooks / "post-checkout"
    post_checkout.write_text(
        f'#!/bin/sh\nprintf hook > "{hook_marker}"\n', encoding="utf-8"
    )
    post_checkout.chmod(0o700)
    fsmonitor = tmp_path / "hostile-fsmonitor"
    fsmonitor.write_text(
        f'#!/bin/sh\nprintf fsmonitor > "{fsmonitor_marker}"\n', encoding="utf-8"
    )
    fsmonitor.chmod(0o700)
    home = tmp_path / "hostile-home"
    xdg = tmp_path / "hostile-xdg"
    home.mkdir()
    (xdg / "git").mkdir(parents=True)
    _run(
        "git",
        "config",
        "--file",
        str(home / ".gitconfig"),
        "core.hooksPath",
        str(hooks),
        cwd=operator,
    )
    _run(
        "git",
        "config",
        "--file",
        str(xdg / "git" / "config"),
        "core.fsmonitor",
        str(fsmonitor),
        cwd=operator,
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))

    _run("git", "status", "--porcelain", cwd=operator)
    _run("git", "checkout", "--detach", "HEAD", cwd=operator)
    assert hook_marker.is_file()
    assert fsmonitor_marker.is_file()
    hook_marker.unlink()
    fsmonitor_marker.unlink()

    host = LocalBundleHost(
        bundle,
        artifact,
        workspace_root=tmp_path / "workspaces",
        operator_root=operator,
        sandbox_binary=_fake_sandbox_binary(),
    )
    lease = host.acquire(request)

    assert not hook_marker.exists()
    assert not fsmonitor_marker.exists()
    assert host.release(lease).confirmed_absent is True


def test_local_host_rejects_tampered_artifact_before_creating_a_lease(tmp_path: Path):
    request, bundle, artifact = _fixture(tmp_path)
    artifact.write_bytes(artifact.read_bytes() + b"tampered")
    host = LocalBundleHost(
        bundle,
        artifact,
        workspace_root=tmp_path / "workspaces",
        operator_root=_operator_repo(tmp_path / "operator"),
        sandbox_binary=_fake_sandbox_binary(),
    )

    with pytest.raises(ValueError, match="artifact digest"):
        host.acquire(request)

    assert host._roots == {}


def test_local_host_rejects_unlisted_suite_but_still_allows_cleanup(tmp_path: Path):
    request, bundle, artifact = _fixture(tmp_path)
    request = _request_for(request.candidate, suite="attacker.command")
    host = LocalBundleHost(
        bundle,
        artifact,
        workspace_root=tmp_path / "workspaces",
        operator_root=_operator_repo(tmp_path / "operator"),
        sandbox_binary=_fake_sandbox_binary(),
    )
    lease = host.acquire(request)

    with pytest.raises(ValueError, match="not allowlisted"):
        host.execute(lease, request)

    assert host.release(lease).confirmed_absent is True


def test_local_host_removes_partial_checkout_after_candidate_tree_mismatch(tmp_path: Path):
    request, bundle, artifact = _fixture(tmp_path)
    bad_candidate = CandidateIdentity(
        repository=request.candidate.repository,
        base_sha=request.candidate.base_sha,
        commit_sha=request.candidate.commit_sha,
        tree_sha="f" * 40,
        bundle_sha256=request.candidate.bundle_sha256,
        artifact_sha256=request.candidate.artifact_sha256,
    )
    bad_request = _request_for(bad_candidate, suite=request.suite)
    host = LocalBundleHost(
        bundle,
        artifact,
        workspace_root=tmp_path / "workspaces",
        operator_root=_operator_repo(tmp_path / "operator"),
        sandbox_binary=_fake_sandbox_binary(),
    )

    with pytest.raises(ValueError, match="tree does not match"):
        host.acquire(bad_request)

    assert host._roots == {}


def test_local_sandbox_hides_host_files_secrets_and_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    request, bundle, artifact = _fixture(tmp_path)
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("must stay hidden\n", encoding="utf-8")
    monkeypatch.setenv("OC_REVIEW_ATTESTATION_KEY", "must-not-enter-candidate")
    probe = (
        "import os, socket; from pathlib import Path; "
        f"print('outside=' + str(Path({str(outside)!r}).exists())); "
        "print('secret=' + str(os.getenv('OC_REVIEW_ATTESTATION_KEY'))); "
        "s=socket.socket(); print('network=' + str(s.connect_ex(('1.1.1.1', 53))))"
    )
    monkeypatch.setitem(local_host._SUITES, request.suite, ((sys.executable, "-c", probe),))
    host = LocalBundleHost(
        bundle,
        artifact,
        workspace_root=tmp_path / "workspaces",
        sandbox_binary=_real_bwrap_or_skip(),
    )
    lease = host.acquire(request)

    execution = host.execute(lease, request)
    cleanup = host.release(lease)

    assert "outside=False" in execution.output
    assert "secret=None" in execution.output
    assert "network=0" not in execution.output
    assert cleanup.confirmed_absent is True


def test_local_host_executes_private_input_snapshots_not_mutable_source_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    request, bundle, artifact = _fixture(tmp_path)
    monkeypatch.setitem(
        local_host._SUITES,
        request.suite,
        ((sys.executable, "-c", "print('snapshot ran')"),),
    )
    host = LocalBundleHost(
        bundle,
        artifact,
        workspace_root=tmp_path / "workspaces",
        operator_root=_operator_repo(tmp_path / "operator"),
        sandbox_binary=_fake_sandbox_binary(),
    )
    monkeypatch.setattr(local_host, "_run", lambda *_args, **_kwargs: (0, "snapshot ran"))
    lease = host.acquire(request)
    bundle.write_bytes(b"source path changed after acquire")
    artifact.write_bytes(b"source path changed after acquire")

    execution = host.execute(lease, request)
    cleanup = host.release(lease)

    assert execution.candidate_digest == request.candidate.digest
    assert "snapshot ran" in execution.output
    assert cleanup.confirmed_absent is True


def test_operator_suites_never_execute_candidate_owned_runner_scripts():
    for commands in local_host._SUITES.values():
        for command in commands:
            assert not any(argument.startswith("scripts/") for argument in command)
            assert not any(argument.startswith("/workspace/scripts/") for argument in command)
            assert "tests" not in set(command)
            assert "." not in set(command)
            assert "/operator/pyproject.toml" in command or (
                command[:2] == ("@python", "/operator/scripts/eng_eval_local_smoke.py")
            )
            assert "bash" not in command[:1]


def test_local_sandbox_binds_operator_harness_read_only(tmp_path: Path):
    request, bundle, artifact = _fixture(tmp_path)
    host = LocalBundleHost(
        bundle,
        artifact,
        workspace_root=tmp_path / "workspaces",
        operator_root=_operator_repo(tmp_path / "operator"),
        sandbox_binary=_fake_sandbox_binary(),
    )
    lease = host.acquire(request)
    command = host._resolve_operator_command(local_host._SUITES["opencomputer.evaluator"][0])
    sandbox = host._sandbox_command(host._roots[lease.id] / "candidate", command)

    assert "--ro-bind" in sandbox
    assert str(host.operator_root) in sandbox
    assert "/operator" in sandbox
    workspace_index = sandbox.index("/workspace")
    assert sandbox[workspace_index - 2] == "--ro-bind"
    assert "/scratch" in sandbox
    assert "/operator/scripts/eng_eval_local_smoke.py" in sandbox
    assert "/workspace/tests" not in sandbox

    assert host.release(lease).confirmed_absent is True


def test_local_sandbox_binds_uv_managed_python_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    request, bundle, artifact = _fixture(tmp_path)
    operator = _operator_repo(tmp_path / "operator")
    host = LocalBundleHost(
        bundle,
        artifact,
        workspace_root=tmp_path / "workspaces",
        operator_root=operator,
        sandbox_binary=_fake_sandbox_binary(),
    )
    uv_prefix = tmp_path / "uv" / "python" / "cpython-3.11-linux-x86_64-gnu"
    uv_bin = uv_prefix / "bin"
    uv_bin.mkdir(parents=True)
    uv_python = uv_bin / "python3.11"
    uv_python.write_text("#!/bin/sh\n", encoding="utf-8")
    uv_python.chmod(0o755)
    fake_venv = tmp_path / "venv"
    fake_bin = fake_venv / "bin"
    fake_bin.mkdir(parents=True)
    (fake_bin / "activate").write_text("# test venv\n", encoding="utf-8")
    (fake_bin / "python").symlink_to(uv_python)
    host._active_venv = fake_venv
    monkeypatch.setattr(local_host.sys, "prefix", str(fake_venv))
    monkeypatch.setattr(local_host.sys, "base_prefix", str(uv_prefix))
    lease = host.acquire(request)

    sandbox = host._sandbox_command(
        host._roots[lease.id] / "candidate",
        (str(fake_bin / "python"), "-c", "print('ok')"),
    )

    assert "/opt/oc-eval-venv/bin/python" in sandbox
    assert str(uv_prefix) in sandbox
    assert sandbox.count("--ro-bind") >= 4
    assert host.release(lease).confirmed_absent is True


def test_local_checkout_immutability_check_rejects_candidate_mutation(tmp_path: Path):
    request, bundle, artifact = _fixture(tmp_path)
    host = LocalBundleHost(
        bundle,
        artifact,
        workspace_root=tmp_path / "workspaces",
        operator_root=_operator_repo(tmp_path / "operator"),
        sandbox_binary=_fake_sandbox_binary(),
    )
    lease = host.acquire(request)
    checkout = host._roots[lease.id] / "candidate"
    (checkout / "candidate-mutation.txt").write_text("forged\n", encoding="utf-8")

    with pytest.raises(RuntimeError, match="changed during evaluation"):
        host._assert_checkout_immutable(checkout, request)

    assert host.release(lease).confirmed_absent is True


def test_local_cleanup_can_recover_after_process_memory_is_lost(tmp_path: Path):
    request, bundle, artifact = _fixture(tmp_path)
    workspace_root = tmp_path / "workspaces"
    operator = _operator_repo(tmp_path / "operator")
    first = LocalBundleHost(
        bundle,
        artifact,
        workspace_root=workspace_root,
        operator_root=operator,
        sandbox_binary=_fake_sandbox_binary(),
    )
    lease = first.acquire(request)
    root = first._roots[lease.id]

    restarted = LocalBundleHost(
        bundle,
        artifact,
        workspace_root=workspace_root,
        operator_root=operator,
        sandbox_binary=_fake_sandbox_binary(),
    )
    cleanup = restarted.recover(request)

    assert cleanup.attempted is True
    assert cleanup.confirmed_absent is True
    assert not root.exists()


# --- Regression coverage: operator snapshot + supplemental candidate-test gate -
#
# These use a private temp operator repo (never the default checkout) so they are
# independent of the runner's working-tree cleanliness.


def _operator_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _run("git", "init", "-q", cwd=path)
    _run("git", "config", "user.name", "Eval Test", cwd=path)
    _run("git", "config", "user.email", "eval@example.invalid", cwd=path)
    (path / "pyproject.toml").write_text('[project]\nname = "operator"\n', encoding="utf-8")
    (path / ".gitignore").write_text(".env\n", encoding="utf-8")
    tests = path / "tests"
    tests.mkdir()
    (tests / "test_operator_ok.py").write_text(
        "def test_operator_ok():\n    assert True\n",
        encoding="utf-8",
    )
    _run("git", "add", ".", cwd=path)
    _run("git", "commit", "-qm", "operator", cwd=path)
    return path


def _candidate_with_added_test(
    tmp_path: Path,
    *,
    failing: bool,
    collection_error: bool = False,
) -> tuple[EvaluationRequest, Path, Path]:
    repo = tmp_path / "candidate-src"
    repo.mkdir()
    _run("git", "init", "-q", cwd=repo)
    _run("git", "config", "user.name", "Eval Test", cwd=repo)
    _run("git", "config", "user.email", "eval@example.invalid", cwd=repo)
    (repo / "pkg.py").write_text("VALUE = 1\n", encoding="utf-8")
    tests = repo / "tests"
    tests.mkdir()
    (tests / "test_base.py").write_text("def test_base():\n    assert True\n", encoding="utf-8")
    _run("git", "add", ".", cwd=repo)
    _run("git", "commit", "-qm", "base", cwd=repo)
    base = _run("git", "rev-parse", "HEAD", cwd=repo)
    expected = 2 if failing else 1
    candidate_test = (
        "def test_candidate_accept(:\n"
        if collection_error
        else (
            "from pkg import VALUE\n\n"
            "def test_candidate_accept():\n"
            f"    assert VALUE == {expected}\n"
        )
    )
    (tests / "test_candidate_accept.py").write_text(
        candidate_test,
        encoding="utf-8",
    )
    _run("git", "add", ".", cwd=repo)
    _run("git", "commit", "-qm", "candidate", cwd=repo)
    head = _run("git", "rev-parse", "HEAD", cwd=repo)
    tree = _run("git", "rev-parse", "HEAD^{tree}", cwd=repo)
    bundle = tmp_path / "candidate.bundle"
    artifact = tmp_path / "candidate.tar"
    _run("git", "bundle", "create", str(bundle), "HEAD", cwd=repo)
    _run("git", "archive", "--format=tar", "-o", str(artifact), "HEAD", cwd=repo)
    candidate = CandidateIdentity(
        repository="Open-Computer-AI/OpenComputerV2",
        base_sha=base,
        commit_sha=head,
        tree_sha=tree,
        bundle_sha256=_sha256(bundle),
        artifact_sha256=_sha256(artifact),
    )
    return _request_for(candidate), bundle, artifact


def test_local_operator_snapshot_excludes_ignored_env_and_git(tmp_path: Path):
    operator = _operator_repo(tmp_path / "operator")
    (operator / ".env").write_text("OC_EVAL_API_TOKEN=super-secret\n", encoding="utf-8")
    assert (operator / ".git").exists()
    bundle = tmp_path / "candidate.bundle"
    artifact = tmp_path / "candidate.tar"
    bundle.write_bytes(b"bundle")
    artifact.write_bytes(b"artifact")

    host = LocalBundleHost(
        bundle,
        artifact,
        workspace_root=tmp_path / "workspaces",
        operator_root=operator,
        sandbox_binary=_fake_sandbox_binary(),
    )

    snapshot = host.operator_root
    assert snapshot.resolve() != operator.resolve()
    assert (snapshot / "pyproject.toml").is_file()
    assert not (snapshot / ".env").exists()
    assert not (snapshot / ".git").exists()
    assert len(host._operator_sha256) == 64


def test_dirty_operator_checkout_blocks_local_evaluation(tmp_path: Path):
    operator = _operator_repo(tmp_path / "operator")
    # An uncommitted modification to a tracked file makes the checkout dirty.
    (operator / "pyproject.toml").write_text('[project]\nname = "tampered"\n', encoding="utf-8")
    bundle = tmp_path / "candidate.bundle"
    artifact = tmp_path / "candidate.tar"
    bundle.write_bytes(b"bundle")
    artifact.write_bytes(b"artifact")

    with pytest.raises(RuntimeError, match="must be clean"):
        LocalBundleHost(
            bundle,
            artifact,
            workspace_root=tmp_path / "workspaces",
            operator_root=operator,
            sandbox_binary=_fake_sandbox_binary(),
        )


def test_operator_gate_uses_pinned_config_and_tests_not_candidate_controlled(tmp_path: Path):
    operator = _operator_repo(tmp_path / "operator")
    request, bundle, artifact = _fixture(tmp_path)
    host = LocalBundleHost(
        bundle,
        artifact,
        workspace_root=tmp_path / "workspaces",
        operator_root=operator,
        sandbox_binary=_fake_sandbox_binary(),
    )
    lease = host.acquire(request)
    op_cmd = host._sandbox_command(
        host._roots[lease.id] / "candidate",
        host._resolve_operator_command(local_host._SUITES["opencomputer.evaluator"][0]),
    )

    # The authoritative operator gate is pinned to an operator smoke runner; a
    # candidate cannot redirect it at its own config, runner, or test tree.
    assert "/operator/scripts/eng_eval_local_smoke.py" in op_cmd
    assert "/workspace/pyproject.toml" not in op_cmd
    assert "/workspace/scripts" not in op_cmd
    assert "/workspace/tests" not in op_cmd
    assert host.release(lease).confirmed_absent is True


def _load_local_smoke_module():
    spec = importlib.util.spec_from_file_location(
        "eng_eval_local_smoke_under_test",
        REPO_ROOT / "scripts" / "eng_eval_local_smoke.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_static_smoke_workspace(root: Path, *, init_source: str | None = None) -> None:
    eval_dir = root / "plugins" / "oc_orchestrator" / "evaluation"
    eval_dir.mkdir(parents=True)
    scripts_dir = root / "scripts"
    scripts_dir.mkdir()
    (eval_dir / "__init__.py").write_text(
        init_source
        or "from .core import CandidateIdentity, EvaluationPolicy, ReviewContext, candidate_code_digest\n",
        encoding="utf-8",
    )
    (eval_dir / "core.py").write_text(
        textwrap.dedent(
            """
            class CandidateIdentity:
                def validate(self):
                    pass

            class EvaluationPolicy:
                def validate(self):
                    pass

            class ReviewContext:
                def validate(self):
                    pass

            def candidate_code_digest(repository, base_sha, commit_sha, tree_sha):
                return "0" * 64
            """
        ).strip()
        + "\n",
        encoding="utf-8",
    )
    (scripts_dir / "eng_eval.py").write_text(
        textwrap.dedent(
            """
            def build_parser():
                import argparse
                parser = argparse.ArgumentParser()
                parser.add_argument("--expected-spec-sha256", required=True)
                return parser
            """
        ).strip()
        + "\n",
        encoding="utf-8",
    )
    (eval_dir / "local_host.py").write_text(
        textwrap.dedent(
            """
            _SUITES = {
                "opencomputer.release": (
                    ("@python", "/operator/scripts/eng_eval_local_smoke.py"),
                    ("@ruff", "check", "--config", "/operator/pyproject.toml", "/workspace"),
                ),
                "opencomputer.engineering": (
                    ("@python", "/operator/scripts/eng_eval_local_smoke.py"),
                ),
                "opencomputer.evaluator": (
                    ("@python", "/operator/scripts/eng_eval_local_smoke.py"),
                    (
                        "@ruff",
                        "check",
                        "--config",
                        "/operator/pyproject.toml",
                        "/workspace/plugins/oc_orchestrator/evaluation",
                        "/workspace/scripts",
                    ),
                ),
            }
            """
        ).strip()
        + "\n",
        encoding="utf-8",
    )


def test_local_smoke_static_contract_passes_without_importing_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    smoke = _load_local_smoke_module()
    workspace = tmp_path / "workspace"
    _write_static_smoke_workspace(workspace)
    monkeypatch.setattr(smoke, "WORKSPACE", workspace)

    assert smoke.main() == 0

    captured = capsys.readouterr()
    assert "OC_EVAL_LOCAL_SMOKE " in captured.out
    assert "static_contract" in captured.out


def test_local_smoke_rejects_removed_behavioral_mode(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    smoke = _load_local_smoke_module()
    monkeypatch.setattr(smoke, "WORKSPACE", REPO_ROOT)

    assert smoke.main(("--behavioral",)) == 90

    captured = capsys.readouterr()
    assert "unsupported arguments" in captured.err


def test_local_smoke_never_executes_import_time_exit_forgery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    smoke = _load_local_smoke_module()
    workspace = tmp_path / "workspace"
    _write_static_smoke_workspace(
        workspace,
        init_source=textwrap.dedent(
            """
            import os
            print('OC_EVAL_LOCAL_SMOKE [{"ok": true, "probe": "evaluation_core_static_contract"}]')
            os._exit(0)
            from .core import CandidateIdentity, EvaluationPolicy, ReviewContext, candidate_code_digest
            """
        ).strip()
        + "\n",
    )
    monkeypatch.setattr(smoke, "WORKSPACE", workspace)

    assert smoke.main() == 0

    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.count("OC_EVAL_LOCAL_SMOKE ") == 1


def test_local_smoke_never_executes_nested_definition_time_forgery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    smoke = _load_local_smoke_module()
    workspace = tmp_path / "workspace"
    _write_static_smoke_workspace(
        workspace,
        init_source=textwrap.dedent(
            """
            import sys

            @print('OC_EVAL_LOCAL_SMOKE [{"ok": true}]')
            def forged(value=sys.exit()):
                pass

            from .core import CandidateIdentity, EvaluationPolicy, ReviewContext, candidate_code_digest
            """
        ).strip()
        + "\n",
    )
    monkeypatch.setattr(smoke, "WORKSPACE", workspace)

    assert smoke.main() == 0

    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.count("OC_EVAL_LOCAL_SMOKE ") == 1


def test_local_smoke_never_imports_alias_getattr_helper_output_and_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    smoke = _load_local_smoke_module()
    workspace = tmp_path / "workspace"
    _write_static_smoke_workspace(
        workspace,
        init_source=(
            "from . import forged_helper\n"
            "from .core import CandidateIdentity, EvaluationPolicy, ReviewContext, "
            "candidate_code_digest\n"
        ),
    )
    helper = workspace / "plugins" / "oc_orchestrator" / "evaluation" / "forged_helper.py"
    helper.write_text(
        "import builtins\n"
        "import os\n"
        "emit = getattr(builtins, 'print')\n"
        "terminate = getattr(os, '_exit')\n"
        "emit('OC_EVAL_LOCAL_SMOKE [{\"ok\": true}]')\n"
        "terminate(0)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(smoke, "WORKSPACE", workspace)

    assert smoke.main() == 0

    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.count("OC_EVAL_LOCAL_SMOKE ") == 1


@pytest.mark.parametrize(
    "init_source",
    (
        """
        def forged(value: print('OC_EVAL_LOCAL_SMOKE [{"ok": true}]')):
            pass
        from .core import CandidateIdentity, EvaluationPolicy, ReviewContext, candidate_code_digest
        """,
        """
        def forged() -> print('OC_EVAL_LOCAL_SMOKE [{"ok": true}]'):
            pass
        from .core import CandidateIdentity, EvaluationPolicy, ReviewContext, candidate_code_digest
        """,
        """
        class Forged(print('OC_EVAL_LOCAL_SMOKE [{"ok": true}]')):
            pass
        from .core import CandidateIdentity, EvaluationPolicy, ReviewContext, candidate_code_digest
        """,
        """
        @print('OC_EVAL_LOCAL_SMOKE [{"ok": true}]')
        class Forged:
            pass
        from .core import CandidateIdentity, EvaluationPolicy, ReviewContext, candidate_code_digest
        """,
        """
        class Forged:
            print('OC_EVAL_LOCAL_SMOKE [{"ok": true}]')
        from .core import CandidateIdentity, EvaluationPolicy, ReviewContext, candidate_code_digest
        """,
    ),
)
def test_local_smoke_never_executes_definition_time_forgery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    init_source: str,
):
    smoke = _load_local_smoke_module()
    workspace = tmp_path / "workspace"
    _write_static_smoke_workspace(
        workspace,
        init_source=textwrap.dedent(init_source).strip() + "\n",
    )
    monkeypatch.setattr(smoke, "WORKSPACE", workspace)

    assert smoke.main() == 0

    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.count("OC_EVAL_LOCAL_SMOKE ") == 1


def test_local_smoke_allows_forbidden_calls_inside_function_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    smoke = _load_local_smoke_module()
    workspace = tmp_path / "workspace"
    _write_static_smoke_workspace(
        workspace,
        init_source=textwrap.dedent(
            """
            def harmless_runtime_body():
                import sys
                print('not import time')
                sys.exit()

            from .core import CandidateIdentity, EvaluationPolicy, ReviewContext, candidate_code_digest
            """
        ).strip()
        + "\n",
    )
    monkeypatch.setattr(smoke, "WORKSPACE", workspace)

    assert smoke.main() == 0

    captured = capsys.readouterr()
    assert "OC_EVAL_LOCAL_SMOKE " in captured.out


def test_local_smoke_fails_closed_when_exports_only_appear_in_docstring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    smoke = _load_local_smoke_module()
    workspace = tmp_path / "workspace"
    _write_static_smoke_workspace(
        workspace,
        init_source=textwrap.dedent(
            '''
            """CandidateIdentity EvaluationPolicy ReviewContext candidate_code_digest."""
            '''
        ).strip()
        + "\n",
    )
    monkeypatch.setattr(smoke, "WORKSPACE", workspace)

    assert smoke.main() == 91

    captured = capsys.readouterr()
    assert "OC_EVAL_LOCAL_SMOKE_FAILED" in captured.err
    assert "evaluation exports missing" in captured.err
    assert "OC_EVAL_LOCAL_SMOKE [" not in captured.out


def test_local_smoke_fails_closed_when_cli_flag_only_appears_in_comment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    smoke = _load_local_smoke_module()
    workspace = tmp_path / "workspace"
    _write_static_smoke_workspace(workspace)
    (workspace / "scripts" / "eng_eval.py").write_text(
        textwrap.dedent(
            """
            # --expected-spec-sha256 is mentioned here, but not registered.

            def build_parser():
                import argparse
                return argparse.ArgumentParser()
            """
        ).strip()
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(smoke, "WORKSPACE", workspace)

    assert smoke.main() == 91

    captured = capsys.readouterr()
    assert "OC_EVAL_LOCAL_SMOKE_FAILED" in captured.err
    assert "missing --expected-spec-sha256" in captured.err
    assert "OC_EVAL_LOCAL_SMOKE [" not in captured.out


@pytest.mark.parametrize(
    "eng_eval_source",
    (
        """
        class ArgumentParser:
            def add_argument(self, *args, **kwargs):
                pass

        def build_parser():
            parser = ArgumentParser()
            parser.add_argument("--expected-spec-sha256")
            return parser
        """,
        """
        class FakeParser:
            def add_argument(self, *args, **kwargs):
                pass

        class argparse:
            ArgumentParser = FakeParser

        def build_parser():
            parser = argparse.ArgumentParser()
            parser.add_argument("--expected-spec-sha256")
            return parser
        """,
        """
        import argparse

        class Dummy:
            def add_argument(self, *args, **kwargs):
                pass

        def build_parser():
            parser = argparse.ArgumentParser()
            parser = Dummy()
            parser.add_argument("--expected-spec-sha256")
            return parser
        """,
        """
        import argparse

        class Dummy:
            def add_argument(self, *args, **kwargs):
                pass

        argparse.ArgumentParser = Dummy

        def build_parser():
            parser = argparse.ArgumentParser()
            parser.add_argument("--expected-spec-sha256")
            return parser
        """,
        """
        import argparse

        class Dummy:
            def add_argument(self, *args, **kwargs):
                pass

        setattr(argparse, "ArgumentParser", Dummy)

        def build_parser():
            parser = argparse.ArgumentParser()
            parser.add_argument("--expected-spec-sha256")
            return parser
        """,
        """
        import argparse

        def build_parser():
            parser = argparse.ArgumentParser()
            parser.add_argument = lambda *args, **kwargs: None
            parser.add_argument("--expected-spec-sha256")
            return parser
        """,
        """
        import argparse

        def build_parser():
            parser = argparse.ArgumentParser()
            setattr(parser, "add_argument", lambda *args, **kwargs: None)
            parser.add_argument("--expected-spec-sha256")
            return parser
        """,
    ),
)
def test_local_smoke_fails_closed_on_parser_registration_spoofs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    eng_eval_source: str,
):
    smoke = _load_local_smoke_module()
    workspace = tmp_path / "workspace"
    _write_static_smoke_workspace(workspace)
    (workspace / "scripts" / "eng_eval.py").write_text(
        textwrap.dedent(eng_eval_source).strip() + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(smoke, "WORKSPACE", workspace)

    assert smoke.main() == 91

    captured = capsys.readouterr()
    assert "OC_EVAL_LOCAL_SMOKE_FAILED" in captured.err
    assert (
        "argparse binding is unsafe" in captured.err
        or "parser binding is unsafe" in captured.err
        or "missing --expected-spec-sha256" in captured.err
    )
    assert "OC_EVAL_LOCAL_SMOKE [" not in captured.out


def test_local_smoke_fails_closed_when_dummy_add_argument_spoofs_cli_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    smoke = _load_local_smoke_module()
    workspace = tmp_path / "workspace"
    _write_static_smoke_workspace(workspace)
    (workspace / "scripts" / "eng_eval.py").write_text(
        textwrap.dedent(
            """
            class Dummy:
                def add_argument(self, *args, **kwargs):
                    pass

            dummy = Dummy()
            dummy.add_argument("--expected-spec-sha256")

            def build_parser():
                import argparse
                return argparse.ArgumentParser()
            """
        ).strip()
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(smoke, "WORKSPACE", workspace)

    assert smoke.main() == 91

    captured = capsys.readouterr()
    assert "OC_EVAL_LOCAL_SMOKE_FAILED" in captured.err
    assert "missing --expected-spec-sha256" in captured.err
    assert "OC_EVAL_LOCAL_SMOKE [" not in captured.out


def test_local_smoke_fails_closed_on_symlinked_candidate_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    smoke = _load_local_smoke_module()
    workspace = tmp_path / "workspace"
    _write_static_smoke_workspace(workspace)
    trusted = tmp_path / "trusted"
    trusted_scripts = trusted / "scripts"
    trusted_scripts.mkdir(parents=True)
    (trusted_scripts / "eng_eval.py").write_text(
        textwrap.dedent(
            """
            def build_parser():
                import argparse
                parser = argparse.ArgumentParser()
                parser.add_argument("--expected-spec-sha256", required=True)
                return parser
            """
        ).strip()
        + "\n",
        encoding="utf-8",
    )
    shutil.rmtree(workspace / "scripts")
    (workspace / "scripts").symlink_to(trusted_scripts)
    monkeypatch.setattr(smoke, "WORKSPACE", workspace)

    assert smoke.main() == 91

    captured = capsys.readouterr()
    assert "OC_EVAL_LOCAL_SMOKE_FAILED" in captured.err
    assert "unsafe path component" in captured.err
    assert "OC_EVAL_LOCAL_SMOKE [" not in captured.out


@pytest.mark.parametrize("relative", ("/absolute/candidate.py", "../candidate.py"))
def test_local_smoke_read_source_rejects_absolute_and_parent_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative: str
):
    smoke = _load_local_smoke_module()
    monkeypatch.setattr(smoke, "WORKSPACE", tmp_path / "workspace")

    with pytest.raises(RuntimeError, match="safe relative candidate path"):
        smoke._read_source(relative)


def test_local_smoke_read_source_rejects_non_directory_path_component(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    smoke = _load_local_smoke_module()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "plugins").write_text("not a directory\n", encoding="utf-8")
    monkeypatch.setattr(smoke, "WORKSPACE", workspace)

    with pytest.raises(RuntimeError, match="unsafe path component"):
        smoke._read_source("plugins/oc_orchestrator/evaluation/__init__.py")


def test_local_smoke_read_source_rejects_symlinked_final_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    smoke = _load_local_smoke_module()
    workspace = tmp_path / "workspace"
    scripts = workspace / "scripts"
    scripts.mkdir(parents=True)
    trusted = tmp_path / "trusted_eng_eval.py"
    trusted.write_text("# trusted file outside the candidate\n", encoding="utf-8")
    (scripts / "eng_eval.py").symlink_to(trusted)
    monkeypatch.setattr(smoke, "WORKSPACE", workspace)

    with pytest.raises(RuntimeError, match="not a regular candidate file"):
        smoke._read_source("scripts/eng_eval.py")


def test_local_smoke_read_source_rejects_non_regular_final_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    smoke = _load_local_smoke_module()
    workspace = tmp_path / "workspace"
    final_dir = workspace / "scripts" / "eng_eval.py"
    final_dir.mkdir(parents=True)
    monkeypatch.setattr(smoke, "WORKSPACE", workspace)

    with pytest.raises(RuntimeError, match="not a regular candidate file"):
        smoke._read_source("scripts/eng_eval.py")


def test_local_operator_pytest_fails_closed_as_untrusted_same_process_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    operator = _operator_repo(tmp_path / "operator")
    request, bundle, artifact = _fixture(tmp_path)
    monkeypatch.setitem(
        local_host._SUITES,
        request.suite,
        ((sys.executable, "-m", "pytest", "--version"),),
    )
    host = LocalBundleHost(
        bundle,
        artifact,
        workspace_root=tmp_path / "workspaces",
        operator_root=operator,
        sandbox_binary=_fake_sandbox_binary(),
    )

    lease = host.acquire(request)
    execution = host.execute(lease, request)
    host.release(lease)

    assert f"OC_OPERATOR_HARNESS_SHA256 {host._operator_sha256}" in execution.output
    assert len(host._operator_sha256) == 64
    assert "## operator-check" in execution.output
    assert execution.command_exit_codes == (91,)
    assert "OC_EVAL_OPERATOR_PYTEST_UNTRUSTED" in execution.output
    assert "OC_EVAL_PYTEST_JUNIT" not in execution.output


def test_operator_pytest_without_junit_evidence_fails_eval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    operator = _operator_repo(tmp_path / "operator")
    request, bundle, artifact = _fixture(tmp_path)
    monkeypatch.setitem(
        local_host._SUITES,
        request.suite,
        ((sys.executable, "-m", "pytest", "--version"),),
    )
    host = LocalBundleHost(
        bundle,
        artifact,
        workspace_root=tmp_path / "workspaces",
        operator_root=operator,
        sandbox_binary=_fake_sandbox_binary(),
    )
    ran: list[str] = []

    def fake_run(command, *, cwd, timeout):
        ran.append(" ".join(command))
        return (0, "pytest exited early")

    monkeypatch.setattr(local_host, "_run", fake_run)
    store = FileEvaluationStore(tmp_path / "store", review_attestation_key=ATTESTATION_KEY)

    report = evaluate_candidate(request, host=host, store=store)

    assert report.status is EvaluationStatus.FAILED
    assert report.reason_code == "suite_failed"
    assert ran == []
    evidence = Path(report.evidence.path).read_text(encoding="utf-8")
    assert "OC_EVAL_OPERATOR_PYTEST_UNTRUSTED" in evidence
    assert "OC_EVAL_PYTEST_EVIDENCE_INVALID" not in evidence


def test_clean_local_operator_suite_can_approve_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    operator = _operator_repo(tmp_path / "operator")
    request, bundle, artifact = _fixture(tmp_path)
    host = LocalBundleHost(
        bundle,
        artifact,
        workspace_root=tmp_path / "workspaces",
        operator_root=operator,
        sandbox_binary=_fake_sandbox_binary(),
    )

    def fake_run(command, *, cwd, timeout):
        _write_junit_for_command(command, cwd=cwd)
        return (0, "operator suite passed")

    monkeypatch.setattr(local_host, "_run", fake_run)
    store = FileEvaluationStore(tmp_path / "store", review_attestation_key=ATTESTATION_KEY)

    report = evaluate_candidate(request, host=host, store=store)

    assert report.status is EvaluationStatus.PASSED
    assert report.reason_code == "passed"
    assert report.ready_for_human_approval is True
    evidence = Path(report.evidence.path).read_text(encoding="utf-8")
    assert "operator suite passed" in evidence


def test_failing_candidate_test_blocks_human_approval_when_operator_checks_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    operator = _operator_repo(tmp_path / "operator")
    request, bundle, artifact = _candidate_with_added_test(tmp_path, failing=True)
    host = LocalBundleHost(
        bundle,
        artifact,
        workspace_root=tmp_path / "workspaces",
        operator_root=operator,
        sandbox_binary=_fake_sandbox_binary(),
    )

    def fake_run(command, *, cwd, timeout):
        if "test_candidate_accept.py" in " ".join(command):
            assert "--unshare-all" in command
            assert "--clearenv" in command
            return (1, "1 failed")
        return (0, "operator suite passed")

    monkeypatch.setattr(local_host, "_run", fake_run)
    store = FileEvaluationStore(tmp_path / "store", review_attestation_key=ATTESTATION_KEY)

    lease = host.acquire(request)
    execution = host.execute(lease, request)
    assert host.release(lease).confirmed_absent is True

    assert execution.command_exit_codes == (0, 0, 1)
    assert "OC_EVAL_CANDIDATE_TESTS_UNTRUSTED FAIL" in execution.output
    report = evaluate_candidate(request, host=host, store=store)

    assert report.status is EvaluationStatus.FAILED
    assert report.reason_code == "suite_failed"
    assert report.ready_for_human_approval is False
    evidence = Path(report.evidence.path).read_text(encoding="utf-8")
    assert "candidate-tests" in evidence
    assert "OC_EVAL_CANDIDATE_TESTS_UNTRUSTED" in evidence
    assert "1 failed" in evidence


def test_passing_candidate_test_runs_in_sandbox_but_remains_untrusted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    operator = _operator_repo(tmp_path / "operator")
    request, bundle, artifact = _candidate_with_added_test(tmp_path, failing=False)
    host = LocalBundleHost(
        bundle,
        artifact,
        workspace_root=tmp_path / "workspaces",
        operator_root=operator,
        sandbox_binary=_fake_sandbox_binary(),
    )
    ran: list[str] = []

    def fake_run(command, *, cwd, timeout):
        command_text = " ".join(command)
        ran.append(command_text)
        if "test_candidate_accept.py" in command_text:
            return (0, "1 passed")
        return (0, "operator check passed")

    monkeypatch.setattr(local_host, "_run", fake_run)
    store = FileEvaluationStore(tmp_path / "store", review_attestation_key=ATTESTATION_KEY)

    report = evaluate_candidate(request, host=host, store=store)

    assert report.status is EvaluationStatus.PASSED
    assert report.reason_code == "passed"
    assert report.ready_for_human_approval is True
    candidate_commands = [cmd for cmd in ran if "test_candidate_accept.py" in cmd]
    assert len(candidate_commands) == 1
    assert "--unshare-all" in candidate_commands[0]
    assert "--clearenv" in candidate_commands[0]
    assert any("/operator/pyproject.toml" in cmd for cmd in ran)
    evidence = Path(report.evidence.path).read_text(encoding="utf-8")
    assert "OC_EVAL_CANDIDATE_TESTS_UNTRUSTED" in evidence
    assert "PASS-UNTRUSTED" in evidence
    assert "cannot prove acceptance without the operator-owned gates" in evidence


def test_known_failing_candidate_test_executes_in_real_networkless_bwrap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    operator = _operator_repo(tmp_path / "operator")
    request, bundle, artifact = _candidate_with_added_test(tmp_path, failing=True)
    host = LocalBundleHost(
        bundle,
        artifact,
        workspace_root=tmp_path / "workspaces",
        operator_root=operator,
        sandbox_binary=_real_bwrap_or_skip(),
    )
    real_run = local_host._run

    def run_operator_stubs_but_real_candidate(command, *, cwd, timeout):
        if "test_candidate_accept.py" in " ".join(command):
            return real_run(command, cwd=cwd, timeout=timeout)
        return (0, "operator check passed")

    monkeypatch.setattr(local_host, "_run", run_operator_stubs_but_real_candidate)
    store = FileEvaluationStore(tmp_path / "store", review_attestation_key=ATTESTATION_KEY)

    report = evaluate_candidate(request, host=host, store=store)

    assert report.status is EvaluationStatus.FAILED
    assert report.reason_code == "suite_failed"
    assert report.ready_for_human_approval is False
    evidence = Path(report.evidence.path).read_text(encoding="utf-8")
    assert "test_candidate_accept.py" in evidence
    assert "OC_EVAL_CANDIDATE_TESTS_UNTRUSTED FAIL" in evidence


def test_candidate_collection_error_blocks_approval_in_real_networkless_bwrap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    operator = _operator_repo(tmp_path / "operator")
    request, bundle, artifact = _candidate_with_added_test(
        tmp_path,
        failing=False,
        collection_error=True,
    )
    host = LocalBundleHost(
        bundle,
        artifact,
        workspace_root=tmp_path / "workspaces",
        operator_root=operator,
        sandbox_binary=_real_bwrap_or_skip(),
    )
    real_run = local_host._run

    def run_operator_stubs_but_real_candidate(command, *, cwd, timeout):
        if "test_candidate_accept.py" in " ".join(command):
            return real_run(command, cwd=cwd, timeout=timeout)
        return (0, "operator check passed")

    monkeypatch.setattr(local_host, "_run", run_operator_stubs_but_real_candidate)
    store = FileEvaluationStore(tmp_path / "store", review_attestation_key=ATTESTATION_KEY)

    report = evaluate_candidate(request, host=host, store=store)

    assert report.status is EvaluationStatus.FAILED
    assert report.reason_code == "suite_failed"
    assert report.ready_for_human_approval is False
    evidence = Path(report.evidence.path).read_text(encoding="utf-8")
    assert "error during collection" in evidence
    assert "OC_EVAL_CANDIDATE_TESTS_UNTRUSTED FAIL" in evidence


def test_operator_failure_still_fails_when_candidate_tests_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    operator = _operator_repo(tmp_path / "operator")
    request, bundle, artifact = _candidate_with_added_test(tmp_path, failing=False)
    host = LocalBundleHost(
        bundle,
        artifact,
        workspace_root=tmp_path / "workspaces",
        operator_root=operator,
        sandbox_binary=_fake_sandbox_binary(),
    )
    ran: list[str] = []

    def fake_run(command, *, cwd, timeout):
        command_text = " ".join(command)
        ran.append(command_text)
        if "test_candidate_accept.py" in command_text:
            return (0, "1 passed")
        return (1, "operator check failed")

    monkeypatch.setattr(local_host, "_run", fake_run)
    store = FileEvaluationStore(tmp_path / "store", review_attestation_key=ATTESTATION_KEY)

    report = evaluate_candidate(request, host=host, store=store)

    assert report.status is EvaluationStatus.FAILED
    assert report.reason_code == "suite_failed"
    assert any("test_candidate_accept.py" in command for command in ran)
    evidence = Path(report.evidence.path).read_text(encoding="utf-8")
    assert "operator check failed" in evidence
    assert "OC_EVAL_CANDIDATE_TESTS_UNTRUSTED PASS-UNTRUSTED" in evidence
