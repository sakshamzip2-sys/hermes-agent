"""Candidate-bound engineering evaluation primitives.

This package deliberately stops at producing a cleanup-confirmed evidence
bundle for a human approval gate. It has no production release surface.
"""

from .core import (
    AcquisitionRejected,
    CandidateIdentity,
    CleanupReceipt,
    EvaluationHost,
    EvaluationInProgress,
    EvaluationPolicy,
    EvaluationReport,
    EvaluationRequest,
    EvaluationStatus,
    EvidenceReceipt,
    EvidenceIntegrityError,
    FileEvaluationStore,
    HostExecution,
    HostLease,
    IdempotencyConflict,
    ReviewContext,
    ReviewReceipt,
    build_review_receipt,
    candidate_code_digest,
    evaluate_candidate,
    redact_evaluation_text,
)

__all__ = [
    "AcquisitionRejected",
    "CandidateIdentity",
    "CleanupReceipt",
    "EvaluationHost",
    "EvaluationInProgress",
    "EvaluationPolicy",
    "EvaluationReport",
    "EvaluationRequest",
    "EvaluationStatus",
    "EvidenceReceipt",
    "EvidenceIntegrityError",
    "FileEvaluationStore",
    "HostExecution",
    "HostLease",
    "IdempotencyConflict",
    "ReviewContext",
    "ReviewReceipt",
    "build_review_receipt",
    "candidate_code_digest",
    "evaluate_candidate",
    "redact_evaluation_text",
]
