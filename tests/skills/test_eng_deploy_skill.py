from pathlib import Path


SKILL = Path(__file__).resolve().parents[2] / "profile_templates/engineering-ops/skills/eng-deploy/SKILL.md"


def test_eng_deploy_skill_contract() -> None:
    text = SKILL.read_text(encoding="utf-8")
    assert "name: eng-deploy" in text
    assert len(text.splitlines()) <= 250
    assert (
        'terminal(command="/opt/opencomputer/deploy-control/eng_deploy", timeout=600)'
        in text
    )
    for heading in ("When to Use", "Prerequisites", "How to Run", "Quick Reference", "Procedure", "Pitfalls", "Verification"):
        assert f"## {heading}" in text
