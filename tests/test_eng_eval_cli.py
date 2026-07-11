from __future__ import annotations

import base64
import json
import subprocess
from dataclasses import asdict
from pathlib import Path

import pytest

from plugins.oc_orchestrator.evaluation import (
    CandidateIdentity,
    EvaluationPolicy,
    EvaluationRequest,
    ReviewContext,
    build_review_receipt,
    candidate_code_digest,
)
from scripts.eng_eval import _remote_host, build_parser, load_review_receipt, prepare_candidate_inputs
from scripts.eng_review_workflow import ReviewRuntime


ATTESTATION_KEY = base64.urlsafe_b64encode(b"eng-eval-cli-attestation-key-32bytes").decode()


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ("git", *args),
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout.strip()


def _repo(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Eval Test")
    _git(repo, "config", "user.email", "eval@example.invalid")
    _git(repo, "remote", "add", "oc-org", "git@github.com:Open-Computer-AI/OpenComputerV2.git")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "base.txt")
    _git(repo, "commit", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "candidate.txt").write_text("candidate\n", encoding="utf-8")
    _git(repo, "add", "candidate.txt")
    _git(repo, "commit", "-qm", "candidate")
    return repo, base, _git(repo, "rev-parse", "HEAD")


def _context() -> ReviewContext:
    return ReviewContext(
        repository="Open-Computer-AI/OpenComputerV2",
        spec_path="SPEC.md",
        spec_sha256="6" * 64,
        candidate_manifest_sha256="7" * 64,
        workflow_sha256="8" * 64,
        model="claude-opus-4-8",
        evaluation_suite="opencomputer.engineering",
    )


