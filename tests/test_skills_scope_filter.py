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
