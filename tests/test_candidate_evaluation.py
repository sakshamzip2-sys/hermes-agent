from __future__ import annotations

import base64
import json
from dataclasses import replace
from pathlib import Path

import pytest

from plugins.oc_orchestrator.evaluation import (
    CandidateIdentity,
    CleanupReceipt,
    EvidenceIntegrityError,
    EvaluationPolicy,
    EvaluationRequest,
    EvaluationStatus,
    FileEvaluationStore,
    HostExecution,
    HostLease,
    IdempotencyConflict,
    ReviewContext,
    ReviewReceipt,
    build_review_receipt,
    evaluate_candidate,
    redact_evaluation_text,
)


ATTESTATION_KEY = base64.urlsafe_b64encode(b"review-attestation-test-key-32bytes!").decode()


@pytest.fixture(autouse=True)
def _review_attestation_key(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OC_REVIEW_ATTESTATION_KEY", ATTESTATION_KEY)


class RecordingHost:
    def __init__(
        self,
        *,
        command_exit_codes: tuple[int, ...] = (0,),
        observed_candidate_digest: str | None = None,
        release_confirmed: bool = True,
        execute_error: Exception | None = None,
    ) -> None:
        self.command_exit_codes = command_exit_codes
        self.observed_candidate_digest = observed_candidate_digest
        self.release_confirmed = release_confirmed
        self.execute_error = execute_error
        self.events: list[str] = []
        self.acquire_calls = 0
        self.recover_confirmed = release_confirmed
        self.release_calls = 0
        self.recover_calls = 0
        self.recover_claims: list[dict[str, str] | None] = []

    def acquire(self, request: EvaluationRequest) -> HostLease:
        self.events.append("acquire")
        self.acquire_calls += 1
        return HostLease(id=f"lease-{request.run_id}", host="192.0.2.10")

    def execute(self, lease: HostLease, request: EvaluationRequest) -> HostExecution:
        self.events.append("execute")
        if self.execute_error is not None:
            raise self.execute_error
        return HostExecution(
            candidate_digest=self.observed_candidate_digest or request.candidate.digest,
            command_exit_codes=self.command_exit_codes,
            output="token=super-secret\nreal test output",
        )

    def release(self, lease: HostLease) -> CleanupReceipt:
        self.events.append("release")
        self.release_calls += 1
        return CleanupReceipt(
            attempted=True,
            confirmed_absent=self.release_confirmed,
            detail="destroyed" if self.release_confirmed else "provider still reports server",
        )

    def recover(
        self,
        request: EvaluationRequest,
        cleanup_claim: dict[str, str] | None = None,
    ) -> CleanupReceipt:
        self.events.append("recover")
        self.recover_calls += 1
        self.recover_claims.append(cleanup_claim)
        return CleanupReceipt(
            attempted=True,
            confirmed_absent=self.recover_confirmed,
            detail="recovered" if self.recover_confirmed else "cleanup still pending",
        )


def _candidate() -> CandidateIdentity:
    return CandidateIdentity(
        repository="Open-Computer-AI/OpenComputerV2",
        base_sha="1" * 40,
        commit_sha="2" * 40,
        tree_sha="3" * 40,
        bundle_sha256="4" * 64,
        artifact_sha256="5" * 64,
    )


def _review_context(
    candidate: CandidateIdentity,
    suite: str = "opencomputer.release",
) -> ReviewContext:
    return ReviewContext(
        repository=candidate.repository,
        spec_path="SPEC.md",
        spec_sha256="6" * 64,
        candidate_manifest_sha256="7" * 64,
        workflow_sha256="8" * 64,
        model="claude-opus-4-8",
        evaluation_suite=suite,
    )


def _receipts(
    candidate: CandidateIdentity,
    context: ReviewContext,
) -> tuple[ReviewReceipt, ...]:
    return tuple(
        build_review_receipt(
            kind=kind,
            candidate_code_digest=candidate.code_digest,
            context=context,
            checks=[{"name": f"{kind}-gate", "passed": True, "evidence": "verified"}],
            attestation_key=ATTESTATION_KEY,
        )
        for kind in ("review", "security")
    )


def _request(**changes) -> EvaluationRequest:
    candidate = changes.get("candidate", _candidate())
    suite = changes.get("suite", "opencomputer.release")
    context = changes.get("review_context", _review_context(candidate, suite))
    values = {
        "run_id": "eval-oc-123",
        "candidate": candidate,
        "suite": suite,
        "review_context": context,
        "review_receipts": changes.get("review_receipts", _receipts(candidate, context)),
        "policy": changes.get(
            "policy",
            EvaluationPolicy(
                environment="hetzner",
                ttl_seconds=1800,
                max_cost_micros=250_000,
            ),
        ),
    }
    values.update(changes)
    return EvaluationRequest(
        **values,
    )


def test_pass_requires_exact_candidate_evidence_and_confirmed_cleanup(tmp_path: Path):
    host = RecordingHost()
    store = FileEvaluationStore(tmp_path)

    report = evaluate_candidate(_request(), host=host, store=store)

    assert report.status is EvaluationStatus.PASSED
    assert report.ready_for_human_approval is True
    assert report.cleanup.confirmed_absent is True
    assert report.evidence.sha256
    assert Path(report.evidence.path).is_file()
    assert host.events == ["acquire", "execute", "release"]


def test_failed_suite_is_failed_only_after_cleanup_is_confirmed(tmp_path: Path):
    host = RecordingHost(command_exit_codes=(0, 1))

    report = evaluate_candidate(_request(), host=host, store=FileEvaluationStore(tmp_path))

    assert report.status is EvaluationStatus.FAILED
    assert report.ready_for_human_approval is False
    assert report.cleanup.confirmed_absent is True


def test_cleanup_uncertainty_blocks_otherwise_passing_eval(tmp_path: Path):
    host = RecordingHost(release_confirmed=False)

    report = evaluate_candidate(_request(), host=host, store=FileEvaluationStore(tmp_path))

    assert report.status is EvaluationStatus.BLOCKED
    assert report.reason_code == "cleanup_unverified"
    assert report.ready_for_human_approval is False
    assert not (tmp_path / _request().run_id / "report.json").exists()


def test_cleanup_confirmation_without_an_attempt_cannot_authorize_approval(tmp_path: Path):
    host = RecordingHost()
    host.release = lambda _lease: CleanupReceipt(
        attempted=False,
        confirmed_absent=True,
        detail="unsupported assertion",
    )

    report = evaluate_candidate(_request(), host=host, store=FileEvaluationStore(tmp_path))

    assert report.status is EvaluationStatus.BLOCKED
    assert report.reason_code == "cleanup_unverified"
    assert report.ready_for_human_approval is False


def test_cleanup_uncertainty_is_retried_and_finalizes_prior_execution(tmp_path: Path):
    host = RecordingHost(release_confirmed=False)
    store = FileEvaluationStore(tmp_path)
    request = _request()
    first = evaluate_candidate(request, host=host, store=store)
    host.recover_confirmed = True

    second = evaluate_candidate(request, host=host, store=store)

    assert first.status is EvaluationStatus.BLOCKED
    assert second.status is EvaluationStatus.PASSED
    assert second.ready_for_human_approval is True
    assert host.acquire_calls == 1
    assert host.release_calls == 1
    assert host.recover_calls == 1
    assert host.events == ["acquire", "execute", "release", "recover"]


class ClaimingHost(RecordingHost):
    def cleanup_claim_for(self, request: EvaluationRequest) -> dict[str, str]:
        return {"requestDigest": "a" * 64}

    def acquire(self, request: EvaluationRequest) -> HostLease:
        self.events.append("acquire")
        self.acquire_calls += 1
        return HostLease(
            id=f"lease-{request.run_id}",
            host="192.0.2.10",
            cleanup_claim={"requestDigest": "a" * 64, "leaseId": f"lease-{request.run_id}"},
        )


def test_cleanup_retry_preserves_observed_conditional_claim(tmp_path: Path):
    host = ClaimingHost(release_confirmed=False)
    store = FileEvaluationStore(tmp_path)
    request = _request()

    first = evaluate_candidate(request, host=host, store=store)
    persisted = json.loads((tmp_path / request.run_id / "cleanup-intent.json").read_text())
    host.recover_confirmed = True
    second = evaluate_candidate(request, host=host, store=store)

    assert first.status is EvaluationStatus.BLOCKED
    assert second.status is EvaluationStatus.PASSED
    assert persisted["cleanup_claim"] == {
        "requestDigest": "a" * 64,
        "leaseId": f"lease-{request.run_id}",
    }
    assert host.recover_claims == [
        {"requestDigest": "a" * 64, "leaseId": f"lease-{request.run_id}"}
    ]


def test_stale_pre_acquire_cleanup_intent_is_recovered_without_claiming_pass(tmp_path: Path):
    request = _request()
    stale = FileEvaluationStore(tmp_path)
    assert stale.reserve(request) is None
    stale.record_cleanup_intent(request)
    stale.abandon(request.run_id)
    host = RecordingHost()

    report = evaluate_candidate(request, host=host, store=FileEvaluationStore(tmp_path))

    assert report.status is EvaluationStatus.BLOCKED
    assert report.reason_code == "orphan_cleanup_recovered"
    assert report.ready_for_human_approval is False
    assert host.recover_calls == 1
    assert host.acquire_calls == 0


def test_execution_error_still_releases_and_returns_blocked(tmp_path: Path):
    host = RecordingHost(execute_error=RuntimeError("runner exploded with token=abc"))

    report = evaluate_candidate(_request(), host=host, store=FileEvaluationStore(tmp_path))

    assert report.status is EvaluationStatus.BLOCKED
    assert report.reason_code == "execution_unavailable"
    assert host.events == ["acquire", "execute", "release"]
    assert "abc" not in Path(report.evidence.path).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "diagnostic",
    (
        "Authorization: Bearer bearer-secret-value",
        "authorization=bearer bearer-secret-value",
        "token=bearer-secret-value",
    ),
)
def test_evaluation_redaction_removes_complete_bearer_credentials(diagnostic: str):
    redacted = redact_evaluation_text(diagnostic)

    assert "bearer-secret-value" not in redacted
    assert "[REDACTED]" in redacted


