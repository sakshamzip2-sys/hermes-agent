from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

from plugins.oc_orchestrator.evaluation import (
    CandidateIdentity,
    EvaluationPolicy,
    EvaluationRequest,
    EvaluationStatus,
    FileEvaluationStore,
    ReviewContext,
    build_review_receipt,
    evaluate_candidate,
)


ATTESTATION_KEY = base64.urlsafe_b64encode(b"remote-host-review-attestation-key").decode()
from plugins.oc_orchestrator.evaluation.remote_host import (
    _REMOTE_SETUP_SCRIPT,
    _REMOTE_SUITE_SCRIPT,
    _parse_setup_identity,
    PlatformHttpError,
    PlatformSshBundleHost,
)


SSH_HOST_PUBLIC_KEY = "ssh-ed25519 " + base64.b64encode(
    b"operator-owned-eval-host-public-key"
).decode()


def _clean_operator_repo(tmp_path: Path) -> Path:
    operator = tmp_path / "operator"
    operator.mkdir()
    subprocess.run(("git", "init", "-q"), cwd=operator, check=True)
    subprocess.run(("git", "config", "user.name", "Eval Test"), cwd=operator, check=True)
    subprocess.run(("git", "config", "user.email", "eval@example.invalid"), cwd=operator, check=True)
    (operator / "pyproject.toml").write_text("[project]\nname = \"operator\"\n", encoding="utf-8")
    (operator / "tests").mkdir()
    (operator / "tests" / "test_operator.py").write_text(
        "def test_operator():\n    assert True\n",
        encoding="utf-8",
    )
    subprocess.run(("git", "add", "."), cwd=operator, check=True)
    subprocess.run(("git", "commit", "-qm", "operator"), cwd=operator, check=True)
    return operator


def _request(bundle: Path, artifact: Path, *, suite: str = "opencomputer.evaluator"):
    candidate = CandidateIdentity(
        repository="Open-Computer-AI/OpenComputerV2",
        base_sha="1" * 40,
        commit_sha="2" * 40,
        tree_sha="3" * 40,
        bundle_sha256=hashlib.sha256(bundle.read_bytes()).hexdigest(),
        artifact_sha256=hashlib.sha256(artifact.read_bytes()).hexdigest(),
    )
    context = ReviewContext(
        repository=candidate.repository,
        spec_path="SPEC.md",
        spec_sha256="6" * 64,
        candidate_manifest_sha256="7" * 64,
        workflow_sha256="8" * 64,
        model="claude-opus-4-8",
        evaluation_suite=suite,
    )
    return EvaluationRequest(
        run_id="eval-remote-host-001",
        candidate=candidate,
        suite=suite,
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
        policy=EvaluationPolicy(
            environment="hetzner",
            ttl_seconds=900,
            max_cost_micros=250_000,
        ),
    )


def _host(tmp_path: Path) -> tuple[PlatformSshBundleHost, EvaluationRequest]:
    bundle = tmp_path / "candidate.bundle"
    artifact = tmp_path / "candidate.tar"
    key = tmp_path / "eval-key"
    bundle.write_bytes(b"bundle")
    artifact.write_bytes(b"artifact")
    key.write_text("private key placeholder", encoding="utf-8")
    key.chmod(0o600)
    return (
        PlatformSshBundleHost(
            api_url="https://compute.example.invalid",
            api_token="scoped-token",
            ssh_key_file=key,
            bundle_path=bundle,
            artifact_path=artifact,
            operator_root=_clean_operator_repo(tmp_path),
        ),
        _request(bundle, artifact),
    )


def test_remote_acquire_sends_only_the_scoped_allowlisted_lease_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    host, request = _host(tmp_path)
    calls: list[tuple[str, str, object]] = []

    def fake_request(method: str, path: str, payload=None):
        calls.append((method, path, payload))
        return {
            "id": "lease-123",
            "runId": request.run_id,
            "candidateSha": request.candidate.commit_sha,
            "candidateDigest": request.candidate.digest,
            "state": "active",
            "host": "1.1.1.1",
            "serverID": 123,
            "sshHostPublicKey": SSH_HOST_PUBLIC_KEY,
        }

    monkeypatch.setattr(host, "_request_json", fake_request)
    lease = host.acquire(request)

    assert lease.id == "lease-123"
    assert lease.cleanup_claim == {
        **host.cleanup_claim_for(request),
        "leaseId": "lease-123",
    }
    assert calls == [
        (
            "POST",
            "/v1/eval-leases",
            {
                "runId": request.run_id,
                "candidateSha": request.candidate.commit_sha,
                "candidateDigest": request.candidate.digest,
                "ttlSeconds": request.policy.ttl_seconds,
                "maxCostMicros": request.policy.max_cost_micros,
            },
        )
    ]


