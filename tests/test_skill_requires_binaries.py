"""Binary-readiness gating in skill_view.

A skill can declare the external CLI binaries it needs via a top-level
``requires_binaries`` frontmatter field (or the legacy ``prerequisites.commands``).
skill_view resolves them against PATH so a skill that needs e.g. ``volatility3``
reports it as missing in its readiness instead of failing mid-run.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import tools.skills_tool as st  # noqa: E402


def test_collect_required_commands_unions_both_sources():
    fm = {
        "requires_binaries": ["volatility3", "frida"],
        "prerequisites": {"commands": ["frida", "nmap"]},  # frida dup, nmap new
    }
    cmds = st._collect_required_commands(fm)
    assert cmds == ["volatility3", "frida", "nmap"], cmds  # order-preserving, deduped


def test_collect_required_commands_handles_string_and_empty():
    assert st._collect_required_commands({}) == []
    assert st._collect_required_commands({"requires_binaries": "volatility3"}) == [
        "volatility3"
    ]


def test_missing_required_commands(monkeypatch):
    # _missing_required_commands imports shutil locally, so patch the module.
    import shutil

    present = {"python3"}
    monkeypatch.setattr(shutil, "which", lambda c: "/usr/bin/x" if c in present else None)
    missing = st._missing_required_commands(["python3", "definitely-not-a-real-binary-xyz"])
    assert missing == ["definitely-not-a-real-binary-xyz"]


def _write_skill(tmp_path: Path, name: str, frontmatter_extra: str) -> Path:
    skill_dir = tmp_path / "cybersecurity" / name
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        f"name: {name}\n"
        "description: a test skill\n"
        f"{frontmatter_extra}"
        "---\n\n# Body\nDo the thing.\n",
        encoding="utf-8",
    )
    return skill_dir


def test_skill_view_reports_missing_binary(tmp_path, monkeypatch):
    """A skill requiring an absent binary surfaces it and is setup_needed."""
    _write_skill(tmp_path, "needs-vol", "requires_binaries: [definitely-absent-binary-xyz]\n")
    monkeypatch.setattr(st, "SKILLS_DIR", tmp_path)
    import shutil

    monkeypatch.setattr(shutil, "which", lambda c: None)  # nothing installed
    res = json.loads(st.skill_view("needs-vol"))
    assert res.get("success"), res
    assert res["required_commands"] == ["definitely-absent-binary-xyz"]
    assert res["missing_required_commands"] == ["definitely-absent-binary-xyz"]
    assert res["setup_needed"] is True
    assert res["readiness_status"] == "setup_needed"


def test_skill_view_present_binary_is_ready(tmp_path, monkeypatch):
    _write_skill(tmp_path, "needs-py", "requires_binaries: [python3]\n")
    monkeypatch.setattr(st, "SKILLS_DIR", tmp_path)
    import shutil

    monkeypatch.setattr(shutil, "which", lambda c: "/usr/bin/" + c)  # all present
    res = json.loads(st.skill_view("needs-py"))
    assert res.get("success"), res
    assert res["required_commands"] == ["python3"]
    assert res["missing_required_commands"] == []
    # no missing binary -> not setup_needed on the binary axis
    assert res["readiness_status"] == "available"


def test_skill_view_no_binaries_is_unaffected(tmp_path, monkeypatch):
    _write_skill(tmp_path, "plain", "")
    monkeypatch.setattr(st, "SKILLS_DIR", tmp_path)
    res = json.loads(st.skill_view("plain"))
    assert res.get("success"), res
    assert res["required_commands"] == []
    assert res["missing_required_commands"] == []
