from pathlib import Path


SKILL = Path(__file__).resolve().parents[2] / "profile_templates/engineering-ops/skills/eng-monitor/SKILL.md"


def test_eng_monitor_skill_contract() -> None:
    text = SKILL.read_text(encoding="utf-8")
    assert "name: eng-monitor" in text
    assert len(text.splitlines()) <= 250
    assert "Factory monitor receipt" in text
    for heading in ("When to Use", "Prerequisites", "How to Run", "Quick Reference", "Procedure", "Pitfalls", "Verification"):
        assert f"## {heading}" in text