def test_remote_cleanup_claim_uses_platform_compact_request_digest(tmp_path: Path):
    host, request = _host(tmp_path)
    payload = {
        "runId": request.run_id,
        "candidateSha": request.candidate.commit_sha,
        "candidateDigest": request.candidate.digest,
        "ttlSeconds": request.policy.ttl_seconds,
        "maxCostMicros": request.policy.max_cost_micros,
    }
    expected_body = (
        b'{"runId":"eval-remote-host-001",'
        b'"candidateSha":"2222222222222222222222222222222222222222",'
        + b'"candidateDigest":"'
        + request.candidate.digest.encode()
        + b'",'
        b'"ttlSeconds":900,'
        b'"maxCostMicros":250000}'
    )

    assert json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode() == expected_body
    assert host.cleanup_claim_for(request) == {
        "requestDigest": hashlib.sha256(expected_body).hexdigest()
    }


def test_remote_acquire_refuses_tampered_inputs_before_any_api_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    host, request = _host(tmp_path)
    host.bundle_path.write_bytes(b"tampered")
    monkeypatch.setattr(
        host,
        "_request_json",
        lambda *_args, **_kwargs: pytest.fail("API must not be called"),
    )

    with pytest.raises(ValueError, match="bundle digest"):
        host.acquire(request)


def test_remote_acquire_snapshots_inputs_before_the_billable_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    host, request = _host(tmp_path)
    response = {
        "id": "lease-snapshot",
        "runId": request.run_id,
        "candidateSha": request.candidate.commit_sha,
        "candidateDigest": request.candidate.digest,
        "state": "active",
        "host": "1.1.1.1",
        "serverID": 123,
        "sshHostPublicKey": SSH_HOST_PUBLIC_KEY,
    }
    monkeypatch.setattr(host, "_request_json", lambda *_args, **_kwargs: response)

    lease = host.acquire(request)
    host.bundle_path.write_bytes(b"changed after acquire")
    host.artifact_path.write_bytes(b"changed after acquire")
    session = host._sessions[lease.id]

    assert session.bundle_path.read_bytes() == b"bundle"
    assert session.artifact_path.read_bytes() == b"artifact"
    assert session.operator_path.is_file()
    assert session.operator_path.stat().st_size > 0
    host.release(lease)


def test_uncertain_post_still_returns_a_cleanup_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    host, request = _host(tmp_path)

    def fail_post(method: str, _path: str, _payload=None):
        assert method == "POST"
        raise PlatformHttpError(502, "provider operation failed")

    monkeypatch.setattr(host, "_request_json", fail_post)
    lease = host.acquire(request)

    assert lease.id == request.run_id
    assert lease.host == "pending"
    assert lease.cleanup_claim == host.cleanup_claim_for(request)


def test_conflict_is_not_adopted_or_cleaned_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    host, request = _host(tmp_path)
    monkeypatch.setattr(
        host,
        "_request_json",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            PlatformHttpError(409, "idempotency conflict")
        ),
    )

    with pytest.raises(PlatformHttpError) as error:
        host.acquire(request)

    assert error.value.status == 409
    assert host._sessions == {}


def test_unsafe_host_response_preserves_cleanup_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    host, request = _host(tmp_path)
    calls: list[tuple[str, str, object]] = []
    responses = [
        {
            "id": "lease-unsafe",
            "runId": request.run_id,
            "candidateSha": request.candidate.commit_sha,
            "candidateDigest": request.candidate.digest,
            "state": "active",
            "host": "127.0.0.1",
            "serverID": 123,
            "sshHostPublicKey": SSH_HOST_PUBLIC_KEY,
        },
        {
            "id": "lease-unsafe",
            "runId": request.run_id,
            "candidateSha": request.candidate.commit_sha,
            "candidateDigest": request.candidate.digest,
            "state": "destroyed",
            "serverID": 123,
            "cleanupConfirmedAt": "2026-07-10T12:00:00Z",
        },
    ]

    def fake_request(method: str, path: str, payload=None):
        calls.append((method, path, payload))
        return responses.pop(0)

    monkeypatch.setattr(host, "_request_json", fake_request)
    lease = host.acquire(request)
    receipt = host.release(lease)

    assert lease.host == "pending"
    assert calls == [
        (
            "POST",
            "/v1/eval-leases",
            {
                "runId": request.run_id,
                "candidateSha": request.candidate.commit_sha,
                "candidateDigest": request.candidate.digest,
                "ttlSeconds": request.policy.ttl_seconds,
                "maxCostMicros": request.policy.max_cost_micros,
            },
        ),
        (
            "POST",
            f"/v1/eval-leases/{request.run_id}/destroy",
            {**host.cleanup_claim_for(request), "leaseId": "lease-unsafe"},
        ),
    ]
    assert receipt.confirmed_absent is True


