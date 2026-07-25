"""Assurance synthesis tests: veto dominance, receipt binding, independence.

Pure-function tests. No database, no network, no model call.
"""

from __future__ import annotations

import dataclasses

import pytest

from hermes_cli import assurance
from hermes_cli.assurance import InvalidReceipt, Receipt

KEY = b"test-attestation-key-not-a-real-secret"


def _synth(parent, review, security, *, attestation_key=KEY):
    return assurance.synthesize(parent, review, security, attestation_key=attestation_key)


PARENT = {
    "repository": "Open-Computer-AI/OpenComputerV2",
    "base_sha": "a" * 40,
    "head_sha": "b" * 40,
    "spec_sha256": "c" * 64,
    "task_contract_sha256": "d" * 64,
    "instruction_bundle_sha256": "e" * 64,
}


_DEFAULT = object()


def receipt(kind, verdict, *, identity=None, session=_DEFAULT, findings=(),
            run_id=None, key=KEY):
    """Build a receipt and sign it, the way an assurance child would."""
    unsigned = Receipt(
        kind=kind,
        verdict=verdict,
        input_identity=dict(identity if identity is not None else PARENT),
        run_id=run_id if run_id is not None else (1 if kind == "review" else 2),
        external_session_id=(f"sess-{kind}" if session is _DEFAULT else session),
        findings=tuple(findings),
        receipt_ref=f"/evidence/{kind}.json",
    )
    if key is None:
        return unsigned
    return dataclasses.replace(
        unsigned, attestation=assurance.compute_attestation(unsigned, key)
    )


# ---------------------------------------------------------------------------
# The happy path
# ---------------------------------------------------------------------------


def test_both_pass_yields_pass():
    result = _synth(PARENT, receipt("review", "PASS"), receipt("security", "PASS")
    )
    assert result.verdict == "PASS"
    assert result.released
    assert result.escalate is False
    assert result.failure_class is None


# ---------------------------------------------------------------------------
# Security veto dominates
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("security_verdict", ["REJECT", "BLOCKED"])
def test_security_veto_dominates_correctness_pass(security_verdict):
    result = _synth(PARENT, receipt("review", "PASS"), receipt("security", security_verdict)
    )
    assert result.verdict == "BLOCKED"
    assert result.failure_class == "security_veto"
    assert not result.released


@pytest.mark.parametrize("verdict", ["REJECT", "BLOCKED", "REVISE"])
def test_every_security_non_pass_escalates(verdict):
    """A security REJECT against a clean correctness review is the maximal
    disagreement. Routing it as a routine block loops the pipeline instead
    of paging a human -- the opposite of what a veto is for."""
    result = _synth(PARENT, receipt("review", "PASS"), receipt("security", verdict)
    )
    assert result.verdict == "BLOCKED"
    assert result.escalate is True


@pytest.mark.parametrize("review_verdict", ["REJECT", "BLOCKED", "REVISE"])
def test_correctness_non_pass_blocks(review_verdict):
    result = _synth(PARENT, receipt("review", review_verdict), receipt("security", "PASS")
    )
    assert result.verdict == "BLOCKED"
    assert not result.released


def test_disagreement_never_becomes_a_vote():
    """Two-against-one is not a thing here; any dissent blocks."""
    result = _synth(PARENT, receipt("review", "PASS"), receipt("security", "REJECT")
    )
    assert result.verdict == "BLOCKED"
    assert "security veto" in result.reasons[0]


# ---------------------------------------------------------------------------
# Missing / invalid receipts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("missing", ["review", "security"])
def test_missing_receipt_blocks_and_escalates(missing):
    review = None if missing == "review" else receipt("review", "PASS")
    security = None if missing == "security" else receipt("security", "PASS")
    result = _synth(PARENT, review, security)
    assert result.verdict == "BLOCKED"
    assert result.escalate is True
    assert result.failure_class == "receipt_missing"


def test_both_receipts_missing_blocks():
    result = _synth(PARENT, None, None)
    assert result.verdict == "BLOCKED"
    assert result.escalate is True


def test_malformed_receipt_blocks():
    result = _synth(PARENT, {"verdict": "PASS"}, receipt("security", "PASS"))
    assert result.verdict == "BLOCKED"
    assert result.failure_class == "receipt_invalid"


def test_unknown_verdict_blocks():
    bad = Receipt(kind="review", verdict="LGTM", input_identity=dict(PARENT))
    result = _synth(PARENT, bad, receipt("security", "PASS"))
    assert result.verdict == "BLOCKED"


