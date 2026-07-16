from pathlib import Path

from scripts.eng_review_workflow import _MAX_CHANGED_FILES


SKILL = Path(__file__).resolve().parents[2] / "profile_templates/engineering/skills/eng-review/SKILL.md"
ADR = Path(__file__).resolve().parents[2] / "docs/adr/0003-dynamic-review-and-ephemeral-evals.md"


def test_eng_review_skill_contract() -> None:
    text = SKILL.read_text(encoding="utf-8")
    assert "name: eng-review" in text
    assert len(text.splitlines()) <= 250
    assert "attested workflow" in text
    assert "grep" not in text.lower()
    for heading in ("When to Use", "Prerequisites", "How to Run", "Quick Reference", "Procedure", "Pitfalls", "Verification"):
        assert f"## {heading}" in text


def test_changed_file_limit_matches_accepted_adr() -> None:
    skill = SKILL.read_text(encoding="utf-8")
    adr = " ".join(ADR.read_text(encoding="utf-8").split())

    assert _MAX_CHANGED_FILES == 128
    assert f">{_MAX_CHANGED_FILES} changed files" in skill
    assert f"maximum of {_MAX_CHANGED_FILES} changed files" in adr
