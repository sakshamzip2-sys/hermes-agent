from pathlib import Path


SKILL = Path(__file__).resolve().parents[2] / "profile_templates/engineering-ops/skills/eng-incident/SKILL.md"


def test_eng_incident_skill_contract() -> None:
    text = SKILL.read_text(encoding="utf-8")
    assert "name: eng-incident" in text
    assert len(text.splitlines()) <= 250
    assert "INCIDENT-CARD-ATTESTATION" in text
    for heading in ("When to Use", "Prerequisites", "How to Run", "Quick Reference", "Procedure", "Pitfalls", "Verification"):
        assert f"## {heading}" in text


def test_eng_incident_skill_files_a_record_with_the_atomic_cli():
    """ADR-0004: the worker builds+posts a draft, dry-run validates, then files through
    the atomic engine verb — never enforces the cap or classifies severity itself."""
    text = SKILL.read_text(encoding="utf-8")
    flat = " ".join(text.split())

    assert "INCIDENT-DRAFT-V1: json=<canonical-json>" in text
    assert "oc kanban incident-validate" in text
    assert "oc kanban incident-file" in text
    assert "CAP_REACHED_ESCALATE_HUMAN" in text
    assert "TOPOLOGY_CONTENT_BLOCKED" in text

    # Draft posted -> dry-run validate -> file, in that order (within the filing step).
    filing_step = text.split("### B1.5.", 1)[1].split("### B2.", 1)[0]
    draft_idx = filing_step.index("INCIDENT-DRAFT-V1: json=<canonical-json>")
    validate_idx = filing_step.index("oc kanban incident-validate")
    file_idx = filing_step.index("oc kanban incident-file")
    assert draft_idx < validate_idx < file_idx

    # Unsure -> higher severity, never lower; never below the computed floor.
    assert "pick the HIGHER severity" in flat
    assert "never the lower" in flat

    # Closure authority: ops never resolves; only the coordinator/human does.
    assert "Ops NEVER sets `status=resolved`" in flat
    assert "closure authority is the coordinator/human" in flat

    # The cap is now engine-enforced, not skill prose.
    assert "engine-enforced" in flat
    assert "Skill prose is no longer the enforcement point" in flat

    # A topology-blocked draft must be re-sanitized, never retried verbatim.
    assert "never retry the same text verbatim" in flat or "never retry the same text" in flat

    # B6 handoff references the filed incident_id.
    assert "INCIDENT-ID: <incident_id from INCIDENT-RECORD-V1>" in text
