"""Deterministic kernel for candidate-bound engineering evaluations."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from pathlib import PurePosixPath
from typing import Any, Protocol


_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_RUN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,79}$")
_SUITE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,79}$")
_REPOSITORY_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_SECRET_KEY_PARTS = frozenset(
    {"authorization", "cookie", "password", "secret", "token"}
)
_SECRET_KEY_PATTERN = (
    r"(?:[a-z0-9]+[_-])*"
    r"(?:api[_-]?key|authorization|cookie|password|secret|token)"
    r"(?:[_-][a-z0-9]+)*"
)
_COOKIE_HEADER_RE = re.compile(
    r"(?im)^(?P<label>(?:set-)?cookie\s*:\s*)(?P<value>[^\r\n]*)$"
)
_SECRET_RE = re.compile(
    rf"(?i)(?P<label>[\"']?(?:{_SECRET_KEY_PATTERN})[\"']?)"
    r"(?P<sep>\s*[:=]\s*|\s+bearer\s+)"
    r"(?P<value>(?:(?:bearer|basic|token)\s+)?(?:[^\s,;\"']+|\"[^\"]*\"|'[^']*'))"
)
_CAMEL_SECRET_RE = re.compile(
    r"(?P<label>[\"']?[A-Za-z0-9]*(?:Token|Secret|Password|Cookie|Authorization|ApiKey)[\"']?)"
    r"(?P<sep>\s*[:=]\s*|\s+bearer\s+)"
    r"(?P<value>(?:(?:bearer|basic|token)\s+)?(?:[^\s,;\"']+|\"[^\"]*\"|'[^']*'))"
)


def _canonical_json(value: Any) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")


def _sha256(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value)).hexdigest()


def _is_secret_key(value: str) -> bool:
    unquoted = value.strip("\"'")
    canonical = _CAMEL_BOUNDARY_RE.sub("_", unquoted)
    parts = tuple(part for part in re.split(r"[^A-Za-z0-9]+", canonical.lower()) if part)
    return bool(
        _SECRET_KEY_PARTS.intersection(parts)
        or any(left == "api" and right == "key" for left, right in zip(parts, parts[1:]))
    )


def redact_evaluation_text(value: str) -> str:
    value = _COOKIE_HEADER_RE.sub(
        lambda match: f"{match.group('label')}[REDACTED]",
        value,
    )
    value = _SECRET_RE.sub(
        lambda match: f"{match.group('label')}{match.group('sep')}[REDACTED]",
        value,
    )
    return _CAMEL_SECRET_RE.sub(
        lambda match: f"{match.group('label')}{match.group('sep')}[REDACTED]",
        value,
    )


def _redact_structure(value: Any) -> Any:
    if isinstance(value, str):
        return redact_evaluation_text(value)
    if isinstance(value, list):
        return [_redact_structure(item) for item in value]
    if isinstance(value, tuple):
        return [_redact_structure(item) for item in value]
    if isinstance(value, dict):
        return {
            str(key): (
                "[REDACTED]"
                if _is_secret_key(str(key))
                else _redact_structure(item)
            )
            for key, item in value.items()
        }
    return value


def _checks_all_pass(checks: Any) -> bool:
    return bool(checks) and all(
        isinstance(check, dict)
        and isinstance(check.get("name"), str)
        and bool(check["name"].strip())
        and check.get("passed") is True
        and isinstance(check.get("evidence"), str)
        and bool(check["evidence"].strip())
        for check in checks
    )


def _validate_digest(value: str, name: str, pattern: re.Pattern[str]) -> None:
    if not pattern.fullmatch(value):
        raise ValueError(f"{name} must be a lowercase hexadecimal digest")


def _pid_exists(pid: int) -> bool:
    try:
        import psutil  # type: ignore

        return bool(psutil.pid_exists(pid))
    except Exception:
        if os.name == "nt":
            return False
        try:
            os.kill(pid, 0)  # windows-footgun: ok - POSIX fallback after Windows gate
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True


def candidate_code_digest(repository: str, base_sha: str, commit_sha: str, tree_sha: str) -> str:
    """Canonical digest available before bundle and artifact creation."""
    if not _REPOSITORY_RE.fullmatch(repository):
        raise ValueError("repository must use the owner/name form")
    for name, value in (("base_sha", base_sha), ("commit_sha", commit_sha), ("tree_sha", tree_sha)):
        _validate_digest(value, name, _SHA_RE)
    return _sha256(
        {
            "repository": repository,
            "base_sha": base_sha,
            "commit_sha": commit_sha,
            "tree_sha": tree_sha,
        }
    )


@dataclass(frozen=True)
class CandidateIdentity:
    repository: str
    base_sha: str
    commit_sha: str
    tree_sha: str
    bundle_sha256: str
    artifact_sha256: str

    def validate(self) -> None:
        if not _REPOSITORY_RE.fullmatch(self.repository):
            raise ValueError("repository must use the owner/name form")
        _validate_digest(self.base_sha, "base_sha", _SHA_RE)
        _validate_digest(self.commit_sha, "commit_sha", _SHA_RE)
        _validate_digest(self.tree_sha, "tree_sha", _SHA_RE)
        _validate_digest(self.bundle_sha256, "bundle_sha256", _DIGEST_RE)
        _validate_digest(self.artifact_sha256, "artifact_sha256", _DIGEST_RE)

    @property
    def digest(self) -> str:
        self.validate()
        return _sha256(asdict(self))

    @property
    def code_digest(self) -> str:
        self.validate()
        return candidate_code_digest(
            self.repository,
            self.base_sha,
            self.commit_sha,
            self.tree_sha,
        )


@dataclass(frozen=True)
class ReviewContext:
    repository: str
    spec_path: str
    spec_sha256: str
    candidate_manifest_sha256: str
    workflow_sha256: str
    model: str
    evaluation_suite: str

    def validate(self) -> None:
        if not _REPOSITORY_RE.fullmatch(self.repository):
            raise ValueError("review context repository must use owner/name form")
        spec = PurePosixPath(self.spec_path)
        if (
            not self.spec_path
            or len(self.spec_path) > 512
            or spec.is_absolute()
            or ".." in spec.parts
            or "\\" in self.spec_path
        ):
            raise ValueError("review context spec path must be a safe repository-relative path")
        _validate_digest(self.spec_sha256, "spec_sha256", _DIGEST_RE)
        _validate_digest(
            self.candidate_manifest_sha256,
            "candidate_manifest_sha256",
            _DIGEST_RE,
        )
        _validate_digest(self.workflow_sha256, "workflow_sha256", _DIGEST_RE)
        if not _SUITE_RE.fullmatch(self.model):
            raise ValueError("review context model identifier is invalid")
        if not _SUITE_RE.fullmatch(self.evaluation_suite):
            raise ValueError("review context evaluation suite is invalid")


@dataclass(frozen=True)
class ReviewReceipt:
    kind: str
    verdict: str
    candidate_code_digest: str
    repository: str
    spec_path: str
    spec_sha256: str
    candidate_manifest_sha256: str
    workflow_sha256: str
    model: str
    evaluation_suite: str
    evidence: str
    evidence_sha256: str
    signature: str

    @property
    def context(self) -> ReviewContext:
        return ReviewContext(
            repository=self.repository,
            spec_path=self.spec_path,
            spec_sha256=self.spec_sha256,
            candidate_manifest_sha256=self.candidate_manifest_sha256,
            workflow_sha256=self.workflow_sha256,
            model=self.model,
            evaluation_suite=self.evaluation_suite,
        )

    def validate(
        self,
        expected_code_digest: str,
        expected_context: ReviewContext,
        attestation_key: bytes,
    ) -> None:
        if self.kind not in {"review", "security"}:
            raise ValueError("review receipt kind must be review or security")
        if self.verdict.lower() != "pass":
            raise ValueError(f"{self.kind} receipt did not pass")
        _validate_digest(self.candidate_code_digest, "candidate_code_digest", _DIGEST_RE)
        if self.candidate_code_digest != expected_code_digest:
            raise ValueError(f"{self.kind} receipt is bound to another candidate")
        self.context.validate()
        expected_context.validate()
        if self.context != expected_context:
            raise ValueError(f"{self.kind} receipt is bound to another review context")
        if not self.evidence or len(self.evidence.encode("utf-8")) > 1024 * 1024:
            raise ValueError(f"{self.kind} receipt evidence is empty or too large")
        _validate_digest(self.evidence_sha256, "evidence_sha256", _DIGEST_RE)
        actual_evidence_digest = hashlib.sha256(self.evidence.encode("utf-8")).hexdigest()
        if not hmac.compare_digest(actual_evidence_digest, self.evidence_sha256):
            raise ValueError(f"{self.kind} receipt evidence digest does not match")
        try:
            payload = json.loads(self.evidence)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{self.kind} receipt evidence is not JSON") from exc
        if (
            not isinstance(payload, dict)
            or payload.get("schema_version") != 1
            or payload.get("kind") != self.kind
            or str(payload.get("verdict", "")).lower() != "pass"
            or payload.get("candidate_code_digest") != expected_code_digest
            or payload.get("context") != asdict(expected_context)
            or not _checks_all_pass(payload.get("checks"))
        ):
            raise ValueError(f"{self.kind} receipt evidence is incomplete or mismatched")
        _validate_digest(self.signature, "signature", _DIGEST_RE)
        expected_signature = _receipt_signature(
            self.kind,
            self.verdict,
            self.candidate_code_digest,
            self.context,
            self.evidence_sha256,
            attestation_key,
        )
        if not hmac.compare_digest(expected_signature, self.signature):
            raise ValueError(f"{self.kind} receipt attestation is invalid")


def _decode_attestation_key(value: str | bytes | None) -> bytes:
    if isinstance(value, bytes):
        key = value
    elif isinstance(value, str) and value:
        try:
            key = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        except (ValueError, TypeError) as exc:
            raise ValueError("review attestation key must be URL-safe base64") from exc
    else:
        raise ValueError("review attestation key is required")
    if len(key) < 32:
        raise ValueError("review attestation key must contain at least 32 bytes")
    return key


def _receipt_signature(
    kind: str,
    verdict: str,
    candidate_code_digest: str,
    context: ReviewContext,
    evidence_sha256: str,
    attestation_key: bytes,
) -> str:
    message = _canonical_json(
        {
            "kind": kind,
            "verdict": verdict.lower(),
            "candidate_code_digest": candidate_code_digest,
            "context": asdict(context),
            "evidence_sha256": evidence_sha256,
        }
    )
    return hmac.new(attestation_key, message, hashlib.sha256).hexdigest()


def build_review_receipt(
    *,
    kind: str,
    candidate_code_digest: str,
    context: ReviewContext,
    checks: list[dict[str, Any]],
    attestation_key: str | bytes,
    details: dict[str, Any] | None = None,
) -> ReviewReceipt:
    """Build a candidate-bound PASS receipt after an independent gate succeeds."""
    if kind not in {"review", "security"}:
        raise ValueError("review receipt kind must be review or security")
    _validate_digest(candidate_code_digest, "candidate_code_digest", _DIGEST_RE)
    context.validate()
    if not _checks_all_pass(checks):
        raise ValueError("review receipt checks must all pass with named evidence")
    evidence_payload = {
        "schema_version": 1,
        "kind": kind,
        "verdict": "pass",
        "candidate_code_digest": candidate_code_digest,
        "context": asdict(context),
        "checks": _redact_structure(checks),
        "details": _redact_structure(details or {}),
    }
    evidence = _canonical_json(evidence_payload).decode("utf-8")
    evidence_sha256 = hashlib.sha256(evidence.encode("utf-8")).hexdigest()
    key = _decode_attestation_key(attestation_key)
    return ReviewReceipt(
        kind=kind,
        verdict="pass",
        candidate_code_digest=candidate_code_digest,
        repository=context.repository,
        spec_path=context.spec_path,
        spec_sha256=context.spec_sha256,
        candidate_manifest_sha256=context.candidate_manifest_sha256,
        workflow_sha256=context.workflow_sha256,
        model=context.model,
        evaluation_suite=context.evaluation_suite,
        evidence=evidence,
        evidence_sha256=evidence_sha256,
        signature=_receipt_signature(
            kind,
            "pass",
            candidate_code_digest,
            context,
            evidence_sha256,
            key,
        ),
    )


@dataclass(frozen=True)
class EvaluationPolicy:
    environment: str
    ttl_seconds: int
    max_cost_micros: int

    def validate(self) -> None:
        if self.environment not in {"local_sandbox", "hetzner"}:
            raise ValueError("environment must be local_sandbox or hetzner")
        if not 300 <= self.ttl_seconds <= 7200:
            raise ValueError("ttl_seconds must be between 300 and 7200")
        if self.max_cost_micros <= 0:
            raise ValueError("max_cost_micros must be positive")


@dataclass(frozen=True)
class EvaluationRequest:
    run_id: str
    candidate: CandidateIdentity
    suite: str
    review_context: ReviewContext
    review_receipts: tuple[ReviewReceipt, ...]
    policy: EvaluationPolicy

    def validate(self, attestation_key: str | bytes | None) -> None:
        if not _RUN_ID_RE.fullmatch(self.run_id):
            raise ValueError("run_id contains unsafe characters or has an invalid length")
        if not _SUITE_RE.fullmatch(self.suite):
            raise ValueError("suite must be a non-empty allowlist identifier")
        self.candidate.validate()
        self.policy.validate()
        self.review_context.validate()
        if self.review_context.repository != self.candidate.repository:
            raise ValueError("review context repository does not match the candidate")
        if self.review_context.evaluation_suite != self.suite:
            raise ValueError("review context suite does not match the evaluation suite")
        if len(self.review_receipts) != 2:
            raise ValueError("exactly one review and one security receipt are required")
        kinds = {receipt.kind for receipt in self.review_receipts}
        if kinds != {"review", "security"}:
            raise ValueError("review and security receipts are both required")
        key = _decode_attestation_key(attestation_key)
        for receipt in self.review_receipts:
            receipt.validate(self.candidate.code_digest, self.review_context, key)

    @property
    def digest(self) -> str:
        return _sha256(_request_dict(self))


@dataclass(frozen=True)
class HostLease:
    id: str
    host: str
    cleanup_claim: dict[str, str] | None = None


@dataclass(frozen=True)
class HostExecution:
    candidate_digest: str
    command_exit_codes: tuple[int, ...]
    output: str


@dataclass(frozen=True)
class CleanupReceipt:
    attempted: bool
    confirmed_absent: bool
    detail: str


@dataclass(frozen=True)
class EvidenceReceipt:
    path: str
    sha256: str


class EvaluationStatus(str, Enum):
    PASSED = "passed"
    FAILED = "failed"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class EvaluationReport:
    run_id: str
    request_digest: str
    candidate_digest: str
    status: EvaluationStatus
    reason_code: str
    evidence: EvidenceReceipt
    cleanup: CleanupReceipt
    ready_for_human_approval: bool


@dataclass(frozen=True)
class _PendingAttempt:
    request_digest: str
    candidate_digest: str
    status: EvaluationStatus
    reason_code: str
    evidence: EvidenceReceipt


class EvaluationHost(Protocol):
    def acquire(self, request: EvaluationRequest) -> HostLease: ...

    def execute(self, lease: HostLease, request: EvaluationRequest) -> HostExecution: ...

    def release(self, lease: HostLease) -> CleanupReceipt: ...

    def recover(
        self,
        request: EvaluationRequest,
        cleanup_claim: dict[str, str] | None = None,
    ) -> CleanupReceipt: ...


class IdempotencyConflict(RuntimeError):
    """A run identifier was reused for a different immutable request."""


class AcquisitionRejected(RuntimeError):
    """A host definitively refused to provision, leaving no owned resource.

    Raised by ``EvaluationHost.acquire`` when the acquisition is rejected in a
    way that proves the evaluator never obtained (and does not own) a lease --
    for example a remote platform returning HTTP 409 for a run id already bound
    to a different or concurrent lease. The evaluator must block WITHOUT issuing
    a blind cleanup, because deleting an unidentified or conflicting lease would
    destroy a resource this run never created. It is distinct from an *ambiguous*
    acquisition failure (a possibly-created orphan), which stays on the verified
    recovery path.
    """


class EvaluationInProgress(RuntimeError):
    """An identical request already has an evaluator holding its claim."""


class EvidenceIntegrityError(RuntimeError):
    """A completed report no longer has the exact durable evidence it names."""


def _cleanup_confirmed(cleanup: CleanupReceipt) -> bool:
    return cleanup.attempted is True and cleanup.confirmed_absent is True


def _candidate_dict(candidate: CandidateIdentity) -> dict[str, str]:
    return asdict(candidate)


def _request_dict(request: EvaluationRequest) -> dict[str, Any]:
    return {
        "run_id": request.run_id,
        "candidate": _candidate_dict(request.candidate),
        "suite": request.suite,
        "review_context": asdict(request.review_context),
        "review_receipts": [
            asdict(receipt) for receipt in sorted(request.review_receipts, key=lambda item: item.kind)
        ],
        "policy": asdict(request.policy),
    }


def _report_dict(report: EvaluationReport) -> dict[str, Any]:
    return {
        "run_id": report.run_id,
        "request_digest": report.request_digest,
        "candidate_digest": report.candidate_digest,
        "status": report.status.value,
        "reason_code": report.reason_code,
        "evidence": asdict(report.evidence),
        "cleanup": asdict(report.cleanup),
        "ready_for_human_approval": report.ready_for_human_approval,
    }


def _report_from_dict(value: dict[str, Any]) -> EvaluationReport:
    return EvaluationReport(
        run_id=value["run_id"],
        request_digest=value["request_digest"],
        candidate_digest=value["candidate_digest"],
        status=EvaluationStatus(value["status"]),
        reason_code=value["reason_code"],
        evidence=EvidenceReceipt(**value["evidence"]),
        cleanup=CleanupReceipt(**value["cleanup"]),
        ready_for_human_approval=bool(value["ready_for_human_approval"]),
    )


class FileEvaluationStore:
    """Owner-only, idempotent file store for request, evidence, and report."""

    def __init__(
        self,
        root: Path | str,
        *,
        review_attestation_key: str | bytes | None = None,
    ) -> None:
        self.root = Path(root).resolve()
        self.review_attestation_key = (
            review_attestation_key
            if review_attestation_key is not None
            else os.environ.get("OC_REVIEW_ATTESTATION_KEY")
        )
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.root, 0o700)
        self._claim_tokens: dict[str, str] = {}

    def reserve(self, request: EvaluationRequest) -> EvaluationReport | None:
        request.validate(self.review_attestation_key)
        run_dir = self._run_dir(request.run_id)
        request_path = run_dir / "request.json"
        report_path = run_dir / "report.json"
        claim_path = run_dir / ".claim"
        request_bytes = _canonical_json(
            {"request_digest": request.digest, "request": _request_dict(request)}
        )

        if request_path.exists():
            persisted = json.loads(request_path.read_text(encoding="utf-8"))
            if persisted.get("request_digest") != request.digest:
                raise IdempotencyConflict(
                    f"run_id {request.run_id!r} is already bound to another request"
                )
        else:
            try:
                self._write_exclusive(request_path, request_bytes)
            except FileExistsError:
                persisted = json.loads(request_path.read_text(encoding="utf-8"))
                if persisted.get("request_digest") != request.digest:
                    raise IdempotencyConflict(
                        f"run_id {request.run_id!r} is already bound to another request"
                    )

        if report_path.exists():
            report = _report_from_dict(json.loads(report_path.read_text(encoding="utf-8")))
            if report.request_digest != request.digest:
                raise IdempotencyConflict(
                    f"run_id {request.run_id!r} has a mismatched completed report"
                )
            self._verify_completed_evidence(report, run_dir)
            return report

        while True:
            claim_token = secrets.token_hex(32)
            claim = {
                "request_digest": request.digest,
                "claim_token": claim_token,
                "pid": os.getpid(),
                "process_start": self._process_start(os.getpid()),
            }
            try:
                self._write_exclusive(claim_path, _canonical_json(claim))
            except FileExistsError as exc:
                try:
                    existing_claim = json.loads(claim_path.read_text(encoding="utf-8"))
                except (FileNotFoundError, json.JSONDecodeError):
                    existing_claim = None
                if isinstance(existing_claim, dict) and self._claim_is_live(existing_claim):
                    raise EvaluationInProgress(
                        f"evaluation {request.run_id!r} is already in progress"
                    ) from exc
                stale_path = claim_path.with_name(
                    f".claim.stale.{os.getpid()}.{secrets.token_hex(8)}"
                )
                try:
                    os.replace(claim_path, stale_path)
                except FileNotFoundError:
                    continue
                stale_path.unlink(missing_ok=True)
                continue
            self._claim_tokens[request.run_id] = claim_token
            break
        return None

    def write_evidence(self, request: EvaluationRequest, payload: dict[str, Any]) -> EvidenceReceipt:
        path = self._run_dir(request.run_id) / "evidence.json"
        data = _canonical_json(payload) + b"\n"
        self._write_atomic(path, data)
        return EvidenceReceipt(path=str(path), sha256=hashlib.sha256(data).hexdigest())

    def record_cleanup_intent(
        self,
        request: EvaluationRequest,
        cleanup_claim: dict[str, str] | None = None,
    ) -> None:
        path = self._run_dir(request.run_id) / "cleanup-intent.json"
        value: dict[str, Any] = {
            "request_digest": request.digest,
            "candidate_digest": request.candidate.digest,
        }
        if cleanup_claim is not None:
            value["cleanup_claim"] = dict(cleanup_claim)
        if not path.exists():
            try:
                self._write_exclusive(path, _canonical_json(value))
            except FileExistsError:
                self.record_cleanup_intent(request, cleanup_claim=cleanup_claim)
            return

        existing = self._load_cleanup_intent(request)
        if cleanup_claim is None:
            return
        existing_claim = existing.get("cleanup_claim")
        if existing_claim == cleanup_claim:
            return
        if existing_claim is not None:
            if (
                isinstance(existing_claim, dict)
                and existing_claim.get("requestDigest") == cleanup_claim.get("requestDigest")
                and "leaseId" not in existing_claim
                and isinstance(cleanup_claim.get("leaseId"), str)
            ):
                existing["cleanup_claim"] = dict(cleanup_claim)
                self._write_atomic(path, _canonical_json(existing))
                return
            raise IdempotencyConflict("cleanup intent is bound to another request")
        existing["cleanup_claim"] = dict(cleanup_claim)
        self._write_atomic(path, _canonical_json(existing))

    def _load_cleanup_intent(self, request: EvaluationRequest) -> dict[str, Any]:
        path = self._run_dir(request.run_id) / "cleanup-intent.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise EvidenceIntegrityError("cleanup intent is not valid JSON") from exc
        if (
            not isinstance(payload, dict)
            or payload.get("request_digest") != request.digest
            or payload.get("candidate_digest") != request.candidate.digest
        ):
            raise IdempotencyConflict("cleanup intent is bound to another request")
        claim = payload.get("cleanup_claim")
        if claim is not None and (
            not isinstance(claim, dict)
            or not all(isinstance(key, str) and isinstance(value, str) for key, value in claim.items())
        ):
            raise EvidenceIntegrityError("cleanup claim is invalid")
        return payload

    def load_cleanup_claim(self, request: EvaluationRequest) -> dict[str, str] | None:
        path = self._run_dir(request.run_id) / "cleanup-intent.json"
        if not path.exists():
            return None
        payload = self._load_cleanup_intent(request)
        claim = payload.get("cleanup_claim")
        return dict(claim) if isinstance(claim, dict) else None

    def has_cleanup_intent(self, request: EvaluationRequest) -> bool:
        path = self._run_dir(request.run_id) / "cleanup-intent.json"
        if not path.exists():
            return False
        self._load_cleanup_intent(request)
        return True

    def write_pending_attempt(
        self,
        request: EvaluationRequest,
        *,
        status: EvaluationStatus,
        reason_code: str,
        evidence: EvidenceReceipt,
    ) -> None:
        value = {
            "request_digest": request.digest,
            "candidate_digest": request.candidate.digest,
            "status": status.value,
            "reason_code": reason_code,
            "evidence": asdict(evidence),
        }
        self._write_atomic(
            self._run_dir(request.run_id) / "pending-attempt.json",
            _canonical_json(value) + b"\n",
        )

    def load_pending_attempt(self, request: EvaluationRequest) -> _PendingAttempt | None:
        run_dir = self._run_dir(request.run_id)
        path = run_dir / "pending-attempt.json"
        if not path.exists():
            return None
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            attempt = _PendingAttempt(
                request_digest=value["request_digest"],
                candidate_digest=value["candidate_digest"],
                status=EvaluationStatus(value["status"]),
                reason_code=value["reason_code"],
                evidence=EvidenceReceipt(**value["evidence"]),
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise EvidenceIntegrityError("pending evaluation attempt is invalid") from exc
        if (
            attempt.request_digest != request.digest
            or attempt.candidate_digest != request.candidate.digest
        ):
            raise IdempotencyConflict("pending evaluation attempt is bound to another request")
        self._verify_evidence_receipt(attempt.evidence, run_dir)
        return attempt

    def clear_cleanup_state(self, request: EvaluationRequest) -> None:
        run_dir = self._run_dir(request.run_id)
        (run_dir / "cleanup-intent.json").unlink(missing_ok=True)
        (run_dir / "pending-attempt.json").unlink(missing_ok=True)

    def finish(self, report: EvaluationReport) -> None:
        run_dir = self._run_dir(report.run_id)
        self._assert_claim_owner(report.run_id)
        self._write_atomic(run_dir / "report.json", _canonical_json(_report_dict(report)) + b"\n")
        self._release_claim(report.run_id)

    def abandon(self, run_id: str) -> None:
        self._release_claim(run_id)

    def _run_dir(self, run_id: str) -> Path:
        if not _RUN_ID_RE.fullmatch(run_id):
            raise ValueError("unsafe run_id")
        path = self.root / run_id
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(path, 0o700)
        return path

    @staticmethod
    def _process_start(pid: int) -> str:
        try:
            tail = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1]
            return tail.split()[19]
        except (OSError, IndexError):
            return ""

    @classmethod
    def _claim_is_live(cls, claim: dict[str, Any]) -> bool:
        pid = claim.get("pid")
        if not isinstance(pid, int) or pid <= 0:
            return False
        if not _pid_exists(pid):
            return False
        expected_start = claim.get("process_start")
        actual_start = cls._process_start(pid)
        if isinstance(expected_start, str) and expected_start and actual_start:
            return hmac.compare_digest(expected_start, actual_start)
        return True

    def _assert_claim_owner(self, run_id: str) -> None:
        token = self._claim_tokens.get(run_id)
        if token is None:
            raise EvaluationInProgress(f"evaluation {run_id!r} claim is not owned by this process")
        claim_path = self._run_dir(run_id) / ".claim"
        try:
            claim = json.loads(claim_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise EvaluationInProgress(f"evaluation {run_id!r} claim was lost") from exc
        if not isinstance(claim, dict) or not hmac.compare_digest(
            str(claim.get("claim_token", "")), token
        ):
            raise EvaluationInProgress(f"evaluation {run_id!r} claim changed owners")

    def _release_claim(self, run_id: str) -> None:
        token = self._claim_tokens.pop(run_id, None)
        if token is None:
            return
        claim_path = self._run_dir(run_id) / ".claim"
        try:
            claim = json.loads(claim_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(claim, dict) and hmac.compare_digest(
            str(claim.get("claim_token", "")), token
        ):
            claim_path.unlink(missing_ok=True)

    @staticmethod
    def _verify_completed_evidence(report: EvaluationReport, run_dir: Path) -> None:
        FileEvaluationStore._verify_evidence_receipt(report.evidence, run_dir)

    @staticmethod
    def _verify_evidence_receipt(evidence: EvidenceReceipt, run_dir: Path) -> None:
        expected = (run_dir / "evidence.json").resolve()
        evidence_path = Path(evidence.path)
        if evidence_path.is_symlink() or evidence_path.resolve() != expected or not expected.is_file():
            raise EvidenceIntegrityError("completed evaluation evidence is missing or misplaced")
        data = expected.read_bytes()
        actual = hashlib.sha256(data).hexdigest()
        if not hmac.compare_digest(actual, evidence.sha256):
            raise EvidenceIntegrityError("completed evaluation evidence digest does not match")

    @staticmethod
    def _write_exclusive(path: Path, data: bytes) -> None:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        except BaseException:
            path.unlink(missing_ok=True)
            raise

    @staticmethod
    def _write_atomic(path: Path, data: bytes) -> None:
        temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, path)
            os.chmod(path, 0o600)
        finally:
            temp.unlink(missing_ok=True)


def evaluate_candidate(
    request: EvaluationRequest,
    *,
    host: EvaluationHost,
    store: FileEvaluationStore,
) -> EvaluationReport:
    """Evaluate exactly one immutable candidate and confirm resource cleanup."""
    request.validate(store.review_attestation_key)
    existing = store.reserve(request)
    if existing is not None:
        return existing

    try:
        cleanup_claim_for = getattr(host, "cleanup_claim_for", None)
        initial_cleanup_claim = (
            cleanup_claim_for(request) if callable(cleanup_claim_for) else None
        )
        if store.has_cleanup_intent(request):
            pending = store.load_pending_attempt(request)
            cleanup_claim = store.load_cleanup_claim(request)
            try:
                cleanup = host.recover(request, cleanup_claim)
                cleanup = CleanupReceipt(
                    attempted=cleanup.attempted,
                    confirmed_absent=cleanup.confirmed_absent,
                    detail=redact_evaluation_text(cleanup.detail),
                )
            except Exception as exc:  # noqa: BLE001 - uncertainty must remain retryable
                cleanup = CleanupReceipt(
                    attempted=True,
                    confirmed_absent=False,
                    detail=redact_evaluation_text(str(exc)),
                )

            if pending is None:
                evidence = store.write_evidence(
                    request,
                    {
                        "schema_version": 1,
                        "run_id": request.run_id,
                        "request_digest": request.digest,
                        "candidate": _candidate_dict(request.candidate),
                        "candidate_digest": request.candidate.digest,
                        "suite": request.suite,
                        "recovery": "orphaned cleanup intent",
                        "cleanup": asdict(cleanup),
                    },
                )
                recovered_status = EvaluationStatus.BLOCKED
                recovered_reason = (
                    "orphan_cleanup_recovered"
                    if _cleanup_confirmed(cleanup)
                    else "cleanup_unverified"
                )
            else:
                evidence = pending.evidence
                recovered_status = (
                    pending.status if _cleanup_confirmed(cleanup) else EvaluationStatus.BLOCKED
                )
                recovered_reason = (
                    pending.reason_code if _cleanup_confirmed(cleanup) else "cleanup_unverified"
                )

            recovered_report = EvaluationReport(
                run_id=request.run_id,
                request_digest=request.digest,
                candidate_digest=request.candidate.digest,
                status=recovered_status,
                reason_code=recovered_reason,
                evidence=evidence,
                cleanup=cleanup,
                ready_for_human_approval=(
                    recovered_status is EvaluationStatus.PASSED and _cleanup_confirmed(cleanup)
                ),
            )
            if _cleanup_confirmed(cleanup):
                store.finish(recovered_report)
                store.clear_cleanup_state(request)
            else:
                store.abandon(request.run_id)
            return recovered_report

        store.record_cleanup_intent(request, cleanup_claim=initial_cleanup_claim)
        lease: HostLease | None = None
        execution: HostExecution | None = None
        execution_error: str | None = None
        reason_code = "execution_unavailable"
        status = EvaluationStatus.BLOCKED
        evidence: EvidenceReceipt | None = None
        acquire_rejected = False

        try:
            # A definitive acquisition rejection (typed, never message-matched)
            # proves no lease was created and must NOT trigger a blind cleanup
            # that would delete an unidentified or conflicting resource. It is
            # caught only around acquire; a rejection surfaced during execution
            # means a real lease exists and must still be released.
            try:
                lease = host.acquire(request)
            except AcquisitionRejected as exc:
                acquire_rejected = True
                reason_code = "acquire_rejected"
                execution_error = redact_evaluation_text(str(exc))
            except Exception as exc:  # noqa: BLE001 - ambiguous failure stays recoverable
                execution_error = redact_evaluation_text(str(exc))
            else:
                if lease.cleanup_claim is not None:
                    store.record_cleanup_intent(request, cleanup_claim=lease.cleanup_claim)

            if lease is not None:
                try:
                    execution = host.execute(lease, request)
                    if execution.candidate_digest != request.candidate.digest:
                        reason_code = "candidate_mismatch"
                    elif not execution.command_exit_codes:
                        reason_code = "empty_execution"
                    elif any(code != 0 for code in execution.command_exit_codes):
                        status = EvaluationStatus.FAILED
                        reason_code = "suite_failed"
                    else:
                        status = EvaluationStatus.PASSED
                        reason_code = "passed"
                except Exception as exc:  # noqa: BLE001 - failure becomes durable evidence
                    execution_error = redact_evaluation_text(str(exc))

            evidence = store.write_evidence(
                request,
                {
                    "schema_version": 1,
                    "run_id": request.run_id,
                    "request_digest": request.digest,
                    "candidate": _candidate_dict(request.candidate),
                    "candidate_digest": request.candidate.digest,
                    "suite": request.suite,
                    "review_receipts": [asdict(receipt) for receipt in request.review_receipts],
                    "acquire_rejected": acquire_rejected,
                    "lease_id": lease.id if lease else None,
                    "observed_candidate_digest": (
                        execution.candidate_digest if execution else None
                    ),
                    "command_exit_codes": list(execution.command_exit_codes) if execution else [],
                    "output": redact_evaluation_text(execution.output) if execution else "",
                    "error": execution_error,
                },
            )
            if not acquire_rejected:
                store.write_pending_attempt(
                    request,
                    status=status,
                    reason_code=reason_code,
                    evidence=evidence,
                )
        finally:
            if acquire_rejected:
                # No lease was ever created; blind recovery here would clean up a
                # conflicting or unrelated lease. Attempt nothing and block.
                cleanup = CleanupReceipt(
                    attempted=False,
                    confirmed_absent=False,
                    detail="acquisition definitively rejected; no owned lease to clean up",
                )
            else:
                try:
                    if lease is None:
                        cleanup = host.recover(request, store.load_cleanup_claim(request))
                    else:
                        cleanup = host.release(lease)
                    cleanup = CleanupReceipt(
                        attempted=cleanup.attempted,
                        confirmed_absent=cleanup.confirmed_absent,
                        detail=redact_evaluation_text(cleanup.detail),
                    )
                except Exception as exc:  # noqa: BLE001 - uncertainty must block
                    cleanup = CleanupReceipt(
                        attempted=True,
                        confirmed_absent=False,
                        detail=redact_evaluation_text(str(exc)),
                    )

        if evidence is None:
            raise RuntimeError("evaluation evidence was not persisted")

        if acquire_rejected:
            # A definitive rejection created nothing to orphan; drop the
            # pre-acquire cleanup intent so a later retry cannot mistake it for
            # an orphan and issue destructive cleanup.
            report = EvaluationReport(
                run_id=request.run_id,
                request_digest=request.digest,
                candidate_digest=request.candidate.digest,
                status=EvaluationStatus.BLOCKED,
                reason_code=reason_code,
                evidence=evidence,
                cleanup=cleanup,
                ready_for_human_approval=False,
            )
            store.clear_cleanup_state(request)
            store.abandon(request.run_id)
            return report

        if not _cleanup_confirmed(cleanup):
            status = EvaluationStatus.BLOCKED
            reason_code = "cleanup_unverified"

        report = EvaluationReport(
            run_id=request.run_id,
            request_digest=request.digest,
            candidate_digest=request.candidate.digest,
            status=status,
            reason_code=reason_code,
            evidence=evidence,
            cleanup=cleanup,
            ready_for_human_approval=(
                status is EvaluationStatus.PASSED and _cleanup_confirmed(cleanup)
            ),
        )
        if _cleanup_confirmed(cleanup):
            store.finish(report)
            store.clear_cleanup_state(request)
        else:
            # A cleanup-pending result is retryable. Do not cache it as the
            # terminal report or a later invocation would bypass recovery.
            store.abandon(request.run_id)
        return report
    except BaseException:
        store.abandon(request.run_id)
        raise
