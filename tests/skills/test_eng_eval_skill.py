from pathlib import Path


SKILL = Path(__file__).resolve().parents[2] / "profile_templates/engineering/skills/eng-eval/SKILL.md"


def test_eng_eval_skill_contract() -> None:
    text = SKILL.read_text(encoding="utf-8")
    assert "name: eng-eval" in text
    assert len(text.splitlines()) <= 250
    assert "You are the GRADER" in text
    assert "grep" not in text.lower()
    for heading in ("When to Use", "Prerequisites", "How to Run", "Quick Reference", "Procedure", "Pitfalls", "Verification"):
        assert f"## {heading}" in text