def test_receipt_of_the_wrong_kind_blocks():
    swapped = receipt("security", "PASS")
    result = _synth(PARENT, swapped, receipt("security", "PASS"))
    assert result.verdict == "BLOCKED"


# ---------------------------------------------------------------------------
# Identity binding -- a receipt about a different candidate is not evidence
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("field", assurance.IDENTITY_FIELDS)
def test_receipt_bound_to_wrong_identity_blocks(field):
    wrong = dict(PARENT)
    wrong[field] = "DIFFERENT"
    result = _synth(PARENT, receipt("review", "PASS", identity=wrong), receipt("security", "PASS")
    )
    assert result.verdict == "BLOCKED"
    assert result.failure_class == "receipt_invalid"
    assert field in result.reasons[0]


def test_security_receipt_identity_is_checked_too():
    wrong = dict(PARENT, head_sha="d" * 40)
    result = _synth(PARENT, receipt("review", "PASS"), receipt("security", "PASS", identity=wrong)
    )
    assert result.verdict == "BLOCKED"


def test_validate_receipt_names_the_mismatch():
    wrong = dict(PARENT, base_sha="z" * 40)
    with pytest.raises(InvalidReceipt, match="not evidence about this candidate"):
        assurance.validate_receipt(
            receipt("review", "PASS", identity=wrong), PARENT, expected_kind="review"
        )


# ---------------------------------------------------------------------------
# Traces are not receipts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "trace",
    [
        {"trace_id": "t1", "verdict": "PASS"},
        {"traceId": "t1", "spans": []},
        {"observation_id": "o1"},
        {"traceparent": "00-abc-0-01"},
    ],
    ids=["trace_id", "traceId", "observation_id", "traceparent"],
)
def test_trace_data_rejected_as_receipt(trace):
    """Traces are agent-writable telemetry; accepting one inverts the evidence
    hierarchy the whole gate depends on."""
    assert assurance.looks_like_trace_data(trace)
    result = _synth(PARENT, trace, receipt("security", "PASS"))
    assert result.verdict == "BLOCKED"
    assert result.failure_class == "receipt_invalid"


def test_a_real_receipt_is_not_mistaken_for_a_trace():
    assert not assurance.looks_like_trace_data(receipt("review", "PASS"))


# ---------------------------------------------------------------------------
# Independence
# ---------------------------------------------------------------------------


def test_children_sharing_a_session_is_not_independence():
    """Two receipts from one session are one opinion wearing two hats."""
    result = _synth(PARENT,
        receipt("review", "PASS", session="same"),
        receipt("security", "PASS", session="same"),
    )
    assert result.verdict == "BLOCKED"
    assert result.escalate is True
    assert "independent" in result.reasons[0]


def test_distinct_sessions_pass():
    result = _synth(PARENT,
        receipt("review", "PASS", session="s-a"),
        receipt("security", "PASS", session="s-b"),
    )
    assert result.verdict == "PASS"


# ---------------------------------------------------------------------------
# Findings preservation and purity
# ---------------------------------------------------------------------------


def test_findings_preserved_verbatim():
    review_findings = [{"id": "R1", "severity": "medium", "text": "off-by-one"}]
    security_findings = [{"id": "S1", "severity": "high", "text": "unsanitized path"}]
    result = _synth(PARENT,
        receipt("review", "PASS", findings=review_findings),
        receipt("security", "REJECT", findings=security_findings),
    )
    assert list(result.review_findings) == review_findings
    assert list(result.security_findings) == security_findings


def test_findings_survive_a_veto():
    """A blocked verdict must not wash away what the reviewers actually said."""
    result = _synth(PARENT,
        receipt("review", "PASS", findings=[{"id": "R1"}]),
        receipt("security", "BLOCKED", findings=[{"id": "S1"}]),
    )
    assert result.review_findings and result.security_findings


def test_synthesis_is_pure():
    args = (PARENT, receipt("review", "PASS"), receipt("security", "REJECT"))
    first = _synth(*args)
    second = _synth(*args)
    assert first == second


def test_pass_requires_exactly_two_valid_pass_receipts():
    """The one assertion the whole gate reduces to."""
    combos = [
        ("PASS", "PASS", "PASS"),
        ("PASS", "REJECT", "BLOCKED"),
        ("REJECT", "PASS", "BLOCKED"),
        ("REVISE", "PASS", "BLOCKED"),
        ("BLOCKED", "PASS", "BLOCKED"),
        ("PASS", "BLOCKED", "BLOCKED"),
        ("REVISE", "REJECT", "BLOCKED"),
    ]
    for review_v, security_v, expected in combos:
        result = _synth(PARENT, receipt("review", review_v), receipt("security", security_v)
        )
        assert result.verdict == expected, f"{review_v}/{security_v}"


