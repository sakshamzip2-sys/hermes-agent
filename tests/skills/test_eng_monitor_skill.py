from pathlib import Path


SKILL = Path(__file__).resolve().parents[2] / "profile_templates/engineering-ops/skills/eng-monitor/SKILL.md"


def test_eng_monitor_skill_contract() -> None:
    text = SKILL.read_text(encoding="utf-8")
    assert "name: eng-monitor" in text
    assert len(text.splitlines()) <= 250
    assert "Factory monitor receipt" in text
    for heading in ("When to Use", "Prerequisites", "How to Run", "Quick Reference", "Procedure", "Pitfalls", "Verification"):
        assert f"## {heading}" in text


def test_eng_monitor_skill_includes_impact_facts_when_requesting_an_incident():
    """ADR-0004: INCIDENT-REQUESTED must carry the impact assessment facts plus a
    candidate component/symptom_class from the closed registries, so eng-incident can
    classify the schema v1 record without re-deriving it from raw evidence."""
    text = SKILL.read_text(encoding="utf-8")
    flat = " ".join(text.split())

    escalation = text.split("### A6.", 1)[1].split("### A7.", 1)[0]
    escalation_flat = " ".join(escalation.split())
    assert "customer_facing" in escalation_flat
    assert "security" in escalation_flat
    assert "data_loss" in escalation_flat
    assert "scope" in escalation_flat
    assert "incidents/components.yaml" in escalation_flat
    assert "symptom_class" in escalation_flat

    # The handoff template surfaces the same fields on the INCIDENT line.
    assert "impact={customer_facing,security,data_loss,scope}" in flat
    assert "component=<candidate> symptom_class=<candidate>" in flat
