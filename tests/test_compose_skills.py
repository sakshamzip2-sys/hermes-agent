"""Tests for the compose-skills meta-skill ("a skill to call other skills").

These pin the contract the user asked for:
  1. The skill exists and is well-formed (frontmatter parses, name matches).
  2. It is visible in EVERY shipped specialized profile's skill scope — including
     the one scoped profile (coder), where it is wired in via the coding bundle.
  3. Inside the scoped coder profile it is THE composer (the front-door routers
     skill-router / intent-dispatcher are not in scope there).
  4. The call-another-skill mechanism (skill_run) returns a skill body inline and
     errors cleanly on an unknown skill.

Ground truth only: every assertion runs the real resolver / catalog / skill_run,
not a reimplementation. Run:

    uv run python -m pytest tests/test_compose_skills.py -q -p no:cacheprovider
"""

from __future__ import annotations

import json
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
PROFILE_TEMPLATES = REPO / "profile_templates"
SHIPPED_PROFILES = [
    "atlas",
    "coder",
    "deep-research",
    "finance",
    "knowledge-work",
    "ledger",
    "legal",
    "sage",
]


def _profile_config(slug: str) -> dict:
    p = PROFILE_TEMPLATES / slug / "config.yaml"
    return yaml.safe_load(p.read_text()) if p.exists() else {}


def test_skill_is_well_formed():
    from tools.skills_tool import _parse_frontmatter

    md = (REPO / "skills" / "compose-skills" / "SKILL.md").read_text()
    fm, body = _parse_frontmatter(md)
    assert fm.get("name") == "compose-skills"
    assert fm.get("description"), "description is required for routing"
    assert len(body) > 500, "body should carry real instructions"


def test_visible_in_every_shipped_profile():
    """The whole point: every specialized agent must be able to see/call it."""
    from agent.skill_utils import resolve_profile_skill_scope, skill_in_profile_scope

    for slug in SHIPPED_PROFILES:
        scope = resolve_profile_skill_scope(config=_profile_config(slug))
        # compose-skills lives at skills/compose-skills/ (no category dir): its
        # tokens are the dir name and the frontmatter name, both "compose-skills".
        assert skill_in_profile_scope(scope, "", "compose-skills", "compose-skills"), (
            f"compose-skills not visible in profile {slug!r}"
        )


def test_coder_scope_includes_it_and_excludes_front_door_routers():
    """In the one scoped profile (coder), compose-skills is in scope while the
    front-door routers are not — so it is the sole in-task composer there.

    Pure scope logic (no live catalog): compose-skills and the two routers all
    live at the top level of skills/ (no category dir), so their scope tokens are
    just their names.
    """
    from agent.skill_utils import resolve_profile_skill_scope, skill_in_profile_scope

    scope = resolve_profile_skill_scope(config=_profile_config("coder"))
    assert scope is not None, "coder is the scoped profile"

    def visible(name: str) -> bool:
        return skill_in_profile_scope(scope, "", name, name)

    assert visible("compose-skills"), "coder must see compose-skills"
    assert not visible("skill-router")
    assert not visible("intent-dispatcher")


def test_skill_run_returns_body_inline_and_errors_cleanly(monkeypatch):
    """The call-another-skill mechanism: skill_run returns a skill's body inline
    and errors cleanly on an unknown name.

    The test HERMES_HOME is an empty tempdir, so point skill_run's scan at the
    repo skills/ tree (the shipped source of truth) to resolve the skill.
    """
    from tools import skill_run_tool

    monkeypatch.setattr(skill_run_tool, "SKILLS_DIR", REPO / "skills")

    ok = json.loads(skill_run_tool.skill_run(name="compose-skills"))
    assert ok.get("success") is True
    assert ok.get("context") == "inline"
    assert ok.get("content"), "inline skill_run returns the body to follow"

    missing = json.loads(skill_run_tool.skill_run(name="nonexistent-skill-xyz"))
    assert missing.get("success") is False
    assert "not found" in (missing.get("error") or "")