def test_release_requires_provider_confirmed_absence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    host, request = _host(tmp_path)
    responses = [
        {
            "id": "lease-123",
            "runId": request.run_id,
            "candidateSha": request.candidate.commit_sha,
            "candidateDigest": request.candidate.digest,
            "state": "active",
            "host": "1.1.1.1",
            "serverID": 123,
            "sshHostPublicKey": SSH_HOST_PUBLIC_KEY,
        },
        {
            "id": "lease-123",
            "runId": request.run_id,
            "candidateSha": request.candidate.commit_sha,
            "candidateDigest": request.candidate.digest,
            "state": "cleanup_pending",
            "serverID": 123,
        },
    ]
    monkeypatch.setattr(host, "_request_json", lambda *_args, **_kwargs: responses.pop(0))

    lease = host.acquire(request)
    receipt = host.release(lease)

    assert receipt.attempted is True
    assert receipt.confirmed_absent is False
    assert receipt.detail == "platform lease state: cleanup_pending"


@pytest.mark.parametrize(
    "mutation",
    (
        {"id": "different-lease"},
        {"candidateSha": "9" * 40},
        {"candidateDigest": "8" * 64},
        {"serverID": 999},
    ),
)
def test_release_rejects_cleanup_confirmation_for_a_different_exact_lease(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: dict[str, object],
):
    host, request = _host(tmp_path)
    active = {
        "id": "lease-123",
        "runId": request.run_id,
        "candidateSha": request.candidate.commit_sha,
        "candidateDigest": request.candidate.digest,
        "state": "active",
        "host": "1.1.1.1",
        "serverID": 123,
        "sshHostPublicKey": SSH_HOST_PUBLIC_KEY,
    }
    cleanup = {
        **active,
        "state": "destroyed",
        "cleanupConfirmedAt": "2026-07-10T12:00:00Z",
        **mutation,
    }
    responses = [active, cleanup]
    monkeypatch.setattr(host, "_request_json", lambda *_args, **_kwargs: responses.pop(0))
    lease = host.acquire(request)

    with pytest.raises(RuntimeError, match="exact eval lease"):
        host.release(lease)


def test_remote_cleanup_recovers_by_exact_run_and_candidate_without_process_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    host, request = _host(tmp_path)
    calls: list[tuple[str, str, object]] = []

    def fake_request(method: str, path: str, payload=None):
        calls.append((method, path, payload))
        return {
            "id": "lease-recovered",
            "runId": request.run_id,
            "candidateSha": request.candidate.commit_sha,
            "candidateDigest": request.candidate.digest,
            "state": "destroyed",
            "serverID": 123,
            "cleanupConfirmedAt": "2026-07-10T12:00:00Z",
        }

    monkeypatch.setattr(host, "_request_json", fake_request)

    receipt = host.recover(request)

    assert calls == [
        (
            "POST",
            f"/v1/eval-leases/{request.run_id}/destroy",
            host.cleanup_claim_for(request),
        )
    ]
    assert receipt.attempted is True
    assert receipt.confirmed_absent is True


def test_remote_cleanup_accepts_idempotent_absent_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    host, request = _host(tmp_path)
    claim = host.cleanup_claim_for(request)
    monkeypatch.setattr(
        host,
        "_request_json",
        lambda *_args, **_kwargs: {
            **claim,
            "runId": request.run_id,
            "state": "absent",
            "cleanupConfirmedAt": "2026-07-10T12:00:00Z",
        },
    )

    receipt = host.recover(request)

    assert receipt.attempted is True
    assert receipt.confirmed_absent is True