def test_candidate_digest_mismatch_blocks_and_cleans_up(tmp_path: Path):
    host = RecordingHost(observed_candidate_digest="f" * 64)

    report = evaluate_candidate(_request(), host=host, store=FileEvaluationStore(tmp_path))

    assert report.status is EvaluationStatus.BLOCKED
    assert report.reason_code == "candidate_mismatch"
    assert host.events == ["acquire", "execute", "release"]


def test_same_run_and_request_is_idempotent_but_changed_request_conflicts(tmp_path: Path):
    host = RecordingHost()
    store = FileEvaluationStore(tmp_path)
    request = _request()

    first = evaluate_candidate(request, host=host, store=store)
    second = evaluate_candidate(request, host=host, store=store)

    assert second == first
    assert host.acquire_calls == 1

    changed = _request(candidate=replace(_candidate(), commit_sha="9" * 40))
    with pytest.raises(IdempotencyConflict):
        evaluate_candidate(changed, host=host, store=store)


@pytest.mark.parametrize(
    "changes",
    [
        {"suite": ""},
        {"review_receipts": ()},
        {"policy": EvaluationPolicy(environment="hetzner", ttl_seconds=0, max_cost_micros=1)},
        {"policy": EvaluationPolicy(environment="hetzner", ttl_seconds=7201, max_cost_micros=1)},
        {"policy": EvaluationPolicy(environment="hetzner", ttl_seconds=60, max_cost_micros=0)},
    ],
)
def test_invalid_or_empty_eval_requests_fail_before_provisioning(tmp_path: Path, changes):
    host = RecordingHost()

    with pytest.raises(ValueError):
        evaluate_candidate(_request(**changes), host=host, store=FileEvaluationStore(tmp_path))

    assert host.events == []


