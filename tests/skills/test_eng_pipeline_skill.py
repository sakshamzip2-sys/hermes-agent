from pathlib import Path


SKILL = Path(__file__).resolve().parents[2] / "profile_templates/engineering/skills/eng-pipeline/SKILL.md"


def test_eng_pipeline_skill_contract() -> None:
    text = SKILL.read_text(encoding="utf-8")
    assert "name: eng-pipeline" in text
    assert len(text.splitlines()) <= 250
    assert "You are the COORDINATOR, not a coder" in text
    for heading in ("When to Use", "Prerequisites", "How to Run", "Quick Reference", "Procedure", "Pitfalls", "Verification"):
        assert f"## {heading}" in text
