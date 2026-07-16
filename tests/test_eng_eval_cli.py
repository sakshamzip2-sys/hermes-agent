from __future__ import annotations

import base64
import json
import os
import subprocess
import tarfile
from dataclasses import asdict
from pathlib import Path

import pytest

from plugins.oc_orchestrator.evaluation import (
    CandidateIdentity,
    ReviewContext,
    build_review_receipt,
    candidate_code_digest,
)
import scripts.eng_eval as eng_eval
from scripts.eng_eval import build_parser, load_review_receipt, prepare_candidate_inputs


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


def test_trusted_cli_ignores_replace_refs_and_inherited_git_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo, base, approved = _repo(tmp_path)
    approved_tree = _git(repo, "--no-replace-objects", "rev-parse", f"{approved}^{{tree}}")
    _git(repo, "--no-replace-objects", "checkout", "-qb", "replacement", base)
    (repo / "candidate.txt").write_text("substituted\n", encoding="utf-8")
    (repo / "substituted.txt").write_text("not approved\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "replacement")
    replacement = _git(repo, "rev-parse", "HEAD")
    _git(repo, "--no-replace-objects", "checkout", "-q", "--detach", approved)
    _git(repo, "replace", approved, replacement)
    assert _git(repo, "show", f"{approved}:candidate.txt") == "substituted"
    hostile_home = tmp_path / "hostile-home"
    hostile_home.mkdir()
    fsmonitor_marker = tmp_path / "eval-fsmonitor-ran"
    fsmonitor = tmp_path / "eval-fsmonitor"
    fsmonitor.write_text(f"#!/bin/sh\ntouch {fsmonitor_marker}\nexit 0\n", encoding="utf-8")
    fsmonitor.chmod(0o755)
    (hostile_home / ".gitconfig").write_text(
        "[core]\n"
        f"\tfsmonitor = {fsmonitor}\n"
        f"\thooksPath = {tmp_path / 'hostile-hooks'}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", os.fspath(hostile_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", os.fspath(hostile_home))
    monkeypatch.setenv("GIT_DIR", os.fspath(tmp_path / "attacker-git-dir"))
    monkeypatch.setenv("GIT_WORK_TREE", os.fspath(tmp_path / "attacker-work-tree"))

    candidate, _bundle, artifact = prepare_candidate_inputs(
        repo=repo,
        repository="Open-Computer-AI/OpenComputerV2",
        base=base,
        head=approved,
        destination=tmp_path / "inputs",
    )

    assert candidate.commit_sha == approved
    assert candidate.tree_sha == approved_tree
    with tarfile.open(artifact, "r:") as archive:
        approved_file = archive.extractfile("candidate.txt")
        assert approved_file is not None
        assert approved_file.read() == b"candidate\n"
        assert "substituted.txt" not in archive.getnames()
    assert not fsmonitor_marker.exists()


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


def test_production_cli_does_not_expose_unprovisioned_remote_host() -> None:
    assert not hasattr(eng_eval, "_remote_host")
    source = Path(eng_eval.__file__).read_text(encoding="utf-8")
    assert "only local_sandbox evaluation is shipped" in source