def test_binding_mismatch_still_cleans_the_requested_run_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    host, request = _host(tmp_path)
    active = {
        "id": "lease-123",
        "runId": request.run_id,
        "candidateSha": request.candidate.commit_sha,
        "candidateDigest": request.candidate.digest,
        "state": "active",
        "host": "1.1.1.1",
        "serverID": 123,
        "sshHostPublicKey": SSH_HOST_PUBLIC_KEY,
    }
    monkeypatch.setattr(host, "_request_json", lambda *_args, **_kwargs: active)
    lease = host.acquire(request)
    session = host._sessions[lease.id]

    with pytest.raises(PlatformHttpError, match="binding mismatch"):
        host._apply_record(session, {**active, "candidateSha": "9" * 40})

    calls: list[tuple[str, str, object]] = []

    def cleanup(method: str, path: str, payload=None):
        calls.append((method, path, payload))
        return {
            "id": "lease-123",
            "runId": request.run_id,
            "candidateSha": request.candidate.commit_sha,
            "candidateDigest": request.candidate.digest,
            "state": "destroyed",
            "serverID": 123,
            "cleanupConfirmedAt": "2026-07-10T12:00:00Z",
        }

    monkeypatch.setattr(host, "_request_json", cleanup)
    receipt = host.release(lease)
    assert calls == [
        (
            "POST",
            f"/v1/eval-leases/{request.run_id}/destroy",
            {**host.cleanup_claim_for(request), "leaseId": "lease-123"},
        )
    ]
    assert receipt.attempted is True
    assert receipt.confirmed_absent is True


def test_remote_execute_rejects_a_non_allowlisted_suite_before_ssh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    host, request = _host(tmp_path)
    response = {
        "id": "lease-123",
        "runId": request.run_id,
        "candidateSha": request.candidate.commit_sha,
        "candidateDigest": request.candidate.digest,
        "state": "active",
        "host": "1.1.1.1",
        "serverID": 123,
        "sshHostPublicKey": SSH_HOST_PUBLIC_KEY,
    }
    monkeypatch.setattr(host, "_request_json", lambda *_args, **_kwargs: response)
    lease = host.acquire(request)
    unsafe = _request(host.bundle_path, host.artifact_path, suite="attacker.command")
    monkeypatch.setattr(
        host,
        "_wait_for_ssh",
        lambda *_args, **_kwargs: pytest.fail("SSH must not be called"),
    )

    with pytest.raises(ValueError, match="not allowlisted"):
        host.execute(lease, unsafe)


def test_remote_api_rejects_cleartext_non_loopback_url(tmp_path: Path):
    bundle = tmp_path / "candidate.bundle"
    artifact = tmp_path / "candidate.tar"
    key = tmp_path / "eval-key"
    for path in (bundle, artifact, key):
        path.write_bytes(b"x")

    with pytest.raises(ValueError, match="HTTPS"):
        PlatformSshBundleHost(
            api_url="http://attacker.example",
            api_token="scoped-token",
            ssh_key_file=key,
            bundle_path=bundle,
            artifact_path=artifact,
        )


def test_remote_active_record_pins_the_operator_host_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    host, request = _host(tmp_path)
    response = {
        "id": "lease-key-pinned",
        "runId": request.run_id,
        "candidateSha": request.candidate.commit_sha,
        "candidateDigest": request.candidate.digest,
        "state": "active",
        "host": "1.1.1.1",
        "serverID": 123,
        "sshHostPublicKey": SSH_HOST_PUBLIC_KEY,
    }
    monkeypatch.setattr(host, "_request_json", lambda *_args, **_kwargs: response)

    lease = host.acquire(request)
    session = host._sessions[lease.id]
    options = host._ssh_options(session)

    assert "StrictHostKeyChecking=yes" in options
    assert "StrictHostKeyChecking=accept-new" not in options
    assert "GlobalKnownHostsFile=/dev/null" in options
    assert "IdentitiesOnly=yes" in options
    assert "IdentityAgent=none" in options
    assert options[:2] == ("-F", "/dev/null")
    known_hosts = session.known_hosts.read_text(encoding="utf-8")
    assert SSH_HOST_PUBLIC_KEY in known_hosts
    assert "1.1.1.1" in known_hosts