# ---------------------------------------------------------------------------
# Regressions from the independent review
# ---------------------------------------------------------------------------


def test_receipts_bound_to_nothing_do_not_release():
    """``None == None`` is not a binding. Two receipts bound to an empty
    identity previously produced a release PASS."""
    result = _synth({},
        Receipt(kind="review", verdict="PASS", input_identity={}),
        Receipt(kind="security", verdict="PASS", input_identity={}),
    )
    assert result.verdict == "BLOCKED"
    assert not result.released


@pytest.mark.parametrize("field", assurance.REQUIRED_IDENTITY_FIELDS)
def test_partially_bound_receipt_does_not_release(field):
    partial = dict(PARENT)
    partial[field] = None
    result = _synth(partial,
        receipt("review", "PASS", identity=partial),
        receipt("security", "PASS", identity=partial),
    )
    assert result.verdict == "BLOCKED"


def test_identity_fields_match_the_ledger():
    """A shorter set here accepted receipts produced under a different task
    contract or instruction bundle as evidence about this candidate."""
    from hermes_cli import run_ledger

    assert set(assurance.IDENTITY_FIELDS) == set(run_ledger.IDENTITY_FIELDS)


# ---------------------------------------------------------------------------
# Attestation and independence
#
# These were written once, then silently deleted by a block-removal patch,
# and their absence was invisible because the suite stayed green. Mutation
# testing -- disabling verify_attestation and observing 332 still passing --
# is what surfaced it.
# ---------------------------------------------------------------------------


def test_unattested_receipt_is_rejected():
    """Without verification, anything that could call synthesize() could
    construct a PASS -- so forging needed no key at all, which hollowed out
    the reason for keeping the attestation key out of worker environments."""
    result = _synth(PARENT, receipt("review", "PASS", key=None),
                    receipt("security", "PASS"))
    assert result.verdict == "BLOCKED"
    assert result.failure_class == "receipt_invalid"


def test_receipt_signed_with_the_wrong_key_is_rejected():
    result = _synth(PARENT, receipt("review", "PASS", key=b"attacker-key"),
                    receipt("security", "PASS"))
    assert result.verdict == "BLOCKED"


def test_no_attestation_key_fails_closed():
    result = _synth(PARENT, receipt("review", "PASS"), receipt("security", "PASS"),
                    attestation_key=None)
    assert result.verdict == "BLOCKED"
    assert "fail-closed" in result.reasons[0]


def test_flipping_a_verdict_invalidates_the_attestation():
    signed = receipt("review", "REJECT")
    tampered = dataclasses.replace(signed, verdict="PASS")
    assert _synth(PARENT, tampered, receipt("security", "PASS")).verdict == "BLOCKED"


def test_repointing_a_receipt_at_another_commit_invalidates_it():
    signed = receipt("review", "PASS")
    moved = dataclasses.replace(signed, input_identity=dict(PARENT, head_sha="f" * 40))
    assert _synth(PARENT, moved, receipt("security", "PASS")).verdict == "BLOCKED"


def test_findings_are_not_covered_by_the_attestation():
    """The binding is over what was decided about which candidate by whom.
    Prose may be reformatted; the verdict and the commit may not."""
    signed = receipt("review", "PASS", findings=[{"id": "R1"}])
    reworded = dataclasses.replace(signed, findings=({"id": "R1", "text": "reworded"},))
    assert _synth(PARENT, reworded, receipt("security", "PASS")).verdict == "PASS"


def test_absent_sessions_block_rather_than_bypass_the_independence_guard():
    """Previously this asserted the bypass as intended behaviour: a
    coordinator running both reviews in one context and simply omitting the
    field got PASS."""
    result = _synth(PARENT, receipt("review", "PASS", session=""),
                    receipt("security", "PASS", session=""))
    assert result.verdict == "BLOCKED"
    assert result.escalate is True
    assert "independence cannot be established" in result.reasons[0]


def test_shared_run_id_is_not_independence():
    result = _synth(PARENT, receipt("review", "PASS", run_id=7),
                    receipt("security", "PASS", run_id=7))
    assert result.verdict == "BLOCKED"