def test_evidence_redacts_secret_shaped_values(tmp_path: Path):
    host = RecordingHost()
    report = evaluate_candidate(_request(), host=host, store=FileEvaluationStore(tmp_path))

    text = Path(report.evidence.path).read_text(encoding="utf-8")
    assert "super-secret" not in text
    assert "[REDACTED]" in text


def test_evaluator_has_no_production_promotion_interface():
    from plugins.oc_orchestrator import evaluation

    public_names = set(dir(evaluation))
    assert "promote" not in public_names
    assert "deploy" not in public_names


def test_review_receipt_requires_candidate_bound_valid_attestation(tmp_path: Path):
    host = RecordingHost()
    request = _request()
    forged = replace(request.review_receipts[0], signature="0" * 64)
    request = replace(request, review_receipts=(forged, request.review_receipts[1]))

    with pytest.raises(ValueError, match="attestation is invalid"):
        evaluate_candidate(request, host=host, store=FileEvaluationStore(tmp_path))

    assert host.events == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("spec_sha256", "9" * 64),
        ("candidate_manifest_sha256", "a" * 64),
        ("workflow_sha256", "b" * 64),
        ("model", "claude-sonnet-5"),
        ("evaluation_suite", "opencomputer.evaluator"),
    ],
)
def test_review_receipts_cannot_be_replayed_across_review_contexts(field: str, value: str):
    host = RecordingHost()
    candidate = _candidate()
    context = _review_context(candidate)
    replayed_context = replace(context, **{field: value})
    request = _request(
        candidate=candidate,
        review_context=replayed_context,
        review_receipts=_receipts(candidate, context),
    )

    with pytest.raises(ValueError, match="review context"):
        evaluate_candidate(request, host=host, store=FileEvaluationStore(Path("/tmp/unused")))

    assert host.events == []


