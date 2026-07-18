from pathlib import Path


SKILL = Path(__file__).resolve().parents[2] / "profile_templates/engineering-ops/skills/eng-incident/SKILL.md"


def test_eng_incident_skill_contract() -> None:
    text = SKILL.read_text(encoding="utf-8")
    assert "name: eng-incident" in text
    assert len(text.splitlines()) <= 250
    assert "INCIDENT-CARD-ATTESTATION" in text
    for heading in ("When to Use", "Prerequisites", "How to Run", "Quick Reference", "Procedure", "Pitfalls", "Verification"):
        assert f"## {heading}" in text