def test_skill_run_enforces_profile_scope_at_execution(monkeypatch):
    """A scoped profile must not be able to RUN a skill outside its curated set,
    even when the skill name is known — discovery filtering alone is a soft
    guardrail; skill_run enforces the same scope at execution.

    Simulate running inside the coder profile by forcing its real scope active,
    and point the scan at the repo skills/ tree.
    """
    import agent.skill_utils as su
    from tools import skill_run_tool

    monkeypatch.setattr(skill_run_tool, "SKILLS_DIR", REPO / "skills")
    coder_scope = su.resolve_profile_skill_scope(config=_profile_config("coder"))
    monkeypatch.setattr(su, "resolve_profile_skill_scope", lambda *_a, **_k: coder_scope)

    # compose-skills is wired into coder's scope (coding bundle) → allowed.
    in_scope = json.loads(skill_run_tool.skill_run(name="compose-skills"))
    assert in_scope.get("success") is True

    # dcf-model is a finance skill, NOT in the coding bundle → refused.
    out_scope = json.loads(skill_run_tool.skill_run(name="dcf-model"))
    assert out_scope.get("success") is False
    assert "curated skill set" in (out_scope.get("error") or "")

    # Unscoped profile (scope None) keeps prior behaviour: everything runs.
    monkeypatch.setattr(su, "resolve_profile_skill_scope", lambda *_a, **_k: None)
    unscoped = json.loads(skill_run_tool.skill_run(name="dcf-model"))
    assert unscoped.get("success") is True


def test_every_profile_is_scoped_and_specialized():
    """Ask #2 literally: every shipped profile now curates its OWN unique set, so
    compose-skills routes a specialized kit (its domain + the shared core), not the
    whole catalog. Verticals must NOT see each other's skills.
    """
    from agent.skill_utils import resolve_profile_skill_scope

    # 1. Every profile is scoped (no profile sees the entire global catalog).
    scopes: dict[str, frozenset[str]] = {}
    for p in SHIPPED_PROFILES:
        s = resolve_profile_skill_scope(config=_profile_config(p))
        assert s is not None, f"{p} is still unscoped — compose-skills would route everything"
        assert "compose-skills" in s, f"{p} cannot call compose-skills"
        scopes[p] = s

    # 2. Verticals are mutually exclusive (uniqueness, not a shared free-for-all).
    assert "finance" in scopes["finance"] and "legal" not in scopes["finance"]
    assert "legal" in scopes["legal"] and "finance" not in scopes["legal"]
    assert "knowledge-work" in scopes["knowledge-work"] and "finance" not in scopes["knowledge-work"]
    # Broad agents get the universal core but none of the verticals.
    for p in ("atlas", "sage", "deep-research"):
        assert not ({"finance", "legal", "knowledge-work"} & scopes[p]), f"{p} leaked a vertical"

    # 3. The shared core reaches every profile (universal tools preserved).
    for p, s in scopes.items():
        assert "research" in s or "software-development" in s, f"{p} lost the core/domain reach"


