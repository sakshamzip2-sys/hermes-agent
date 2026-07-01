"""Tests for the /v1/skills `?scope=core` filter.

The WebUI prompt-bar slash menu calls GET /v1/skills?scope=core so it lists only
the core / main-agent skills, never the profile-partitioned packs (finance,
legal, knowledge-work, sales, marketing). This pins that contract.
"""

from gateway.platforms.api_server import (
    PROFILE_PARTITIONED_SKILL_CATEGORIES,
    filter_skills_for_scope,
)

_SKILLS = [
    {"name": "compose-skills", "category": None},
    {"name": "browser-control", "category": "creative"},
    {"name": "dev-z", "category": "software-development"},
    {"name": "kw-foo", "category": "knowledge-work"},
    {"name": "fin-bar", "category": "finance"},
    {"name": "leg-baz", "category": "legal"},
    {"name": "sale-x", "category": "sales"},
    {"name": "mkt-y", "category": "marketing"},
]


def test_core_scope_keeps_core_and_uncategorized_skills():
    names = {s["name"] for s in filter_skills_for_scope(_SKILLS, "core")}
    assert {"compose-skills", "browser-control", "dev-z"} <= names


def test_core_scope_drops_every_profile_pack_category():
    core = filter_skills_for_scope(_SKILLS, "core")
    names = {s["name"] for s in core}
    assert not (names & {"kw-foo", "fin-bar", "leg-baz", "sale-x", "mkt-y"})
    # And nothing in core may carry a profile category.
    assert all(
        (s.get("category") or "") not in PROFILE_PARTITIONED_SKILL_CATEGORIES
        for s in core
    )


def test_no_scope_or_all_returns_everything_unchanged():
    assert filter_skills_for_scope(_SKILLS, "") == _SKILLS
    assert filter_skills_for_scope(_SKILLS, "all") == _SKILLS


def test_profile_categories_are_the_six_canonical_packs():
    assert PROFILE_PARTITIONED_SKILL_CATEGORIES == frozenset(
        {"finance", "legal", "knowledge-work", "sales", "marketing"}
    )


def test_agent_scoped_listing_uses_that_profiles_scope(tmp_path):
    """The per-profile slash menu contract: GET /v1/skills with an
    ``X-OpenComputer-Agent-Id`` header lists ONLY that profile's curated set.

    The handler pins the profile dir (session_context) so
    ``resolve_profile_skill_scope`` — which ``_find_all_skills`` filters by —
    resolves the selected profile's scope: its own vertical pack, the shared
    core, and the always-in-scope composer, but never another profile's pack.
    This test drives that resolver path directly (no aiohttp needed).
    """
    from gateway.session_context import _SESSION_PROFILE_DIR
    from agent.skill_utils import resolve_profile_skill_scope

    prof = tmp_path / "agent-profiles" / "finance"
    prof.mkdir(parents=True)
    (prof / "config.yaml").write_text(
        "skills:\n  allow:\n    - finance\n  bundles:\n    - core\n"
    )

    tok = _SESSION_PROFILE_DIR.set(str(prof))
    try:
        scope = resolve_profile_skill_scope()
    finally:
        _SESSION_PROFILE_DIR.reset(tok)

    assert scope is not None, "an agent-scoped listing must resolve a profile scope"
    assert "finance" in scope, "profile lists its OWN vertical pack"
    assert "compose-skills" in scope, "the meta-skill is always reachable"
    assert "legal" not in scope, "never leaks another profile's pack"


def test_get_external_skills_dirs_merges_active_profile(tmp_path):
    """Regression: a profile-scoped listing must surface skills from the pinned
    profile's own ``skills.external_dirs`` (e.g. the security cybersecurity pack)
    WITHOUT a HERMES_HOME override.

    An earlier attempt used a HERMES_HOME override to make external_dirs resolve;
    that also repointed get_skills_dir() to the profile's empty ``skills/`` and
    stripped the shared ``core`` bundle from every non-external-dir profile's menu
    (finance 148 -> 67, security 899 -> 818). The fix merges the pinned profile's
    external_dirs in get_external_skills_dirs() instead, leaving get_skills_dir()
    global. Pins: (a) the pinned profile's ext dir IS returned, (b) get_skills_dir()
    is NOT moved, (c) a profile with no external_dirs is unaffected.
    """
    import agent.skill_utils as su
    from gateway.session_context import _SESSION_PROFILE_DIR
    from hermes_constants import get_skills_dir

    ext = tmp_path / "vendor" / "cyber-pack"
    ext.mkdir(parents=True)
    prof = tmp_path / "agent-profiles" / "security"
    prof.mkdir(parents=True)
    (prof / "config.yaml").write_text(
        f"skills:\n  allow:\n    - cybersecurity\n  external_dirs:\n    - {ext}\n"
    )
    prof_no_ext = tmp_path / "agent-profiles" / "finance"
    prof_no_ext.mkdir(parents=True)
    (prof_no_ext / "config.yaml").write_text(
        "skills:\n  allow:\n    - finance\n  bundles:\n    - core\n"
    )

    skills_dir_before = get_skills_dir().resolve()

    su._external_dirs_cache_clear()
    tok = _SESSION_PROFILE_DIR.set(str(prof))
    try:
        dirs = [p.resolve() for p in su.get_external_skills_dirs()]
    finally:
        _SESSION_PROFILE_DIR.reset(tok)
    assert ext.resolve() in dirs, "pinned profile's external_dirs must be surfaced"

    assert get_skills_dir().resolve() == skills_dir_before, (
        "the fix must NOT move the global skills dir (that strips core)"
    )

    su._external_dirs_cache_clear()
    tok2 = _SESSION_PROFILE_DIR.set(str(prof_no_ext))
    try:
        dirs2 = [p.resolve() for p in su.get_external_skills_dirs()]
    finally:
        _SESSION_PROFILE_DIR.reset(tok2)
    assert ext.resolve() not in dirs2, "a different profile must not inherit the ext dir"
