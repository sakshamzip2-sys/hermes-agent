from pathlib import Path


SKILL = Path(__file__).resolve().parents[2] / "profile_templates/engineering/skills/eng-review/SKILL.md"


def test_eng_review_skill_contract() -> None:
    text = SKILL.read_text(encoding="utf-8")
    assert "name: eng-review" in text
    assert len(text.splitlines()) <= 250
    assert "attested workflow" in text
    assert "grep" not in text.lower()
    for heading in ("When to Use", "Prerequisites", "How to Run", "Quick Reference", "Procedure", "Pitfalls", "Verification"):
        assert f"## {heading}" in text
