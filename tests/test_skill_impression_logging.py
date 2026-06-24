"""Impression logging: skills surfaced in the system-prompt index bump offered_count.

record_offered is the denominator for offered-vs-viewed analytics. It must be a
single batched write (not one per skill) and must increment offered_count for
every surfaced skill, lazily creating records.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


def _isolated_home(tmp_path, monkeypatch):
    """Point HERMES_HOME at a temp dir so .usage.json is sandboxed."""
    home = tmp_path / "hermes"
    (home / "skills").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    # skill_usage caches the skills dir via get_skills_dir(); reload to re-resolve.
    import importlib

    import tools.skill_usage as su

    importlib.reload(su)
    return su, home


def test_record_offered_increments_and_is_lazy(tmp_path, monkeypatch):
    su, _ = _isolated_home(tmp_path, monkeypatch)
    su.record_offered(["alpha", "beta", "alpha"])  # alpha listed twice (set-deduped)
    data = su.load_usage()
    assert data["alpha"]["offered_count"] == 1
    assert data["beta"]["offered_count"] == 1
    assert data["alpha"]["last_offered_at"]

    su.record_offered(["alpha"])  # second build
    data = su.load_usage()
    assert data["alpha"]["offered_count"] == 2
    assert data["beta"]["offered_count"] == 1  # unchanged


def test_record_offered_empty_is_noop(tmp_path, monkeypatch):
    su, _ = _isolated_home(tmp_path, monkeypatch)
    su.record_offered([])
    su.record_offered(None)
    assert su.load_usage() == {}


def test_record_offered_single_write(tmp_path, monkeypatch):
    """A 200-skill index must be ONE write, not 200 (batching guard)."""
    su, _ = _isolated_home(tmp_path, monkeypatch)
    calls = {"n": 0}
    real_save = su.save_usage

    def _counting_save(data):
        calls["n"] += 1
        return real_save(data)

    monkeypatch.setattr(su, "save_usage", _counting_save)
    su.record_offered([f"skill-{i}" for i in range(200)])
    assert calls["n"] == 1, f"expected 1 batched write, got {calls['n']}"
    assert len(su.load_usage()) == 200


def test_build_skills_system_prompt_records_impressions(tmp_path, monkeypatch):
    """End-to-end: building the index bumps offered_count for surfaced skills."""
    home = tmp_path / "hermes"
    skills = home / "skills" / "demo" / "my-skill"
    skills.mkdir(parents=True)
    (skills / "SKILL.md").write_text(
        "---\nname: my-demo-skill\ndescription: a demo\n---\n# body\n", encoding="utf-8"
    )
    monkeypatch.setenv("HERMES_HOME", str(home))

    import importlib

    import tools.skill_usage as su
    importlib.reload(su)
    import agent.prompt_builder as pb
    importlib.reload(pb)

    pb.clear_skills_system_prompt_cache(clear_snapshot=True)
    prompt = pb.build_skills_system_prompt()
    assert "my-demo-skill" in prompt
    data = su.load_usage()
    assert data.get("my-demo-skill", {}).get("offered_count", 0) >= 1