def test_review_context_must_match_candidate_repository_and_suite():
    candidate = _candidate()

    with pytest.raises(ValueError, match="repository"):
        _request(
            candidate=candidate,
            review_context=replace(_review_context(candidate), repository="Other/Repo"),
        ).validate(ATTESTATION_KEY)

    with pytest.raises(ValueError, match="suite"):
        _request(
            candidate=candidate,
            review_context=replace(
                _review_context(candidate),
                evaluation_suite="opencomputer.evaluator",
            ),
        ).validate(ATTESTATION_KEY)


def test_cached_report_is_rejected_when_durable_evidence_disappears(tmp_path: Path):
    host = RecordingHost()
    store = FileEvaluationStore(tmp_path)
    request = _request()
    report = evaluate_candidate(request, host=host, store=store)
    Path(report.evidence.path).unlink()

    with pytest.raises(EvidenceIntegrityError, match="evidence is missing"):
        evaluate_candidate(request, host=host, store=store)

    assert host.acquire_calls == 1


def test_review_receipt_redacts_secret_shaped_evidence():
    candidate = _candidate()
    receipt = build_review_receipt(
        kind="review",
        candidate_code_digest=candidate.code_digest,
        context=_review_context(candidate),
        checks=[
            {
                "name": "review",
                "passed": True,
                "evidence": (
                    'token=top-secret {"authorization":"Bearer json-secret"} '
                    "Authorization: Basic basic-secret "
                    "Authorization: Token token-scheme-secret\n"
                    "Cookie: session=cookie-secret; refresh=cookie-refresh-secret\n"
                    '{"accessToken":"camel-text-secret"}'
                ),
            }
        ],
        details={
            "log": "authorization: bearer-value",
            "authorization": "Bearer structured-secret",
            "access_token": "access-token-secret",
            "nested": {
                "api_key": "nested-secret",
                "refresh_token": "refresh-token-secret",
                "client_secret": "client-secret-value",
                "accessToken": "camel-access-secret",
                "refreshToken": "camel-refresh-secret",
                "clientSecret": "camel-client-secret",
                "authToken": "camel-auth-secret",
            },
        },
        attestation_key=ATTESTATION_KEY,
    )

    for secret in (
        "top-secret",
        "json-secret",
        "basic-secret",
        "token-scheme-secret",
        "cookie-secret",
        "cookie-refresh-secret",
        "camel-text-secret",
        "bearer-value",
        "structured-secret",
        "access-token-secret",
        "nested-secret",
        "refresh-token-secret",
        "client-secret-value",
        "camel-access-secret",
        "camel-refresh-secret",
        "camel-client-secret",
        "camel-auth-secret",
    ):
        assert secret not in receipt.evidence
    assert "[REDACTED]" in receipt.evidence