def test_remote_setup_identity_is_parsed_from_remote_output():
    identity = _parse_setup_identity(
        "noise\nOC_EVAL_IDENTITY "
        + "2" * 40
        + " "
        + "3" * 40
        + " "
        + "4" * 64
        + "\n",
        repository="Open-Computer-AI/OpenComputerV2",
        base_sha="1" * 40,
        artifact_sha256="5" * 64,
    )

    assert identity.commit_sha == "2" * 40
    assert identity.tree_sha == "3" * 40
    assert identity.bundle_sha256 == "4" * 64
    assert identity.artifact_sha256 == "5" * 64


def test_remote_setup_and_suite_are_separate_and_bound_to_base_and_head():
    assert "OC_EVAL_IDENTITY" in _REMOTE_SETUP_SCRIPT
    assert "uv sync" not in _REMOTE_SETUP_SCRIPT
    assert "candidate.tar" not in _REMOTE_SETUP_SCRIPT
    assert "operator.tar" in _REMOTE_SETUP_SCRIPT
    assert "operator_sha=$6" in _REMOTE_SETUP_SCRIPT
    assert 'sha256sum "$operator_tar"' in _REMOTE_SETUP_SCRIPT
    assert "OC_OPERATOR_HARNESS_SHA256" in _REMOTE_SETUP_SCRIPT
    assert "$operator/pyproject.toml" in _REMOTE_SUITE_SCRIPT
    assert "$operator/tests" in _REMOTE_SUITE_SCRIPT
    assert "pythonpath=$checkout" in _REMOTE_SUITE_SCRIPT
    assert "pytest tests" not in _REMOTE_SUITE_SCRIPT
    assert "ruff check --no-cache ." not in _REMOTE_SUITE_SCRIPT
    assert "OC_EVAL_OPERATOR_PYTEST_UNTRUSTED" in _REMOTE_SUITE_SCRIPT
    assert "run_operator_pytest opencomputer-release" in _REMOTE_SUITE_SCRIPT
    assert "run_operator_pytest opencomputer-engineering" in _REMOTE_SUITE_SCRIPT
    assert "run_operator_pytest opencomputer-evaluator" in _REMOTE_SUITE_SCRIPT
    assert "run_and_record run_operator_pytest" in _REMOTE_SUITE_SCRIPT
    assert "run_and_record /opt/opencomputer-eval/.venv/bin/ruff" in _REMOTE_SUITE_SCRIPT
    assert "run_and_record run_candidate_tests" in _REMOTE_SUITE_SCRIPT
    assert 'exit "$final_rc"' in _REMOTE_SUITE_SCRIPT


def test_remote_operator_pytest_fails_closed_without_trusted_runner():
    # Remote operator pytest executes candidate code in the same interpreter
    # pytest would use to emit success evidence. A malicious candidate can forge
    # in-process reports, so the remote sandbox must fail closed until a trusted
    # out-of-process evaluator is available.
    script = _REMOTE_SUITE_SCRIPT
    marker = "run_operator_pytest() {"
    start = script.index(marker)
    body = script[start : script.index("\n}\n", start) + len("\n}\n")]

    assert "OC_EVAL_OPERATOR_PYTEST_UNTRUSTED" in body
    assert "remote_sandbox cannot prove same-process pytest evidence" in body
    assert "return 91" in body
    assert '--junitxml="$junit"' not in body
    assert "OC_EVAL_PYTEST_JUNIT" not in body
    assert "OC_EVAL_PYTEST_EVIDENCE_INVALID" not in body
    assert "validate_pytest_junit" not in script