def test_trusted_cli_generates_bundle_and_artifact_from_clean_exact_git_candidate(tmp_path: Path):
    repo, base, head = _repo(tmp_path)

    candidate, bundle, artifact = prepare_candidate_inputs(
        repo=repo,
        repository="Open-Computer-AI/OpenComputerV2",
        base=base,
        head=head,
        destination=tmp_path / "inputs",
    )

    assert candidate.base_sha == base
    assert candidate.commit_sha == head
    assert candidate.tree_sha == _git(repo, "rev-parse", "HEAD^{tree}")
    assert bundle.is_file() and artifact.is_file()
    assert bundle.stat().st_mode & 0o077 == 0
    assert artifact.stat().st_mode & 0o077 == 0
    verify = subprocess.run(
        ("git", "bundle", "verify", str(bundle)),
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert verify.returncode == 0, verify.stderr


def test_trusted_cli_refuses_dirty_candidate(tmp_path: Path):
    repo, base, head = _repo(tmp_path)
    (repo / "untracked-secret.txt").write_text("must not be packaged\n", encoding="utf-8")

    with pytest.raises(ValueError, match="must be clean"):
        prepare_candidate_inputs(
            repo=repo,
            repository="Open-Computer-AI/OpenComputerV2",
            base=base,
            head=head,
            destination=tmp_path / "inputs",
        )


def test_trusted_cli_refuses_repository_label_without_matching_git_remote(tmp_path: Path):
    repo, base, head = _repo(tmp_path)

    with pytest.raises(ValueError, match="matching Git remote"):
        prepare_candidate_inputs(
            repo=repo,
            repository="attacker/UnrelatedRepository",
            base=base,
            head=head,
            destination=tmp_path / "inputs",
        )


def test_receipts_must_come_from_owner_only_profile_store(tmp_path: Path):
    home = tmp_path / "profile"
    receipt_root = home / "review-receipts"
    receipt_root.mkdir(parents=True)
    digest = candidate_code_digest(
        "Open-Computer-AI/OpenComputerV2",
        "1" * 40,
        "2" * 40,
        "3" * 40,
    )
    receipt = build_review_receipt(
        kind="review",
        candidate_code_digest=digest,
        context=_context(),
        checks=[{"name": "review", "passed": True, "evidence": "verified"}],
        attestation_key=ATTESTATION_KEY,
    )
    trusted = receipt_root / "review.json"
    trusted.write_text(json.dumps(asdict(receipt)), encoding="utf-8")
    trusted.chmod(0o600)
    outside = tmp_path / "outside.json"
    outside.write_text(trusted.read_text(encoding="utf-8"), encoding="utf-8")
    outside.chmod(0o600)

    assert load_review_receipt(trusted, hermes_home=home, kind="review") == receipt
    with pytest.raises(ValueError, match="profile receipt store"):
        load_review_receipt(outside, hermes_home=home, kind="review")


def test_cli_has_no_caller_supplied_request_bundle_artifact_or_evidence_root_flags():
    help_text = build_parser().format_help()

    for forbidden in ("--request", "--bundle", "--artifact", "--evidence-root"):
        assert forbidden not in help_text
    assert "--expected-spec-sha256" in help_text


# --- Regression coverage: eval API URL is trusted-config only, never caller env
import shutil  # noqa: E402


def _remote_request() -> EvaluationRequest:
    candidate = CandidateIdentity(
        repository="Open-Computer-AI/OpenComputerV2",
        base_sha="1" * 40,
        commit_sha="2" * 40,
        tree_sha="3" * 40,
        bundle_sha256="4" * 64,
        artifact_sha256="5" * 64,
    )
    context = _context()
    return EvaluationRequest(
        run_id="eval-url-001",
        candidate=candidate,
        suite="opencomputer.engineering",
        review_context=context,
        review_receipts=tuple(
            build_review_receipt(
                kind=kind,
                candidate_code_digest=candidate.code_digest,
                context=context,
                checks=[{"name": kind, "passed": True, "evidence": "verified"}],
                attestation_key=ATTESTATION_KEY,
            )
            for kind in ("review", "security")
        ),
        policy=EvaluationPolicy(environment="hetzner", ttl_seconds=900, max_cost_micros=250_000),
    )


def _remote_runtime(tmp_path: Path) -> ReviewRuntime:
    operator = tmp_path / "operator"
    operator.mkdir()
    (operator / "pyproject.toml").write_text('[project]\nname = "operator"\n', encoding="utf-8")
    git = Path(shutil.which("git") or "/usr/bin/git")
    ssh = Path(shutil.which("ssh") or shutil.which("git") or "/usr/bin/ssh")
    scp = Path(shutil.which("scp") or shutil.which("git") or "/usr/bin/scp")
    return ReviewRuntime(
        profile_home=tmp_path,
        operator_root=operator,
        workflow=tmp_path / "workflow.js",
        git_executable=git,
        claude_executable=git,
        bwrap_executable=git,
        ssh_executable=ssh,
        scp_executable=scp,
    )


def test_remote_host_url_comes_only_from_trusted_config_not_caller_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    request = _remote_request()
    runtime = _remote_runtime(tmp_path)
    bundle = tmp_path / "candidate.bundle"
    artifact = tmp_path / "candidate.tar"
    key = tmp_path / "eval-key"
    for path in (bundle, artifact):
        path.write_bytes(b"x")
    key.write_text("private key placeholder", encoding="utf-8")
    key.chmod(0o600)
    base_remote = {
        "enabled": True,
        "api_token_env": "OC_EVAL_API_TOKEN",
        "ssh_key_file_env": "OC_EVAL_SSH_KEY_FILE",
        "ttl_seconds": 1800,
        "max_cost_micros": 250_000,
    }
    monkeypatch.setenv("OC_EVAL_API_TOKEN", "scoped-token")
    monkeypatch.setenv("OC_EVAL_SSH_KEY_FILE", str(key))
    # A hostile caller sets OC_EVAL_API_URL; it must never redirect the token.
    monkeypatch.setenv("OC_EVAL_API_URL", "https://attacker.example")

    # Blank trusted URL -> fail closed; the caller-env URL is ignored.
    with pytest.raises(ValueError, match="required"):
        _remote_host(
            request,
            bundle=bundle,
            artifact=artifact,
            remote={**base_remote, "api_url": ""},
            runtime=runtime,
        )

    # Trusted URL present -> the host uses exactly that, never the attacker env.
    host = _remote_host(
        request,
        bundle=bundle,
        artifact=artifact,
        remote={**base_remote, "api_url": "https://trusted.example"},
        runtime=runtime,
    )
    assert host.api_url == "https://trusted.example"