def test_review_receipt_refuses_any_failed_or_malformed_check():
    candidate = _candidate()

    with pytest.raises(ValueError, match="checks must all pass"):
        build_review_receipt(
            kind="review",
            candidate_code_digest=candidate.code_digest,
            context=_review_context(candidate),
            checks=[{"name": "review", "passed": False, "evidence": "failed"}],
            attestation_key=ATTESTATION_KEY,
        )

    with pytest.raises(ValueError, match="checks must all pass"):
        build_review_receipt(
            kind="review",
            candidate_code_digest=candidate.code_digest,
            context=_review_context(candidate),
            checks=[{"name": "review", "passed": 1, "evidence": "not a boolean"}],
            attestation_key=ATTESTATION_KEY,
        )


def test_dead_claim_is_reclaimed_without_old_owner_removing_new_claim(tmp_path: Path):
    request = _request()
    first = FileEvaluationStore(tmp_path)
    assert first.reserve(request) is None
    claim_path = tmp_path / request.run_id / ".claim"
    stale = json.loads(claim_path.read_text(encoding="utf-8"))
    stale.update({"pid": 999_999_999, "process_start": "missing", "claim_token": "old"})
    claim_path.write_text(json.dumps(stale), encoding="utf-8")

    second = FileEvaluationStore(tmp_path)
    assert second.reserve(request) is None
    current = json.loads(claim_path.read_text(encoding="utf-8"))
    assert current["claim_token"] != "old"

    first.abandon(request.run_id)
    assert claim_path.is_file()
    second.abandon(request.run_id)
    assert not claim_path.exists()


# --- Regression coverage: definitive vs ambiguous acquisition failures --------
#
# A definitive acquire rejection (typed AcquisitionRejected, e.g. remote HTTP 409)
# proves no lease was created, so the evaluator must block WITHOUT issuing a blind
# recover()/cleanup that would destroy an unrelated or conflicting lease. A merely
# ambiguous acquisition failure (a possible orphan) must still take the verified
# recovery path.
from plugins.oc_orchestrator.evaluation import AcquisitionRejected  # noqa: E402


class _RejectingHost(RecordingHost):
    def acquire(self, request: EvaluationRequest) -> HostLease:
        self.events.append("acquire")
        self.acquire_calls += 1
        raise AcquisitionRejected("platform returned HTTP 409 for a conflicting lease")


class _AmbiguousHost(RecordingHost):
    def acquire(self, request: EvaluationRequest) -> HostLease:
        self.events.append("acquire")
        self.acquire_calls += 1
        raise RuntimeError("provisioning timed out; an orphan lease may exist")


def test_definitive_acquire_rejection_blocks_without_recover_or_delete(tmp_path: Path):
    host = _RejectingHost()
    store = FileEvaluationStore(tmp_path)
    request = _request()

    report = evaluate_candidate(request, host=host, store=store)

    assert report.status is EvaluationStatus.BLOCKED
    assert report.reason_code == "acquire_rejected"
    assert report.ready_for_human_approval is False
    assert report.cleanup.attempted is False
    # The definitive rejection must NOT trigger recover() (destructive cleanup).
    assert host.recover_calls == 0
    assert host.release_calls == 0
    assert host.events == ["acquire"]
    # No leftover cleanup intent that a later retry could turn into cleanup.
    assert not (tmp_path / request.run_id / "cleanup-intent.json").exists()
    assert not (tmp_path / request.run_id / "report.json").exists()


def test_definitive_rejection_is_retryable_and_never_recovers_on_retry(tmp_path: Path):
    host = _RejectingHost()
    store = FileEvaluationStore(tmp_path)
    request = _request()

    first = evaluate_candidate(request, host=host, store=store)
    second = evaluate_candidate(request, host=host, store=store)

    assert first.status is EvaluationStatus.BLOCKED
    assert second.reason_code == "acquire_rejected"
    # A retry re-attempts acquire and STILL never issues recover()/cleanup.
    assert host.acquire_calls == 2
    assert host.recover_calls == 0


def test_ambiguous_acquire_failure_follows_verified_recovery(tmp_path: Path):
    host = _AmbiguousHost()
    store = FileEvaluationStore(tmp_path)

    report = evaluate_candidate(_request(), host=host, store=store)

    assert report.status is EvaluationStatus.BLOCKED
    # An ambiguous failure keeps the safe orphan-recovery path.
    assert host.recover_calls == 1
    assert host.release_calls == 0
    assert host.events == ["acquire", "recover"]
    assert report.cleanup.attempted is True
    assert report.cleanup.confirmed_absent is True