def test_skill_view_tool_enforces_profile_scope(monkeypatch):
    """skill_view is the composer's PRIMARY verb, so it must enforce the profile's
    scope on the model tool path just like skill_run — a scoped agent cannot load
    an out-of-scope skill's body by name. Internal callers (which call skill_view
    directly, not the tool handler) are unaffected.

    Qualified plugin skills ("plugin:skill") go through the SAME gate by a
    different route: they resolve against the filtered plugin catalog
    (`_find_plugin_skills`), so a qualified name that is not in the visible
    catalog is denied, while one that IS visible passes the gate. This mirrors
    tests/tools/test_skills_tool.py::test_plugin_model_view_cannot_bypass_filtered_catalog.
    """
    import agent.skill_utils as su
    import tools.skills_tool as st

    monkeypatch.setattr(su, "resolve_profile_skill_scope", lambda *_a, **_k: frozenset({"compose-skills", "dcf-model"}))
    monkeypatch.setattr(
        st,
        "_find_all_skills",
        lambda *_a, **_k: [{"name": "compose-skills"}, {"name": "dcf-model"}],
    )
    monkeypatch.setattr(
        st,
        "_find_plugin_skills",
        lambda *_a, **_k: [{"name": "someplugin:thing"}],
    )
    monkeypatch.setattr(
        st,
        "_registered_plugin_skill_path",
        lambda name: Path("/plugin/thing/SKILL.md")
        if name == "someplugin:thing"
        else None,
    )
    monkeypatch.setattr(
        st,
        "_serve_plugin_skill",
        lambda *_a, **_k: json.dumps(
            {"success": True, "name": "someplugin:thing", "content": "body"}
        ),
    )

    # Out-of-scope skill → the tool handler refuses before loading anything.
    blocked = json.loads(st._skill_view_with_bump({"name": "ai-governance-legal-ai-inventory"}))
    assert blocked.get("success") is False
    assert "curated skill set" in (blocked.get("error") or "")

    # In-scope skill → the scope gate does NOT fire (it may still fail to resolve
    # under the empty test HERMES_HOME, but never with the scope error).
    in_scope = json.loads(st._skill_view_with_bump({"name": "dcf-model"}))
    assert "curated skill set" not in (in_scope.get("error") or "")

    # Qualified plugin skills are gated through the FILTERED plugin catalog:
    # a qualified name that is not in the visible catalog is denied.
    monkeypatch.setattr(st, "_find_plugin_skills", lambda *_a, **_k: [])
    plugin_blocked = json.loads(st._skill_view_with_bump({"name": "someplugin:thing"}))
    assert plugin_blocked.get("success") is False
    assert "curated skill set" in (plugin_blocked.get("error") or "")

    # ...and one that IS in the visible catalog is NOT denied by the scope gate
    # (it may still fail to resolve under the empty test HERMES_HOME, but never
    # with the scope error). Without this case the test would also pass if the
    # gate denied everything unconditionally.
    monkeypatch.setattr(
        st, "_find_plugin_skills", lambda *_a, **_k: [{"name": "someplugin:thing"}]
    )
    plugin_allowed = json.loads(st._skill_view_with_bump({"name": "someplugin:thing"}))
    assert "curated skill set" not in (plugin_allowed.get("error") or "")

    # A qualified name is not itself authorization. Unknown plugin skills fail
    # closed unless plugin discovery places the exact name in the visible catalog.
    unknown_plugin = json.loads(
        st._skill_view_with_bump({"name": "unknown-plugin:thing"})
    )
    assert unknown_plugin.get("success") is False
    assert "curated skill set" in (unknown_plugin.get("error") or "")


def test_skills_guidance_auto_invokes_compose_skills():
    """The meta-skill must not only EXIST in scope — the system-prompt guidance
    must proactively tell every agent to reach for it on a task the user describes
    but doesn't name. Without this, compose-skills is present but never auto-invoked.
    """
    from agent.prompt_builder import SKILLS_GUIDANCE

    low = SKILLS_GUIDANCE.lower()
    assert "compose-skills" in low, "guidance must name the compose-skills meta-skill"
    # It must frame it as the way to pick the right skill for a described task.
    assert "best match" in low or "single best" in low, (
        "guidance must tell the agent to run the best-matching skill, not just mention it"
    )


def test_shipped_soul_templates_nudge_compose_skills():
    """Every shipped profile's identity (SOUL.md) must point the agent at
    compose-skills, so the auto-invoke behaviour is reinforced at the profile
    layer and deploys to the VMs as a file (no gateway restart)."""
    templates = REPO / "profile_templates"
    if not templates.is_dir():
        return  # templates not shipped in this checkout
    missing = []
    for d in sorted(templates.iterdir()):
        soul = d / "SOUL.md"
        if soul.is_file() and "compose-skills" not in soul.read_text(encoding="utf-8").lower():
            missing.append(d.name)
    assert not missing, f"SOUL templates missing the compose-skills nudge: {missing}"


def test_future_profile_gets_composer_for_free():
    """Future-proofing: ANY new profile that declares a scope automatically gets
    compose-skills, even if its scope never lists it — no per-profile wiring.
    This is what keeps "the meta-skill is part of all agents" true going forward.
    """
    from agent.skill_utils import resolve_profile_skill_scope

    # A hypothetical future profile that scopes to one vertical and forgets the
    # composer / core entirely:
    scope = resolve_profile_skill_scope(config={"skills": {"allow": ["finance"]}})
    assert scope is not None
    assert "compose-skills" in scope, "a new scoped profile must still reach the composer"
    assert "finance" in scope

    # An unscoped future profile (no skills block) sees everything → composer too.
    assert resolve_profile_skill_scope(config={}) is None
    assert resolve_profile_skill_scope(config={"model": "x"}) is None
