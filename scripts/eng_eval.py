#!/usr/bin/env python3
"""Build and evaluate one exact Git candidate through the trusted host boundary."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import urllib.parse
from dataclasses import asdict
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from plugins.oc_orchestrator.evaluation import (  # noqa: E402
    CandidateIdentity,
    EvaluationPolicy,
    EvaluationRequest,
    FileEvaluationStore,
    ReviewContext,
    ReviewReceipt,
    evaluate_candidate,
    redact_evaluation_text,
)
from plugins.oc_orchestrator.evaluation.local_host import LocalBundleHost  # noqa: E402
from plugins.oc_orchestrator.evaluation.remote_host import PlatformSshBundleHost  # noqa: E402
from scripts.eng_review_workflow import ReviewRuntime, _load_operator_runtime  # noqa: E402


_SUITES = {"opencomputer.release", "opencomputer.engineering", "opencomputer.evaluator"}
_RECEIPT_KEYS = {
    "kind",
    "verdict",
    "candidate_code_digest",
    "repository",
    "spec_path",
    "spec_sha256",
    "candidate_manifest_sha256",
    "workflow_sha256",
    "model",
    "evaluation_suite",
    "evidence",
    "evidence_sha256",
    "signature",
}
_MAX_INPUT_BYTES = 512 * 1024 * 1024


def _repository_from_remote_url(value: str) -> str | None:
    remote = value.strip()
    if remote.startswith("git@github.com:"):
        path = remote.removeprefix("git@github.com:")
    else:
        parsed = urllib.parse.urlsplit(remote)
        if parsed.hostname != "github.com" or parsed.scheme not in {"https", "ssh", "git"}:
            return None
        path = parsed.path.lstrip("/")
    path = path.removesuffix(".git").rstrip("/")
    parts = path.split("/")
    if len(parts) != 2 or not all(parts):
        return None
    return f"{parts[0]}/{parts[1]}"


def _verify_repository_remote(
    repo: Path,
    repository: str,
    *,
    git_executable: str | Path,
) -> None:
    remotes = _git(repo, "remote", "-v", executable=git_executable).stdout.decode(
        "utf-8",
        errors="replace",
    )
    observed = {
        normalized.casefold()
        for line in remotes.splitlines()
        if len(line.split()) >= 2
        for normalized in [_repository_from_remote_url(line.split()[1])]
        if normalized is not None
    }
    if repository.casefold() not in observed:
        raise ValueError("candidate repository has no matching Git remote")


def _git(
    repo: Path,
    *args: str,
    executable: str | Path = "git",
) -> subprocess.CompletedProcess[bytes]:
    completed = subprocess.run(
        (os.fspath(executable), *args),
        cwd=repo,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=300,
        check=False,
    )
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"git {' '.join(args)} failed: {detail}")
    return completed


def _resolve_commit(repo: Path, revision: str, *, git_executable: str | Path) -> str:
    value = _git(
        repo,
        "rev-parse",
        "--verify",
        f"{revision}^{{commit}}",
        executable=git_executable,
    ).stdout.decode().strip()
    if len(value) != 40 or any(character not in "0123456789abcdef" for character in value):
        raise ValueError("candidate revision did not resolve to a full commit")
    return value


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _current_euid() -> int:
    getter = getattr(os, "geteuid", None)
    if getter is None:
        raise ValueError("POSIX ownership checks are required for engineering evaluation")
    return int(getter())


def _validate_digest(value: str, *, label: str, size: int = 64) -> None:
    if len(value) != size or any(character not in "0123456789abcdef" for character in value):
        raise ValueError(f"{label} must be a lowercase sha256 digest")


def _safe_relative_path(root: Path, value: str, *, label: str) -> Path:
    path = Path(value)
    if path.is_absolute() or ".." in path.parts or "\\" in value:
        raise ValueError(f"{label} must be a safe repository-relative path")
    resolved = (root / path).resolve()
    try:
        resolved.relative_to(root.resolve())
    except ValueError as exc:
        raise ValueError(f"{label} must remain inside the repository") from exc
    return resolved


def _installed_workflow_sha256(hermes_home: Path) -> str:
    workflow = hermes_home / "skills" / "eng-review" / "workflows" / "engineering-review.js"
    if workflow.is_symlink() or not workflow.is_file():
        raise ValueError("installed engineering review workflow is missing or unsafe")
    metadata = workflow.stat()
    if metadata.st_uid != _current_euid() or metadata.st_mode & 0o022:
        raise ValueError("installed engineering review workflow ownership or mode is unsafe")
    return _file_sha256(workflow)


def prepare_candidate_inputs(
    *,
    repo: Path,
    repository: str,
    base: str,
    head: str,
    destination: Path,
    git_executable: str | Path = "git",
) -> tuple[CandidateIdentity, Path, Path]:
    repo = repo.resolve()
    if not (repo / ".git").exists():
        raise ValueError("candidate repository is not a Git worktree")
    if _git(repo, "status", "--porcelain=v1", "-z", executable=git_executable).stdout:
        raise ValueError("candidate worktree must be clean")
    _verify_repository_remote(repo, repository, git_executable=git_executable)
    base_sha = _resolve_commit(repo, base, git_executable=git_executable)
    head_sha = _resolve_commit(repo, head, git_executable=git_executable)
    if head_sha != _resolve_commit(repo, "HEAD", git_executable=git_executable):
        raise ValueError("candidate head does not match the checked-out HEAD")
    if subprocess.run(
        (os.fspath(git_executable), "merge-base", "--is-ancestor", base_sha, head_sha),
        cwd=repo,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
        check=False,
    ).returncode:
        raise ValueError("candidate base is not an ancestor of head")
    tree_sha = _git(
        repo,
        "rev-parse",
        f"{head_sha}^{{tree}}",
        executable=git_executable,
    ).stdout.decode().strip()

    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(destination, 0o700)
    bundle = destination / "candidate.bundle"
    artifact = destination / "candidate.tar"
    _git(repo, "bundle", "create", str(bundle), "HEAD", executable=git_executable)
    _git(
        repo,
        "archive",
        "--format=tar",
        f"--output={artifact}",
        head_sha,
        executable=git_executable,
    )
    for path in (bundle, artifact):
        path.chmod(0o600)
        if path.stat().st_size <= 0 or path.stat().st_size > _MAX_INPUT_BYTES:
            raise ValueError("generated candidate input is empty or exceeds the size limit")
    _git(repo, "bundle", "verify", str(bundle), executable=git_executable)

    candidate = CandidateIdentity(
        repository=repository,
        base_sha=base_sha,
        commit_sha=head_sha,
        tree_sha=tree_sha,
        bundle_sha256=_file_sha256(bundle),
        artifact_sha256=_file_sha256(artifact),
    )
    candidate.validate()
    return candidate, bundle, artifact


def load_review_receipt(path: Path, *, hermes_home: Path, kind: str) -> ReviewReceipt:
    root = (hermes_home / "review-receipts").resolve()
    candidate = path if path.is_absolute() else root / path
    if candidate.is_symlink():
        raise ValueError("review receipt must not be a symlink")
    candidate = candidate.resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError("review receipt must come from the profile receipt store") from exc
    if not candidate.is_file():
        raise ValueError("review receipt does not exist")
    metadata = candidate.stat()
    if metadata.st_uid != _current_euid() or metadata.st_mode & 0o077:
        raise ValueError("review receipt ownership or mode is unsafe")
    payload = json.loads(candidate.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or set(payload) != _RECEIPT_KEYS:
        raise ValueError("review receipt has an invalid schema")
    receipt = ReviewReceipt(**payload)
    if receipt.kind != kind:
        raise ValueError(f"expected a {kind} receipt")
    return receipt


def _report_json(report: Any) -> str:
    value = asdict(report)
    value["status"] = report.status.value
    return json.dumps(value, sort_keys=True, indent=2)


def _profile_eval_config(profile_home: Path) -> dict[str, Any]:
    try:
        config = yaml.safe_load((profile_home / "config.yaml").read_text(encoding="utf-8")) or {}
        evaluation = config["engineering_eval"]
    except (OSError, TypeError, KeyError, yaml.YAMLError) as exc:
        raise ValueError("engineering evaluation policy could not be loaded") from exc
    if not isinstance(evaluation, dict):
        raise ValueError("engineering evaluation policy must be an object")
    return evaluation


def _remote_host(
    request: EvaluationRequest,
    *,
    bundle: Path,
    artifact: Path,
    remote: dict[str, Any],
    runtime: ReviewRuntime,
) -> PlatformSshBundleHost:
    if remote.get("enabled") is not True:
        raise ValueError("remote evaluation is disabled by profile policy")
    if remote.get("api_token_env") != "OC_EVAL_API_TOKEN":
        raise ValueError("remote eval token environment name is not allowlisted")
    if remote.get("ssh_key_file_env") != "OC_EVAL_SSH_KEY_FILE":
        raise ValueError("remote eval SSH environment name is not allowlisted")
    if request.policy.ttl_seconds > int(remote.get("ttl_seconds", 0)):
        raise ValueError("request TTL exceeds the profile remote-eval policy")
    if request.policy.max_cost_micros > int(remote.get("max_cost_micros", 0)):
        raise ValueError("request cost exceeds the profile remote-eval policy")

    # The eval API URL is authoritative operator policy only. It must never be
    # sourced from the caller environment: a scoped eval token combined with a
    # caller-controlled URL would let an untrusted task redirect the bearer token
    # to an attacker endpoint.
    api_url = str(remote.get("api_url") or "").strip()
    api_token = os.environ.get("OC_EVAL_API_TOKEN", "")
    ssh_key = os.environ.get("OC_EVAL_SSH_KEY_FILE", "")
    if not api_url or not api_token or not ssh_key:
        raise ValueError("remote eval URL, scoped token, and SSH key are required")
    return PlatformSshBundleHost(
        api_url=api_url,
        api_token=api_token,
        ssh_key_file=ssh_key,
        bundle_path=bundle,
        artifact_path=artifact,
        operator_root=runtime.operator_root,
        git_executable=runtime.git_executable,
        ssh_executable=runtime.ssh_executable,
        scp_executable=runtime.scp_executable,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--suite", default="opencomputer.engineering")
    parser.add_argument("--spec", default=Path("SPEC.md"), type=Path)
    parser.add_argument("--expected-spec-sha256", required=True)
    parser.add_argument("--review-receipt", required=True, type=Path)
    parser.add_argument("--security-receipt", required=True, type=Path)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        _validate_digest(args.expected_spec_sha256, label="expected spec sha256")
        runtime = _load_operator_runtime()
        hermes_home = runtime.profile_home
        eval_config = _profile_eval_config(hermes_home)
        repositories = eval_config.get("repositories")
        suites = eval_config.get("suites")
        review_models = eval_config.get("review_models")
        if not isinstance(repositories, list) or args.repository not in repositories:
            raise ValueError("candidate repository is not allowlisted by the profile")
        if args.suite not in _SUITES or not isinstance(suites, list) or args.suite not in suites:
            raise ValueError("candidate suite is not allowlisted by the profile")
        if not isinstance(review_models, list):
            raise ValueError("review model allowlist is not configured")
        environment = eval_config.get("environment")
        ttl_seconds = int(eval_config.get("ttl_seconds", 0))
        max_cost_micros = int(eval_config.get("max_cost_micros", 0))
        policy = EvaluationPolicy(
            environment=str(environment),
            ttl_seconds=ttl_seconds,
            max_cost_micros=max_cost_micros,
        )
        policy.validate()
        review = load_review_receipt(
            args.review_receipt,
            hermes_home=hermes_home,
            kind="review",
        )
        security = load_review_receipt(
            args.security_receipt,
            hermes_home=hermes_home,
            kind="security",
        )
        review_context = review.context
        review_context.validate()
        if security.context != review_context:
            raise ValueError("review and security receipts are bound to different contexts")
        if review_context.repository != args.repository:
            raise ValueError("review context repository does not match the candidate")
        if review_context.evaluation_suite != args.suite:
            raise ValueError("review context suite does not match the requested suite")
        if review_context.model not in review_models:
            raise ValueError("review context model is not allowlisted by the profile")
        if review_context.workflow_sha256 != _installed_workflow_sha256(hermes_home):
            raise ValueError("review context workflow does not match the installed control plane")
        if review_context.spec_path != args.spec.as_posix():
            raise ValueError("review context spec path does not match the requested spec")
        if review_context.spec_sha256 != args.expected_spec_sha256:
            raise ValueError("review context spec hash does not match the planner handoff")

        staging_root = hermes_home / "eval-inputs"
        staging_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(staging_root, 0o700)
        with tempfile.TemporaryDirectory(prefix=f"{args.run_id}-", dir=staging_root) as directory:
            candidate, bundle, artifact = prepare_candidate_inputs(
                repo=args.repo,
                repository=args.repository,
                base=args.base,
                head=args.head,
                destination=Path(directory),
                git_executable=runtime.git_executable,
            )
            spec_path = _safe_relative_path(args.repo.resolve(), review_context.spec_path, label="spec")
            if not spec_path.is_file() or _file_sha256(spec_path) != review_context.spec_sha256:
                raise ValueError("candidate spec bytes do not match the reviewed context")
            request = EvaluationRequest(
                run_id=args.run_id,
                candidate=candidate,
                suite=args.suite,
                review_context=review_context,
                review_receipts=(review, security),
                policy=policy,
            )
            if environment == "local_sandbox":
                host = LocalBundleHost(
                    bundle,
                    artifact,
                    workspace_root=hermes_home / "eval-workspaces",
                    operator_root=runtime.operator_root,
                    sandbox_binary=runtime.bwrap_executable,
                    git_executable=runtime.git_executable,
                )
            else:
                remote = eval_config.get("remote")
                if not isinstance(remote, dict):
                    raise ValueError("remote evaluation policy must be an object")
                host = _remote_host(
                    request,
                    bundle=bundle,
                    artifact=artifact,
                    remote=remote,
                    runtime=runtime,
                )
            configured_root = Path(str(eval_config.get("evidence_root", "evals"))).expanduser()
            evidence_root = (
                configured_root if configured_root.is_absolute() else hermes_home / configured_root
            )
            report = evaluate_candidate(
                request,
                host=host,
                store=FileEvaluationStore(evidence_root),
            )
    except Exception as exc:  # noqa: BLE001 - CLI emits a fail-closed error
        print(
            json.dumps({"status": "blocked", "error": redact_evaluation_text(str(exc))}),
            file=sys.stderr,
        )
        return 2

    print(_report_json(report))
    return 0 if report.ready_for_human_approval else 1


if __name__ == "__main__":
    raise SystemExit(main())
