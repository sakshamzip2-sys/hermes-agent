"""Assurance parent: deterministic synthesis of two independent receipts.

Implements ADR 0005 D7.  Correctness review and security review stay
analytically independent -- fresh contexts, separate receipts, no shared
transcript -- while presenting one operational release gate.

The synthesizer is a pure function, deliberately.  Combining two verdicts
is exactly the kind of judgement an LLM will happily rationalize its way
through ("the security concern seems minor given the correctness pass"),
and that rationalization is the failure mode a release gate exists to
prevent.  Security ``REJECT``/``BLOCKED`` dominates.  Disagreement is an
escalation, never a vote and never a silent downgrade.
"""

from __future__ import annotations

import hashlib
import hmac
import json

from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence

__all__ = [
    "VERDICTS",
    "CHILD_KINDS",
    "IDENTITY_FIELDS",
    "AssuranceError",
    "InvalidReceipt",
    "Receipt",
    "Synthesis",
    "canonical_payload",
    "compute_attestation",
    "verify_attestation",
    "validate_receipt",
    "looks_like_trace_data",
    "synthesize",
]

VERDICTS = ("PASS", "REVISE", "REJECT", "BLOCKED")

CHILD_KINDS = ("review", "security")

#: Identity a child receipt must be bound to.  A receipt that graded a
#: different commit or a different spec is not evidence about this
#: candidate, however green it looks.
#: Must match ``run_ledger.IDENTITY_FIELDS`` exactly.  A shorter set here
#: meant a receipt produced under a different task contract or a different
#: instruction bundle was accepted as evidence about this candidate.
IDENTITY_FIELDS = (
    "repository",
    "base_sha",
    "head_sha",
    "spec_sha256",
    "task_contract_sha256",
    "instruction_bundle_sha256",
)

#: Identity fields that must be *present*, not merely equal.  ``head_sha``
#: is excluded because a stage may legitimately grade a candidate that has
#: not produced one; everything else must be named.
REQUIRED_IDENTITY_FIELDS = (
    "repository",
    "base_sha",
    "spec_sha256",
    "task_contract_sha256",
    "instruction_bundle_sha256",
)


class AssuranceError(Exception):
    """Base class for assurance failures."""


class InvalidReceipt(AssuranceError):
    """A receipt that cannot be trusted as evidence about this candidate."""


@dataclass(frozen=True)
class Receipt:
    """One assurance child's signed/attested result."""

    kind: str
    verdict: str
    input_identity: Mapping[str, Any]
    run_id: Optional[int] = None
    external_session_id: Optional[str] = None
    findings: Sequence[Mapping[str, Any]] = field(default_factory=tuple)
    receipt_ref: Optional[str] = None
    attestation: Optional[str] = None


@dataclass(frozen=True)
class Synthesis:
    """The parent's deterministic verdict."""

    verdict: str
    reasons: tuple[str, ...]
    escalate: bool
    failure_class: Optional[str]
    review_findings: tuple[Mapping[str, Any], ...] = ()
    security_findings: tuple[Mapping[str, Any], ...] = ()

    @property
    def released(self) -> bool:
        return self.verdict == "PASS"


#: Attribute sets characteristic of Langfuse-style trace payloads.  Traces
#: are agent-writable diagnostic telemetry; accepting one as a receipt
#: would invert the evidence hierarchy the whole gate depends on.
_TRACE_MARKERS = (
    "trace_id",
    "traceId",
    "observation_id",
    "observationId",
    "spans",
    "traceparent",
)


def looks_like_trace_data(candidate: Any) -> bool:
    """True when *candidate* smells like tracing telemetry, not a receipt."""
    if isinstance(candidate, Mapping):
        return any(marker in candidate for marker in _TRACE_MARKERS)
    return any(hasattr(candidate, marker) for marker in _TRACE_MARKERS)