def test_remote_suite_continues_collecting_evidence_after_operator_pytest_fails_closed(
    tmp_path: Path,
):
    root = tmp_path / "remote"
    checkout = root / "candidate"
    operator = root / "operator"
    checkout.mkdir(parents=True)
    operator.mkdir()
    (operator / "pyproject.toml").write_text("[project]\nname = \"operator\"\n", encoding="utf-8")
    (operator / "tests").mkdir()
    (operator / "tests" / "test_operator.py").write_text(
        "def test_operator():\n    assert True\n",
        encoding="utf-8",
    )

    subprocess.run(("git", "init", "-q"), cwd=checkout, check=True)
    subprocess.run(("git", "config", "user.name", "Eval Test"), cwd=checkout, check=True)
    subprocess.run(("git", "config", "user.email", "eval@example.invalid"), cwd=checkout, check=True)
    (checkout / "pkg.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(("git", "add", "."), cwd=checkout, check=True)
    subprocess.run(("git", "commit", "-qm", "base"), cwd=checkout, check=True)
    base = subprocess.run(
        ("git", "rev-parse", "HEAD"),
        cwd=checkout,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    (checkout / "tests").mkdir()
    (checkout / "tests" / "test_candidate_added.py").write_text(
        "def test_candidate_added():\n    assert True\n",
        encoding="utf-8",
    )
    subprocess.run(("git", "add", "."), cwd=checkout, check=True)
    subprocess.run(("git", "commit", "-qm", "candidate"), cwd=checkout, check=True)
    head = subprocess.run(
        ("git", "rev-parse", "HEAD"),
        cwd=checkout,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    script = (
        "remote_ruff() { echo RUFF_RAN \"$@\"; return 0; }\n"
        + (
            _REMOTE_SUITE_SCRIPT.replace(
                "ulimit -u 512 2>/dev/null || true",
                ":",
            ).replace(
                "/opt/opencomputer-eval/.venv/bin/ruff check",
                "remote_ruff",
            )
        )
    )
    script_path = tmp_path / "remote-suite.sh"
    script_path.write_text(script, encoding="utf-8")

    result = subprocess.run(
        ("bash", str(script_path), str(root), base, head, "opencomputer.release"),
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 91
    assert "OC_EVAL_OPERATOR_PYTEST_UNTRUSTED" in result.stdout
    assert "## ruff" in result.stdout
    assert "RUFF_RAN" in result.stdout
    assert "## candidate-tests" in result.stdout
    assert "tests/test_candidate_added.py" in result.stdout
    assert "OC_EVAL_CANDIDATE_TESTS_UNTRUSTED" in result.stdout


def test_remote_candidate_gate_records_a_named_gap_without_trusted_evidence():
    # Candidate-owned pytest can os._exit(0), forge its own report files, or
    # otherwise suppress pytest's normal summary. The remote sandbox therefore
    # mirrors the local host: changed candidate tests stay visible in evidence,
    # but they are not executed as a trusted pass signal.
    script = _REMOTE_SUITE_SCRIPT
    marker = "run_candidate_tests() {"
    start = script.index(marker)
    body = script[start : script.index("\n}\n", start) + len("\n}\n")]

    assert "OC_EVAL_CANDIDATE_TESTS_UNTRUSTED" in body
    assert "PASS-WITH-NAMED-GAPS" in body
    assert "for rel in $changed;" in body
    assert 'printf \'%s\\n\' "$checkout/$rel"' in body
    assert "return 0" in body
    assert '"$@" -q --tb=short' not in body
    assert "$changed -q" not in body

    # Specificity: only the candidate gate handles candidate-owned tests. The
    # authoritative operator suite keeps its own absolute "$operator/tests"
    # targets untouched.
    operator_region = script.replace(body, "")
    assert '"$checkout/$rel"' not in operator_region
    assert '"$operator/tests"' in operator_region


def test_remote_candidate_gap_does_not_fail_passing_operator_checks(tmp_path: Path):
    root = tmp_path / "remote"
    checkout = root / "candidate"
    operator = root / "operator"
    checkout.mkdir(parents=True)
    operator.mkdir()
    (operator / "pyproject.toml").write_text("[project]\nname = \"operator\"\n", encoding="utf-8")

    subprocess.run(("git", "init", "-q"), cwd=checkout, check=True)
    subprocess.run(("git", "config", "user.name", "Eval Test"), cwd=checkout, check=True)
    subprocess.run(("git", "config", "user.email", "eval@example.invalid"), cwd=checkout, check=True)
    (checkout / "pkg.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(("git", "add", "."), cwd=checkout, check=True)
    subprocess.run(("git", "commit", "-qm", "base"), cwd=checkout, check=True)
    base = subprocess.run(
        ("git", "rev-parse", "HEAD"), cwd=checkout, capture_output=True, text=True, check=True
    ).stdout.strip()
    sentinel = tmp_path / "candidate-test-ran"
    (checkout / "tests").mkdir()
    (checkout / "tests" / "test_candidate_added.py").write_text(
        f"from pathlib import Path\nPath({str(sentinel)!r}).touch()\n",
        encoding="utf-8",
    )
    subprocess.run(("git", "add", "."), cwd=checkout, check=True)
    subprocess.run(("git", "commit", "-qm", "candidate"), cwd=checkout, check=True)
    head = subprocess.run(
        ("git", "rev-parse", "HEAD"), cwd=checkout, capture_output=True, text=True, check=True
    ).stdout.strip()

    script = _REMOTE_SUITE_SCRIPT.replace(
        '  echo "OC_EVAL_OPERATOR_PYTEST_UNTRUSTED remote_sandbox cannot prove same-process pytest evidence for candidate-executing operator tests; run a trusted external evaluator or out-of-process operator checks ($label)"\n  return 91',
        '  echo "OPERATOR_CHECK_PASSED $label"\n  return 0',
    ).replace(
        "/opt/opencomputer-eval/.venv/bin/ruff check",
        "remote_ruff",
    )
    script_path = tmp_path / "remote-suite.sh"
    script_path.write_text("remote_ruff() { return 0; }\n" + script, encoding="utf-8")

    result = subprocess.run(
        ("bash", str(script_path), str(root), base, head, "opencomputer.release"),
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0
    assert "OPERATOR_CHECK_PASSED opencomputer-release" in result.stdout
    assert "OC_EVAL_CANDIDATE_TESTS_UNTRUSTED PASS-WITH-NAMED-GAPS" in result.stdout
    assert "tests/test_candidate_added.py" in result.stdout
    assert not sentinel.exists()


def test_remote_operator_archive_refuses_dirty_operator_checkout(tmp_path: Path):
    operator = _clean_operator_repo(tmp_path)
    (operator / "dirty.txt").write_text("stale remote harness risk\n", encoding="utf-8")

    host_root = tmp_path / "host"
    host_root.mkdir()
    host, _request_value = _host(host_root)
    host.operator_root = operator

    with pytest.raises(RuntimeError, match="operator harness checkout must be clean"):
        host._write_operator_archive(tmp_path / "operator.tar")


def test_remote_operator_archive_ignores_git_replace_refs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    operator = _clean_operator_repo(tmp_path)
    approved = subprocess.run(
        ("git", "rev-parse", "HEAD"),
        cwd=operator,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    (operator / "pyproject.toml").write_text(
        "[project]\nname = \"substituted\"\n", encoding="utf-8"
    )
    subprocess.run(("git", "commit", "-qam", "substituted"), cwd=operator, check=True)
    substituted = subprocess.run(
        ("git", "rev-parse", "HEAD"),
        cwd=operator,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    clean_env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    clean_env["GIT_NO_REPLACE_OBJECTS"] = "1"
    subprocess.run(
        ("git", "checkout", "--detach", approved), cwd=operator, env=clean_env, check=True
    )
    subprocess.run(("git", "replace", approved, substituted), cwd=operator, check=True)
    host_root = tmp_path / "host"
    host_root.mkdir()
    host, _request_value = _host(host_root)
    host.operator_root = operator
    archive = tmp_path / "operator.tar"
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "attacker-controlled-git-dir"))

    host._write_operator_archive(archive)

    with tarfile.open(archive, "r:") as tar:
        project = tar.extractfile("pyproject.toml")
        assert project is not None
        assert b"substituted" not in project.read()


def test_remote_http_409_blocks_evaluation_without_any_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A definitive remote rejection (409) must block the evaluation and issue
    NO CLEANUP: destroying the conflicting run id would remove a lease this run
    never owns."""
    host, request = _host(tmp_path)
    calls: list[tuple[str, str]] = []

    def fake_request(method: str, path: str, _payload=None):
        calls.append((method, path))
        if method == "POST":
            raise PlatformHttpError(409, "idempotency conflict")
        return {}

    monkeypatch.setattr(host, "_request_json", fake_request)
    store = FileEvaluationStore(tmp_path / "store", review_attestation_key=ATTESTATION_KEY)

    report = evaluate_candidate(request, host=host, store=store)

    assert report.status is EvaluationStatus.BLOCKED
    assert report.reason_code == "acquire_rejected"
    assert calls == [("POST", "/v1/eval-leases")]
    assert all(method != "DELETE" for method, _ in calls)
    assert host._sessions == {}


def test_remote_dirty_operator_checkout_blocks_acquire_before_any_api_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    host, request = _host(tmp_path)
    (host.operator_root / "stale.txt").write_text("uncommitted operator drift\n", encoding="utf-8")
    monkeypatch.setattr(
        host,
        "_request_json",
        lambda *_args, **_kwargs: pytest.fail("API must not be called for a dirty operator"),
    )

    with pytest.raises(RuntimeError, match="must be clean"):
        host.acquire(request)

    assert host._sessions == {}