def canonical_payload(receipt: "Receipt") -> str:
    """The exact bytes an attestation covers.

    Deliberately excludes ``findings`` and ``receipt_ref``: the binding is
    over *what was decided about which candidate by whom*, so a receipt
    cannot be re-pointed at a different commit or have its verdict flipped,
    while prose may still be reformatted.
    """
    return json.dumps(
        {
            "kind": receipt.kind,
            "verdict": receipt.verdict,
            "input_identity": {
                k: (receipt.input_identity or {}).get(k) for k in IDENTITY_FIELDS
            },
            "run_id": receipt.run_id,
            "external_session_id": receipt.external_session_id,
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def compute_attestation(receipt: "Receipt", key: bytes) -> str:
    """HMAC-SHA256 over :func:`canonical_payload`."""
    return hmac.new(key, canonical_payload(receipt).encode("utf-8"), hashlib.sha256).hexdigest()


def verify_attestation(receipt: "Receipt", key: bytes) -> bool:
    """Constant-time check that *receipt* was issued by a holder of *key*."""
    if not receipt.attestation:
        return False
    return hmac.compare_digest(compute_attestation(receipt, key), receipt.attestation)


def validate_receipt(
    receipt: Any,
    parent_identity: Mapping[str, Any],
    *,
    expected_kind: str,
    attestation_key: Optional[bytes] = None,
) -> Receipt:
    """Verify a child receipt against the parent's candidate identity."""
    if receipt is None:
        raise InvalidReceipt(f"{expected_kind} receipt is missing")
    if looks_like_trace_data(receipt):
        raise InvalidReceipt(
            f"{expected_kind} receipt looks like trace telemetry; traces are "
            "diagnostic and are never release evidence"
        )
    if not isinstance(receipt, Receipt):
        raise InvalidReceipt(
            f"{expected_kind} receipt is not a Receipt "
            f"(got {type(receipt).__name__})"
        )
    if receipt.kind != expected_kind:
        raise InvalidReceipt(
            f"expected a {expected_kind!r} receipt, got {receipt.kind!r}"
        )
    if receipt.verdict not in VERDICTS:
        raise InvalidReceipt(
            f"{expected_kind} receipt carries unknown verdict {receipt.verdict!r}"
        )
    # Presence first, then equality. ``None == None`` is not a binding:
    # two receipts bound to nothing would otherwise satisfy "bound to the
    # same identity" and release a candidate whose commit was never named.
    for name in REQUIRED_IDENTITY_FIELDS:
        if not parent_identity.get(name):
            raise InvalidReceipt(
                f"assurance parent does not name {name}; there is no candidate "
                "identity to bind a receipt to"
            )
        if not (receipt.input_identity or {}).get(name):
            raise InvalidReceipt(
                f"{expected_kind} receipt does not name {name}; an unbound "
                "receipt is not evidence about this candidate"
            )

    for name in IDENTITY_FIELDS:
        expected = parent_identity.get(name)
        actual = (receipt.input_identity or {}).get(name)
        if expected != actual:
            raise InvalidReceipt(
                f"{expected_kind} receipt is bound to {name}={actual!r} but the "
                f"assurance parent is {name}={expected!r}; it is not evidence "
                "about this candidate"
            )

    # Fail closed. Without this the gate was structural only: anything that
    # could call synthesize() could construct a PASS, so forging a receipt
    # required no key at all -- which undercut the whole reason for keeping
    # the attestation key out of worker environments.
    if attestation_key is None:
        raise InvalidReceipt(
            f"{expected_kind} receipt cannot be authenticated: no attestation "
            "key supplied (fail-closed)"
        )
    if not verify_attestation(receipt, attestation_key):
        raise InvalidReceipt(
            f"{expected_kind} receipt attestation does not verify; it was not "
            "issued by a holder of the attestation key"
        )
    return receipt


def synthesize(
    parent_identity: Mapping[str, Any],
    review_receipt: Any,
    security_receipt: Any,
    *,
    attestation_key: Optional[bytes] = None,
) -> Synthesis:
    """Combine both children into one release verdict.

    ``PASS`` requires two valid ``PASS`` receipts bound to the same
    candidate.  Everything else -- a veto, a disagreement, a missing or
    unparseable receipt, an identity mismatch -- is ``BLOCKED``.
    """
    reasons: list[str] = []
    review: Optional[Receipt] = None
    security: Optional[Receipt] = None
    failure_class: Optional[str] = None

    try:
        review = validate_receipt(
            review_receipt, parent_identity, expected_kind="review",
            attestation_key=attestation_key,
        )
    except InvalidReceipt as exc:
        reasons.append(f"review: {exc}")
        failure_class = (
            "receipt_missing" if review_receipt is None else "receipt_invalid"
        )

    try:
        security = validate_receipt(
            security_receipt, parent_identity, expected_kind="security",
            attestation_key=attestation_key,
        )
    except InvalidReceipt as exc:
        reasons.append(f"security: {exc}")
        if failure_class is None:
            failure_class = (
                "receipt_missing" if security_receipt is None else "receipt_invalid"
            )

    review_findings = tuple(review.findings) if review else ()
    security_findings = tuple(security.findings) if security else ()

    if review is None or security is None:
        return Synthesis(
            verdict="BLOCKED",
            reasons=tuple(reasons),
            escalate=True,
            failure_class=failure_class or "receipt_invalid",
            review_findings=review_findings,
            security_findings=security_findings,
        )

    # Security veto is dominant and is evaluated before agreement, so a
    # correctness PASS can never soften it.
    # Any security non-PASS escalates. A REJECT against a clean correctness
    # review is the maximal disagreement -- routing it as a routine block
    # loops the pipeline instead of paging a human, which is precisely the
    # outcome a security veto exists to produce.
    if security.verdict in ("REJECT", "BLOCKED", "REVISE"):
        return Synthesis(
            verdict="BLOCKED",
            reasons=(f"security veto: {security.verdict}",),
            escalate=True,
            failure_class="security_veto",
            review_findings=review_findings,
            security_findings=security_findings,
        )

    if review.verdict in ("REJECT", "BLOCKED", "REVISE"):
        return Synthesis(
            verdict="BLOCKED",
            reasons=(f"correctness verdict: {review.verdict}",),
            # REVISE is the one verdict that means "loop back to build";
            # REJECT and BLOCKED are judgements that need a human.
            escalate=review.verdict in ("REJECT", "BLOCKED"),
            failure_class="receipt_invalid" if review.verdict == "BLOCKED" else None,
            review_findings=review_findings,
            security_findings=security_findings,
        )

    if review.verdict == "PASS" and security.verdict == "PASS":
        # Independence must be *demonstrated*, not merely not-contradicted.
        # Checking only "both present and equal" left the trivial bypass of
        # omitting the field -- the one case a coordinator running both
        # reviews in a single context would produce.
        independence_problem = None
        if not review.external_session_id or not security.external_session_id:
            independence_problem = (
                "a child did not report an external session; independence "
                "cannot be established"
            )
        elif review.external_session_id == security.external_session_id:
            independence_problem = (
                "children shared an external session; not independent"
            )
        elif review.run_id is not None and review.run_id == security.run_id:
            independence_problem = "children shared a run id; not independent"
        if independence_problem is not None:
            # Two receipts from one session are one opinion wearing two hats.
            return Synthesis(
                verdict="BLOCKED",
                reasons=(independence_problem,),
                escalate=True,
                failure_class="receipt_invalid",
                review_findings=review_findings,
                security_findings=security_findings,
            )
        return Synthesis(
            verdict="PASS",
            reasons=(),
            escalate=False,
            failure_class=None,
            review_findings=review_findings,
            security_findings=security_findings,
        )

    # Reachable only if VERDICTS grows without this function growing with
    # it. Fail closed rather than fall through to an implicit pass.
    return Synthesis(
        verdict="BLOCKED",
        reasons=(
            f"unhandled verdict combination: review={review.verdict!r} "
            f"security={security.verdict!r}",
        ),
        escalate=True,
        failure_class="internal_error",
        review_findings=review_findings,
        security_findings=security_findings,
    )
