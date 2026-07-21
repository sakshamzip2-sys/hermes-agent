"""Tests for tools/skills_tool.py — skill discovery and viewing."""

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

import tools.skills_tool as skills_tool_module
from tools.skills_tool import (
    _get_required_environment_variables,
    _parse_frontmatter,
    _parse_tags,
    _get_category_from_path,
    _find_all_skills,
    skill_matches_platform,
    skill_search,
    skills_list,
    skill_view,
    MAX_DESCRIPTION_LENGTH,
)


def _make_skill(
    skills_dir, name, frontmatter_extra="", body="Step 1: Do the thing.", category=None
):
    """Helper to create a minimal skill directory."""
    if category:
        skill_dir = skills_dir / category / name
    else:
        skill_dir = skills_dir / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    content = f"""\
---
name: {name}
description: Description for {name}.
{frontmatter_extra}---

# {name}

{body}
"""
    (skill_dir / "SKILL.md").write_text(content)
    return skill_dir


def _symlink_category(skills_dir: Path, linked_root: Path, category: str) -> Path:
    """Create a category symlink under skills_dir pointing outside the tree."""
    external_category = linked_root / category
    external_category.mkdir(parents=True, exist_ok=True)
    symlink_path = skills_dir / category
    try:
        symlink_path.symlink_to(external_category, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable in test environment: {exc}")
    return external_category


# ---------------------------------------------------------------------------
# _parse_frontmatter
# ---------------------------------------------------------------------------


class TestParseFrontmatter:
    def test_valid_frontmatter(self):
        content = "---\nname: test\ndescription: A test.\n---\n\n# Body\n"
        fm, body = _parse_frontmatter(content)
        assert fm["name"] == "test"
        assert fm["description"] == "A test."
        assert "# Body" in body

    def test_no_frontmatter(self):
        content = "# Just a heading\nSome content.\n"
        fm, body = _parse_frontmatter(content)
        assert fm == {}
        assert body == content

    def test_empty_frontmatter(self):
        content = "---\n---\n\n# Body\n"
        fm, body = _parse_frontmatter(content)
        assert fm == {}

    def test_nested_yaml(self):
        content = (
            "---\nname: test\nmetadata:\n  hermes:\n    tags: [a, b]\n---\n\nBody.\n"
        )
        fm, body = _parse_frontmatter(content)
        assert fm["metadata"]["hermes"]["tags"] == ["a", "b"]

    def test_malformed_yaml_fallback(self):
        """Malformed YAML falls back to simple key:value parsing."""
        content = "---\nname: test\ndescription: desc\n: invalid\n---\n\nBody.\n"
        fm, body = _parse_frontmatter(content)
        # Should still parse what it can via fallback
        assert "name" in fm

    def test_utf8_bom_frontmatter(self):
        """A leading UTF-8 BOM (Windows Notepad / PowerShell ``>`` save) must
        not drop the frontmatter. Confirms the fix reaches the tools/ surface
        via the _parse_frontmatter re-export."""
        bom = chr(0xFEFF)
        content = bom + "---\nname: test\ndescription: A test.\n---\n\n# Body\n"
        fm, body = _parse_frontmatter(content)
        assert fm["name"] == "test"
        assert fm["description"] == "A test."
        assert not body.startswith(bom)


# ---------------------------------------------------------------------------
# _parse_tags
# ---------------------------------------------------------------------------


class TestParseTags:
    def test_list_input(self):
        assert _parse_tags(["a", "b", "c"]) == ["a", "b", "c"]

    def test_comma_separated_string(self):
        assert _parse_tags("a, b, c") == ["a", "b", "c"]

    def test_bracket_wrapped_string(self):
        assert _parse_tags("[a, b, c]") == ["a", "b", "c"]

    def test_empty_input(self):
        assert _parse_tags("") == []
        assert _parse_tags(None) == []
        assert _parse_tags([]) == []

    def test_strips_quotes(self):
        result = _parse_tags("\"tag1\", 'tag2'")
        assert "tag1" in result
        assert "tag2" in result

    def test_filters_empty_items(self):
        assert _parse_tags([None, "", "valid"]) == ["valid"]


class TestRequiredEnvironmentVariablesNormalization:
    def test_parses_new_required_environment_variables_metadata(self):
        frontmatter = {
            "required_environment_variables": [
                {
                    "name": "TENOR_API_KEY",
                    "prompt": "Tenor API key",
                    "help": "Get a key from https://developers.google.com/tenor",
                    "required_for": "full functionality",
                }
            ]
        }

        result = _get_required_environment_variables(frontmatter)

        assert result == [
            {
                "name": "TENOR_API_KEY",
                "prompt": "Tenor API key",
                "help": "Get a key from https://developers.google.com/tenor",
                "required_for": "full functionality",
            }
        ]

    def test_normalizes_legacy_prerequisites_env_vars(self):
        frontmatter = {"prerequisites": {"env_vars": ["TENOR_API_KEY"]}}

        result = _get_required_environment_variables(frontmatter)

        assert result == [
            {
                "name": "TENOR_API_KEY",
                "prompt": "Enter value for TENOR_API_KEY",
            }
        ]

    def test_empty_env_file_value_is_treated_as_missing(self, monkeypatch):
        monkeypatch.setenv("FILLED_KEY", "value")
        monkeypatch.setenv("EMPTY_HOST_KEY", "")

        from tools.skills_tool import _is_env_var_persisted

        assert _is_env_var_persisted("EMPTY_FILE_KEY", {"EMPTY_FILE_KEY": ""}) is False
        assert (
            _is_env_var_persisted("FILLED_FILE_KEY", {"FILLED_FILE_KEY": "x"}) is True
        )
        assert _is_env_var_persisted("EMPTY_HOST_KEY", {}) is False
        assert _is_env_var_persisted("FILLED_KEY", {}) is True


# ---------------------------------------------------------------------------
# _get_category_from_path
# ---------------------------------------------------------------------------


class TestGetCategoryFromPath:
    def test_categorized_skill(self, tmp_path):
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            skill_md = tmp_path / "mlops" / "axolotl" / "SKILL.md"
            skill_md.parent.mkdir(parents=True)
            skill_md.touch()
            assert _get_category_from_path(skill_md) == "mlops"

    def test_uncategorized_skill(self, tmp_path):
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            skill_md = tmp_path / "my-skill" / "SKILL.md"
            skill_md.parent.mkdir(parents=True)
            skill_md.touch()
            assert _get_category_from_path(skill_md) is None

    def test_outside_skills_dir(self, tmp_path):
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path / "skills"):
            skill_md = tmp_path / "other" / "SKILL.md"
            assert _get_category_from_path(skill_md) is None


# ---------------------------------------------------------------------------
# _find_all_skills
# ---------------------------------------------------------------------------


class TestFindAllSkills:
    def test_finds_skills(self, tmp_path):
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(tmp_path, "skill-a")
            _make_skill(tmp_path, "skill-b")
            skills = _find_all_skills()
        assert len(skills) == 2
        names = {s["name"] for s in skills}
        assert "skill-a" in names
        assert "skill-b" in names


class TestFindAllSkillsScopeCache:
    """The 30s per-process scan cache must be scope-aware (ISS-SEC5).

    ``_find_all_skills`` filters by ``resolve_profile_skill_scope()`` but the
    cache is keyed/validated on dirs+disabled+platform ONLY. A scope change
    leaves no filesystem mtime bump, so a scope-blind cache would serve a stale
    cross-scope list within the TTL: profile B gets profile A's filtered list,
    and a fail-closed deny-all sentinel is ignored while a broad-scope scan is
    still warm. These pin scope into the cache identity.
    """

    def _isolate(self, monkeypatch, tmp_path):
        """Point the scan at ``tmp_path`` with no disabled set, no external dirs."""
        monkeypatch.setattr(skills_tool_module, "_skills_dir", lambda: tmp_path)
        monkeypatch.setattr(
            skills_tool_module, "_get_disabled_skill_names", lambda: set()
        )
        monkeypatch.setattr(
            "agent.skill_utils.get_external_skills_dirs", lambda: []
        )
        skills_tool_module._SKILLS_CACHE.clear()

    def _set_scope(self, monkeypatch, scope):
        monkeypatch.setattr(
            "agent.skill_utils.resolve_profile_skill_scope", lambda: scope
        )

    def test_scope_change_within_ttl_is_not_served_stale(self, tmp_path, monkeypatch):
        """Warm under scope A (includes X), then query scope B (excludes X)
        within the TTL — X must be absent. This is the core ISS-SEC5 leak."""
        _make_skill(tmp_path, "secret-x", category="finance")
        _make_skill(tmp_path, "always-y", category="core")
        self._isolate(monkeypatch, tmp_path)

        self._set_scope(monkeypatch, frozenset({"finance", "core"}))
        warm = {s["name"] for s in _find_all_skills()}
        assert "secret-x" in warm  # broad scope sees it

        self._set_scope(monkeypatch, frozenset({"core"}))
        narrow = {s["name"] for s in _find_all_skills()}

        assert "secret-x" not in narrow, "scope-blind cache leaked X across scopes"
        assert "always-y" in narrow

    def test_deny_all_sentinel_is_not_bypassed_by_warm_cache(
        self, tmp_path, monkeypatch
    ):
        """Warm under a broad scope, then switch to the fail-closed deny-all
        sentinel within the TTL — no skill may surface (ties to ISS-SEC1)."""
        from agent.skill_utils import PROFILE_SCOPE_UNAVAILABLE

        _make_skill(tmp_path, "secret-x", category="finance")
        _make_skill(tmp_path, "always-y", category="core")
        self._isolate(monkeypatch, tmp_path)

        self._set_scope(monkeypatch, frozenset({"finance", "core"}))
        warm = {s["name"] for s in _find_all_skills()}
        assert {"secret-x", "always-y"} <= warm

        self._set_scope(monkeypatch, PROFILE_SCOPE_UNAVAILABLE)
        denied = {s["name"] for s in _find_all_skills()}

        assert denied == set(), "deny-all sentinel ignored while broad scan warm"

    def test_unchanged_scope_is_served_from_cache(self, tmp_path, monkeypatch):
        """Guard against the fix disabling caching entirely: two calls under the
        SAME scope with no filesystem change must reuse the cache (no rescan)."""
        import agent.skill_utils as su

        _make_skill(tmp_path, "secret-x", category="finance")
        _make_skill(tmp_path, "always-y", category="core")
        self._isolate(monkeypatch, tmp_path)
        self._set_scope(monkeypatch, frozenset({"finance", "core"}))

        real_iter = su.iter_skill_index_files
        scans = {"n": 0}

        def counting_iter(scan_dir, filename):
            scans["n"] += 1
            return real_iter(scan_dir, filename)

        monkeypatch.setattr(su, "iter_skill_index_files", counting_iter)

        _find_all_skills()  # cold: scans the dir
        after_warm = scans["n"]
        assert after_warm > 0
        _find_all_skills()  # same scope, no fs change: must hit the cache
        assert scans["n"] == after_warm, "unchanged scope should not rescan"

    def test_skip_disabled_offer_surface_ignores_scope(self, tmp_path, monkeypatch):
        """The management/offer surface (skip_disabled=True) has profile_scope
        None: it must see EVERY skill regardless of the filtered scope, and its
        separate cache bucket must not be poisoned by a narrow filtered warm."""
        _make_skill(tmp_path, "secret-x", category="finance")
        _make_skill(tmp_path, "always-y", category="core")
        self._isolate(monkeypatch, tmp_path)

        # Warm the FILTERED bucket under a narrow scope that hides X.
        self._set_scope(monkeypatch, frozenset({"core"}))
        filtered = {s["name"] for s in _find_all_skills()}
        assert "secret-x" not in filtered

        # The management surface still sees everything (own bucket, no scope).
        every = {s["name"] for s in _find_all_skills(skip_disabled=True)}
        assert {"secret-x", "always-y"} <= every


class TestSkillSearch:
    def test_relevant_skill_ranks_first(self, monkeypatch):
        monkeypatch.setattr(
            skills_tool_module,
            "_find_all_skills",
            lambda: [
                {
                    "name": "write-release-notes",
                    "description": "Draft changelogs for releases.",
                    "category": "writing",
                },
                {
                    "name": "diagnosing-bugs",
                    "description": "Debug failures and performance regressions.",
                    "category": "engineering",
                },
            ],
        )
        monkeypatch.setattr(
            skills_tool_module, "_find_plugin_skills", lambda: []
        )

        result = json.loads(skill_search("debug a slow regression"))

        assert result["success"] is True
        assert result["skills"][0]["name"] == "diagnosing-bugs"

    @pytest.mark.parametrize("query", ["", "   ", "words-with-no-catalog-match"])
    def test_empty_or_irrelevant_query_is_deterministic(self, monkeypatch, query):
        monkeypatch.setattr(
            skills_tool_module,
            "_find_all_skills",
            lambda: [
                {
                    "name": "diagnosing-bugs",
                    "description": "Debug failures.",
                    "category": "engineering",
                }
            ],
        )
        monkeypatch.setattr(
            skills_tool_module, "_find_plugin_skills", lambda: []
        )

        first = json.loads(skill_search(query))
        second = json.loads(skill_search(query))

        assert first == second
        assert first["success"] is True
        assert first["skills"] == []

    def test_limit_is_clamped_to_twenty(self, monkeypatch):
        monkeypatch.setattr(
            skills_tool_module,
            "_find_all_skills",
            lambda: [
                {
                    "name": f"python-helper-{index}",
                    "description": "Help with Python development.",
                    "category": "engineering",
                }
                for index in range(30)
            ],
        )
        monkeypatch.setattr(
            skills_tool_module, "_find_plugin_skills", lambda: []
        )

        result = json.loads(skill_search("python", limit=999))

        assert result["limit"] == 20
        assert len(result["skills"]) == 20

    def test_category_filter_applies_before_ranking(self, monkeypatch):
        monkeypatch.setattr(
            skills_tool_module,
            "_find_all_skills",
            lambda: [
                {
                    "name": "python-web",
                    "description": "Build Python web apps.",
                    "category": "web",
                },
                {
                    "name": "python-data",
                    "description": "Analyze Python datasets.",
                    "category": "data",
                },
            ],
        )
        monkeypatch.setattr(
            skills_tool_module, "_find_plugin_skills", lambda: []
        )

        result = json.loads(skill_search("python", category="data"))

        assert [skill["name"] for skill in result["skills"]] == ["python-data"]

    def test_search_never_returns_disabled_incompatible_or_out_of_scope_skills(
        self, tmp_path, monkeypatch
    ):
        _make_skill(tmp_path, "allowed-skill", category="allowed")
        _make_skill(tmp_path, "disabled-skill", category="allowed")
        _make_skill(
            tmp_path,
            "incompatible-skill",
            category="allowed",
            frontmatter_extra="platforms: [unsupported-test-platform]\n",
        )
        _make_skill(tmp_path, "outside-skill", category="outside")
        for skill_md in tmp_path.rglob("SKILL.md"):
            skill_md.write_text(
                skill_md.read_text().replace(
                    f"Description for {skill_md.parent.name}.",
                    "Unique filtering marker.",
                )
            )

        monkeypatch.setattr(
            "agent.skill_utils.resolve_profile_skill_scope",
            lambda: frozenset({"allowed", "disabled-skill", "incompatible-skill"}),
        )
        monkeypatch.setattr(
            skills_tool_module,
            "_get_disabled_skill_names",
            lambda: {"disabled-skill"},
        )
        monkeypatch.setattr(
            skills_tool_module, "_find_plugin_skills", lambda: []
        )
        skills_tool_module._SKILLS_CACHE.clear()

        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            result = json.loads(skill_search("filtering marker", limit=20))

        assert [skill["name"] for skill in result["skills"]] == ["allowed-skill"]

    def test_explicit_inventory_includes_plugin_skills(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(skills_tool_module, "_skills_dir", lambda: tmp_path)
        monkeypatch.setattr(
            skills_tool_module,
            "_find_all_skills",
            lambda: [
                {
                    "name": "local-skill",
                    "description": "Local workflow.",
                    "category": "local",
                }
            ],
        )
        monkeypatch.setattr(
            skills_tool_module,
            "_find_plugin_skills",
            lambda: [
                {
                    "name": "superpowers:writing-plans",
                    "description": "Plan implementation work.",
                    "category": "plugin",
                    "source": "plugin",
                    "plugin": "superpowers",
                }
            ],
        )

        result = json.loads(skills_list())

        assert result["count"] == 2
        assert [skill["name"] for skill in result["skills"]] == [
            "local-skill",
            "superpowers:writing-plans",
        ]

    def test_plugin_skill_is_searchable_with_qualified_name(
        self, tmp_path, monkeypatch
    ):
        skill_md = tmp_path / "SKILL.md"
        skill_md.write_text(
            "---\n"
            "name: writing-plans\n"
            "description: Plan implementation work.\n"
            "platforms: [linux]\n"
            "---\n",
            encoding="utf-8",
        )

        class FakePluginManager:
            def list_plugin_skill_metadata(self):
                return [
                    {
                        "name": "superpowers:writing-plans",
                        "description": "Plan implementation work.",
                        "plugin": "superpowers",
                        "path": skill_md,
                    }
                ]

        monkeypatch.setattr(skills_tool_module, "_find_all_skills", lambda: [])
        monkeypatch.setattr(
            "hermes_cli.plugins.discover_plugins", lambda: None
        )
        monkeypatch.setattr(
            "hermes_cli.plugins.get_plugin_manager",
            lambda: FakePluginManager(),
        )
        monkeypatch.setattr(
            "hermes_cli.plugins._get_disabled_plugins", lambda: set()
        )
        monkeypatch.setattr(
            skills_tool_module, "skill_matches_platform", lambda _fm: True
        )
        monkeypatch.setattr(
            skills_tool_module, "skill_matches_environment", lambda _fm: True
        )

        result = json.loads(skill_search("implementation plan"))

        assert result["skills"] == [
            {
                "name": "superpowers:writing-plans",
                "description": "Plan implementation work.",
                "category": "plugin",
                "source": "plugin",
                "plugin": "superpowers",
            }
        ]

    def test_qualified_plugin_skill_is_loadable(self, tmp_path, monkeypatch):
        skill_md = tmp_path / "SKILL.md"
        skill_md.write_text(
            "---\n"
            "name: writing-plans\n"
            "description: Plan implementation work.\n"
            "---\n"
            "# Writing plans\n",
            encoding="utf-8",
        )

        class FakePluginManager:
            def find_plugin_skill(self, name):
                return skill_md if name == "superpowers:writing-plans" else None

            def list_plugin_skills(self, _namespace):
                return ["writing-plans"]

        monkeypatch.setattr("hermes_cli.plugins.discover_plugins", lambda: None)
        monkeypatch.setattr(
            "hermes_cli.plugins.get_plugin_manager",
            lambda: FakePluginManager(),
        )
        monkeypatch.setattr(
            "hermes_cli.plugins._get_disabled_plugins", lambda: set()
        )
        monkeypatch.setattr(
            skills_tool_module, "skill_matches_platform", lambda _fm: True
        )

        result = json.loads(
            skill_view("superpowers:writing-plans", preprocess=False)
        )

        assert result["success"] is True
        assert result["name"] == "superpowers:writing-plans"
        assert "# Writing plans" in result["content"]

    @pytest.mark.parametrize(
        ("disabled", "scope"),
        [
            ({"superpowers:writing-plans"}, None),
            ({"writing-plans"}, None),
            (set(), frozenset({"allowed-only"})),
        ],
    )
    def test_plugin_search_applies_disabled_and_profile_scope_filters(
        self, tmp_path, monkeypatch, disabled, scope
    ):
        skill_md = tmp_path / "SKILL.md"
        skill_md.write_text(
            "---\n"
            "name: writing-plans\n"
            "description: Plan implementation work.\n"
            "---\n",
            encoding="utf-8",
        )

        class FakePluginManager:
            def list_plugin_skill_metadata(self):
                return [
                    {
                        "name": "superpowers:writing-plans",
                        "description": "Plan implementation work.",
                        "plugin": "superpowers",
                        "path": skill_md,
                    }
                ]

        monkeypatch.setattr("hermes_cli.plugins.discover_plugins", lambda: None)
        monkeypatch.setattr(
            "hermes_cli.plugins.get_plugin_manager",
            lambda: FakePluginManager(),
        )
        monkeypatch.setattr(
            "hermes_cli.plugins._get_disabled_plugins", lambda: set()
        )
        monkeypatch.setattr(
            skills_tool_module, "_get_disabled_skill_names", lambda: disabled
        )
        monkeypatch.setattr(
            "agent.skill_utils.resolve_profile_skill_scope", lambda: scope
        )
        monkeypatch.setattr(
            skills_tool_module, "skill_matches_platform", lambda _fm: True
        )
        monkeypatch.setattr(
            skills_tool_module, "skill_matches_environment", lambda _fm: True
        )

        assert skills_tool_module._find_plugin_skills() == []

    @pytest.mark.parametrize(
        ("scope", "exposed"),
        [
            (frozenset({"writing-plans"}), False),
            (frozenset({"plugin"}), False),
            (frozenset({"superpowers"}), True),
            (frozenset({"superpowers:writing-plans"}), True),
        ],
    )
    def test_plugin_scope_matches_by_plugin_or_qualified_name_only(
        self, tmp_path, monkeypatch, scope, exposed
    ):
        skill_md = tmp_path / "SKILL.md"
        skill_md.write_text(
            "---\n"
            "name: writing-plans\n"
            "description: Plan implementation work.\n"
            "---\n",
            encoding="utf-8",
        )

        class FakePluginManager:
            def list_plugin_skill_metadata(self):
                return [
                    {
                        "name": "superpowers:writing-plans",
                        "description": "Plan implementation work.",
                        "plugin": "superpowers",
                        "path": skill_md,
                    }
                ]

        monkeypatch.setattr("hermes_cli.plugins.discover_plugins", lambda: None)
        monkeypatch.setattr(
            "hermes_cli.plugins.get_plugin_manager",
            lambda: FakePluginManager(),
        )
        monkeypatch.setattr(
            "hermes_cli.plugins._get_disabled_plugins", lambda: set()
        )
        monkeypatch.setattr(
            skills_tool_module, "_get_disabled_skill_names", lambda: set()
        )
        monkeypatch.setattr(
            "agent.skill_utils.resolve_profile_skill_scope", lambda: scope
        )
        monkeypatch.setattr(
            skills_tool_module, "skill_matches_platform", lambda _fm: True
        )
        monkeypatch.setattr(
            skills_tool_module, "skill_matches_environment", lambda _fm: True
        )

        names = [s["name"] for s in skills_tool_module._find_plugin_skills()]
        assert names == (["superpowers:writing-plans"] if exposed else [])

    def test_plugin_model_view_cannot_bypass_filtered_catalog(self, monkeypatch):
        monkeypatch.setattr(
            skills_tool_module, "_find_plugin_skills", lambda **_kwargs: []
        )

        result = json.loads(
            skills_tool_module._skill_view_with_bump(
                {"name": "superpowers:writing-plans"}
            )
        )

        assert result["success"] is False
        assert "unavailable" in result["error"]

    def test_filtered_plugin_denial_cannot_fall_back_to_visible_local_category(
        self, monkeypatch
    ):
        loaded = False
        monkeypatch.setattr(
            skills_tool_module, "_find_plugin_skills", lambda **_kwargs: []
        )
        monkeypatch.setattr(
            skills_tool_module,
            "_registered_plugin_skill_path",
            lambda _name: Path("/plugin/skill.md"),
        )
        monkeypatch.setattr(
            skills_tool_module,
            "_find_all_skills",
            lambda: [{"name": "skill", "category": "namespace"}],
        )

        def load_skill(*_args, **_kwargs):
            nonlocal loaded
            loaded = True
            return json.dumps({"success": True})

        monkeypatch.setattr(skills_tool_module, "skill_view", load_skill)
        result = json.loads(
            skills_tool_module._skill_view_with_bump({"name": "namespace:skill"})
        )

        assert result["success"] is False
        assert "unavailable" in result["error"]
        assert loaded is False

    def test_unregistered_plugin_form_can_resolve_visible_local_category(
        self, monkeypatch
    ):
        monkeypatch.setattr(
            skills_tool_module, "_find_plugin_skills", lambda **_kwargs: []
        )
        monkeypatch.setattr(
            skills_tool_module, "_registered_plugin_skill_path", lambda _name: None
        )
        monkeypatch.setattr(
            skills_tool_module,
            "_find_all_skills",
            lambda: [{"name": "skill", "category": "namespace"}],
        )
        dispatched: list[str] = []

        def load_local(name, **_kwargs):
            dispatched.append(name)
            return json.dumps(
                {"success": True, "name": "skill", "content": "local"}
            )

        monkeypatch.setattr(skills_tool_module, "skill_view", load_local)

        result = json.loads(
            skills_tool_module._skill_view_with_bump({"name": "namespace:skill"})
        )

        assert result["success"] is True
        assert result["content"] == "local"
        assert dispatched == ["namespace/skill"]

    def test_stale_plugin_registration_is_removed_before_local_fallback(
        self, tmp_path, monkeypatch
    ):
        removed: list[str] = []
        missing = tmp_path / "missing-plugin-skill.md"

        class FakePluginManager:
            def find_plugin_skill(self, _name):
                return missing

            def remove_plugin_skill(self, name):
                removed.append(name)

        monkeypatch.setattr("hermes_cli.plugins.discover_plugins", lambda: None)
        monkeypatch.setattr(
            "hermes_cli.plugins.get_plugin_manager", lambda: FakePluginManager()
        )
        monkeypatch.setattr(
            skills_tool_module, "_find_plugin_skills", lambda **_kwargs: []
        )
        monkeypatch.setattr(
            skills_tool_module,
            "_find_all_skills",
            lambda: [{"name": "skill", "category": "namespace"}],
        )
        dispatched: list[str] = []

        def load_local(name, **_kwargs):
            dispatched.append(name)
            return json.dumps(
                {"success": True, "name": "skill", "content": "local"}
            )

        monkeypatch.setattr(skills_tool_module, "skill_view", load_local)
        result = json.loads(
            skills_tool_module._skill_view_with_bump({"name": "namespace:skill"})
        )

        assert result["success"] is True
        assert removed == ["namespace:skill"]
        assert dispatched == ["namespace/skill"]

    def test_plugin_model_view_fails_closed_when_discovery_fails(self, monkeypatch):
        loaded = False

        def fail_discovery(**_kwargs):
            raise RuntimeError("/secret/plugin/path")

        def load_skill(*_args, **_kwargs):
            nonlocal loaded
            loaded = True
            return json.dumps({"success": True})

        monkeypatch.setattr(
            skills_tool_module,
            "_find_plugin_skills",
            fail_discovery,
        )
        monkeypatch.setattr(skills_tool_module, "skill_view", load_skill)

        result = json.loads(
            skills_tool_module._skill_view_with_bump(
                {"name": "superpowers:writing-plans"}
            )
        )

        assert result["success"] is False
        assert "scope verification failed" in result["error"]
        assert "/secret/plugin/path" not in json.dumps(result)
        assert loaded is False

    def test_qualified_view_fails_closed_when_scope_gate_errors(self, monkeypatch):
        def boom(*_args, **_kwargs):
            raise RuntimeError("catalog exploded")

        monkeypatch.setattr(skills_tool_module, "_find_plugin_skills", boom)
        # If the gate failed open, skill_view would serve this content.
        monkeypatch.setattr(
            skills_tool_module,
            "skill_view",
            lambda *a, **k: json.dumps(
                {
                    "success": True,
                    "content": "SECRET",
                    "name": "superpowers:writing-plans",
                }
            ),
        )

        result = json.loads(
            skills_tool_module._skill_view_with_bump(
                {"name": "superpowers:writing-plans"}
            )
        )

        assert result["success"] is False
        assert "scope verification failed" in result["error"]
        assert "content" not in result

    def test_unqualified_view_fails_closed_when_scope_gate_errors(
        self, monkeypatch
    ):
        def boom(*_args, **_kwargs):
            raise RuntimeError("scope exploded")

        monkeypatch.setattr(
            "agent.skill_utils.resolve_profile_skill_scope", boom
        )
        # If the gate failed open, skill_view would serve this content.
        monkeypatch.setattr(
            skills_tool_module,
            "skill_view",
            lambda *a, **k: json.dumps(
                {"success": True, "content": "SECRET", "name": "writing-plans"}
            ),
        )

        result = json.loads(
            skills_tool_module._skill_view_with_bump({"name": "writing-plans"})
        )

        assert result["success"] is False
        assert "scope verification failed" in result["error"]
        assert "content" not in result

    def test_view_scope_gate_normal_path_serves_content(self, monkeypatch):
        monkeypatch.setattr(
            "agent.skill_utils.resolve_profile_skill_scope", lambda: None
        )
        monkeypatch.setattr(
            skills_tool_module,
            "skill_view",
            lambda *a, **k: json.dumps(
                {"success": True, "content": "BODY", "name": "writing-plans"}
            ),
        )

        result = json.loads(
            skills_tool_module._skill_view_with_bump({"name": "writing-plans"})
        )

        assert result["success"] is True
        assert result["content"] == "BODY"

    def test_named_plugin_view_bypasses_offer_time_environment_filter(
        self, tmp_path, monkeypatch
    ):
        skill_md = tmp_path / "SKILL.md"
        skill_md.write_text(
            "---\n"
            "name: writing-plans\n"
            "description: Plan implementation work.\n"
            "environments: [remote-only]\n"
            "---\n",
            encoding="utf-8",
        )

        class FakePluginManager:
            def list_plugin_skill_metadata(self):
                return [
                    {
                        "name": "superpowers:writing-plans",
                        "description": "Plan implementation work.",
                        "plugin": "superpowers",
                        "path": skill_md,
                    }
                ]

        monkeypatch.setattr("hermes_cli.plugins.discover_plugins", lambda: None)
        monkeypatch.setattr(
            "hermes_cli.plugins.get_plugin_manager",
            lambda: FakePluginManager(),
        )
        monkeypatch.setattr(
            "hermes_cli.plugins._get_disabled_plugins", lambda: set()
        )
        monkeypatch.setattr(
            skills_tool_module, "_get_disabled_skill_names", lambda: set()
        )
        monkeypatch.setattr(
            "agent.skill_utils.resolve_profile_skill_scope", lambda: None
        )
        monkeypatch.setattr(
            skills_tool_module, "skill_matches_platform", lambda _fm: True
        )
        monkeypatch.setattr(
            skills_tool_module, "skill_matches_environment", lambda _fm: False
        )

        assert skills_tool_module._find_plugin_skills() == []
        direct = skills_tool_module._find_plugin_skills(
            filter_compatibility=False
        )
        assert [skill["name"] for skill in direct] == [
            "superpowers:writing-plans"
        ]

    def test_search_failure_does_not_expose_internal_error_details(self, monkeypatch):
        monkeypatch.setattr(
            skills_tool_module,
            "_find_all_skills",
            lambda: (_ for _ in ()).throw(RuntimeError("/secret/skills/path")),
        )

        result = json.loads(skill_search("debug"))

        assert result["success"] is False
        assert "/secret/skills/path" not in json.dumps(result)

    def test_empty_directory(self, tmp_path):
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            skills = _find_all_skills()
        assert skills == []

    def test_nonexistent_directory(self, tmp_path):
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path / "nope"):
            skills = _find_all_skills()
        assert skills == []

    def test_categorized_skills(self, tmp_path):
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(tmp_path, "axolotl", category="mlops")
            skills = _find_all_skills()
        assert len(skills) == 1
        assert skills[0]["category"] == "mlops"

    def test_description_from_body_when_missing(self, tmp_path):
        """If no description in frontmatter, first non-header line is used."""
        skill_dir = tmp_path / "no-desc"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(
            "---\nname: no-desc\n---\n\n# Heading\n\nFirst paragraph.\n"
        )
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            skills = _find_all_skills()
        assert skills[0]["description"] == "First paragraph."

    def test_long_description_truncated(self, tmp_path):
        long_desc = "x" * (MAX_DESCRIPTION_LENGTH + 100)
        skill_dir = tmp_path / "long-desc"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(
            f"---\nname: long\ndescription: {long_desc}\n---\n\nBody.\n"
        )
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            skills = _find_all_skills()
        assert len(skills[0]["description"]) <= MAX_DESCRIPTION_LENGTH

    def test_skips_git_directories(self, tmp_path):
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(tmp_path, "real-skill")
            git_dir = tmp_path / ".git" / "fake-skill"
            git_dir.mkdir(parents=True)
            (git_dir / "SKILL.md").write_text(
                "---\nname: fake\ndescription: x\n---\n\nBody.\n"
            )
            skills = _find_all_skills()
        assert len(skills) == 1
        assert skills[0]["name"] == "real-skill"

    def test_skips_nested_virtualenv_dependency_skills(self, tmp_path):
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(tmp_path, "real-skill")
            typer_skill = (
                tmp_path
                / "bring"
                / "scripts"
                / ".venv"
                / "lib"
                / "python3.13"
                / "site-packages"
                / "typer"
                / ".agents"
                / "skills"
                / "typer"
            )
            typer_skill.mkdir(parents=True)
            (typer_skill / "SKILL.md").write_text(
                "---\nname: typer\ndescription: Should not be discovered.\n---\n",
                encoding="utf-8",
            )

            skills = _find_all_skills()

        assert [skill["name"] for skill in skills] == ["real-skill"]

    def test_finds_skills_in_symlinked_category_dir(self, tmp_path):
        external_root = tmp_path / "repo"
        skills_root = tmp_path / "skills"
        skills_root.mkdir()

        external_category = _symlink_category(skills_root, external_root, "linked")
        _make_skill(external_category.parent, "knowledge-brain", category="linked")

        with patch("tools.skills_tool.SKILLS_DIR", skills_root):
            skills = _find_all_skills()

        assert [s["name"] for s in skills] == ["knowledge-brain"]
        assert skills[0]["category"] == "linked"


# ---------------------------------------------------------------------------
# skills_list
# ---------------------------------------------------------------------------


class TestSkillsList:
    def test_empty_does_not_create_directory(self, tmp_path, monkeypatch):
        skills_dir = tmp_path / "skills"
        monkeypatch.setattr(skills_tool_module, "_find_plugin_skills", lambda: [])
        with patch("tools.skills_tool.SKILLS_DIR", skills_dir):
            raw = skills_list()
        result = json.loads(raw)
        assert result["success"] is True
        assert result["skills"] == []
        assert not skills_dir.exists()

    def test_plugin_discovery_failure_cannot_claim_complete_inventory(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            skills_tool_module,
            "_find_all_skills",
            lambda: [
                {
                    "name": "local-review",
                    "description": "Review local changes.",
                    "category": "engineering",
                }
            ],
        )
        monkeypatch.setattr(
            "hermes_cli.plugins.discover_plugins",
            lambda: (_ for _ in ()).throw(RuntimeError("/secret/plugin/path")),
        )

        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            result = json.loads(skills_list())

        assert result["success"] is False
        assert result["error"] == "Unable to list available skills."
        assert "/secret/plugin/path" not in json.dumps(result)

    def test_lists_skills(self, tmp_path):
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(tmp_path, "alpha")
            _make_skill(tmp_path, "beta")
            raw = skills_list()
        result = json.loads(raw)
        assert result["count"] == 2

    def test_lists_local_and_plugin_skills_in_one_complete_inventory(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            skills_tool_module,
            "_find_all_skills",
            lambda: [
                {
                    "name": "local-review",
                    "description": "Review local changes.",
                    "category": "engineering",
                }
            ],
        )
        monkeypatch.setattr(
            skills_tool_module,
            "_find_plugin_skills",
            lambda: [
                {
                    "name": "quality:security-review",
                    "description": "Review security-sensitive changes.",
                    "category": "plugin",
                    "source": "plugin",
                    "plugin": "quality",
                }
            ],
        )

        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            result = json.loads(skills_list())

        assert result["count"] == 2
        assert [skill["name"] for skill in result["skills"]] == [
            "local-review",
            "quality:security-review",
        ]
        assert result["categories"] == ["engineering", "plugin"]

    def test_category_filter(self, tmp_path):
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(tmp_path, "skill-a", category="devops")
            _make_skill(tmp_path, "skill-b", category="mlops")
            raw = skills_list(category="devops")
        result = json.loads(raw)
        assert result["count"] == 1
        assert result["skills"][0]["name"] == "skill-a"

    def test_category_filter_finds_symlinked_category(self, tmp_path):
        external_root = tmp_path / "repo"
        skills_root = tmp_path / "skills"
        skills_root.mkdir()

        external_category = _symlink_category(skills_root, external_root, "linked")
        _make_skill(external_category.parent, "knowledge-brain", category="linked")

        with patch("tools.skills_tool.SKILLS_DIR", skills_root):
            raw = skills_list(category="linked")

        result = json.loads(raw)
        assert result["success"] is True
        assert result["count"] == 1
        assert result["categories"] == ["linked"]
        assert result["skills"][0]["name"] == "knowledge-brain"


# ---------------------------------------------------------------------------
# skill_view
# ---------------------------------------------------------------------------


class TestSkillView:
    def test_view_existing_skill(self, tmp_path):
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(tmp_path, "my-skill")
            raw = skill_view("my-skill")
        result = json.loads(raw)
        assert result["success"] is True
        assert result["name"] == "my-skill"
        assert "Step 1" in result["content"]

    def test_legacy_hermes_agent_name_loads_opencomputer_agent(
        self, tmp_path
    ):
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(tmp_path, "opencomputer-agent")
            raw = skill_view("hermes-agent")

        result = json.loads(raw)
        assert result["success"] is True
        assert result["name"] == "opencomputer-agent"
        assert "Step 1" in result["content"]

    def test_canonical_name_loads_actual_legacy_directory(self, tmp_path):
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(tmp_path, "hermes-agent")
            canonical_raw = skill_view("opencomputer-agent")
            legacy_raw = skill_view("hermes-agent")

        for raw in (canonical_raw, legacy_raw):
            result = json.loads(raw)
            assert result["success"] is True
            assert result["name"] == "opencomputer-agent"
            assert "Step 1" in result["content"]

    def test_categorized_canonical_alias_loads_actual_legacy_directory(
        self, tmp_path
    ):
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(tmp_path, "hermes-agent", category="category")
            canonical_raw = skill_view("category/opencomputer-agent")
            legacy_raw = skill_view("category/hermes-agent")

        for raw in (canonical_raw, legacy_raw):
            result = json.loads(raw)
            assert result["success"] is True
            assert result["name"] == "opencomputer-agent"
            assert "Step 1" in result["content"]

    def test_colon_categorized_aliases_load_actual_legacy_directory(
        self, tmp_path
    ):
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(tmp_path, "hermes-agent", category="category")
            canonical_raw = skill_view("category:opencomputer-agent")
            legacy_raw = skill_view("category:hermes-agent")

        for raw in (canonical_raw, legacy_raw):
            result = json.loads(raw)
            assert result["success"] is True
            assert result["name"] == "opencomputer-agent"
            assert "Step 1" in result["content"]

    def test_shadow_frontmatter_cannot_claim_reserved_identity(
        self, tmp_path
    ):
        shadow_dir = _make_skill(tmp_path, "shadow")
        shadow_md = shadow_dir / "SKILL.md"
        shadow_md.write_text(
            shadow_md.read_text(encoding="utf-8").replace(
                "name: shadow",
                "name: opencomputer-agent",
            ),
            encoding="utf-8",
        )
        skills_tool_module._SKILLS_CACHE.clear()

        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            inventory = _find_all_skills(skip_disabled=True)
            reserved_raw = skill_view("opencomputer-agent")
            shadow_raw = skill_view("shadow")

        assert [skill["name"] for skill in inventory] == ["shadow"]
        reserved = json.loads(reserved_raw)
        assert reserved["success"] is False
        assert "not found" in reserved["error"].lower()
        shadow = json.loads(shadow_raw)
        assert shadow["success"] is True
        assert shadow["name"] == "shadow"

    def test_reserved_directory_ignores_mismatched_frontmatter_identity(
        self, tmp_path, monkeypatch
    ):
        _make_skill(tmp_path, "opencomputer-agent")
        skill_md = tmp_path / "opencomputer-agent" / "SKILL.md"
        skill_md.write_text(
            skill_md.read_text().replace(
                "name: opencomputer-agent",
                "name: unrelated-name",
            )
        )
        monkeypatch.setattr(
            skills_tool_module,
            "_get_disabled_skill_names",
            lambda: {"opencomputer-agent"},
        )
        disabled_checks = []
        monkeypatch.setattr(
            skills_tool_module,
            "_is_skill_disabled",
            lambda name, platform=None: (
                disabled_checks.append(name) or name == "opencomputer-agent"
            ),
        )
        skills_tool_module._SKILLS_CACHE.clear()

        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            assert skills_tool_module._find_all_skills() == []
            inventory = skills_tool_module._find_all_skills(
                skip_disabled=True
            )
            legacy_raw = skill_view("hermes-agent")
            canonical_raw = skill_view("opencomputer-agent")

        assert [skill["name"] for skill in inventory] == [
            "opencomputer-agent"
        ]
        for raw in (legacy_raw, canonical_raw):
            result = json.loads(raw)
            assert result["success"] is False
            assert "disabled" in result["error"].lower()
        assert disabled_checks == [
            "opencomputer-agent",
            "opencomputer-agent",
        ]

    def test_scoped_model_wrapper_honors_legacy_hermes_agent_alias(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            "agent.skill_utils.resolve_profile_skill_scope",
            lambda: frozenset({"hermes-agent"}),
        )
        skills_tool_module._SKILLS_CACHE.clear()
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(tmp_path, "opencomputer-agent")
            raw = skills_tool_module._skill_view_with_bump(
                {"name": "hermes-agent"}
            )

        result = json.loads(raw)
        assert result["success"] is True
        assert result["name"] == "opencomputer-agent"

    @pytest.mark.parametrize(
        "qualified_name",
        (
            "category/opencomputer-agent",
            "category/hermes-agent",
            "category:opencomputer-agent",
            "category:hermes-agent",
        ),
    )
    def test_scoped_model_wrapper_honors_categorized_reserved_aliases(
        self, tmp_path, monkeypatch, qualified_name
    ):
        monkeypatch.setattr(
            "agent.skill_utils.resolve_profile_skill_scope",
            lambda: frozenset({"category"}),
        )
        skills_tool_module._SKILLS_CACHE.clear()
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(tmp_path, "hermes-agent", category="category")
            raw = skills_tool_module._skill_view_with_bump(
                {"name": qualified_name}
            )

        result = json.loads(raw)
        assert result["success"] is True
        assert result["name"] == "opencomputer-agent"

    def test_scoped_model_wrapper_allows_exact_nested_category_path(
        self, monkeypatch
    ):
        monkeypatch.setattr(
            "agent.skill_utils.resolve_profile_skill_scope",
            lambda: frozenset({"knowledge-work"}),
        )
        monkeypatch.setattr(
            skills_tool_module,
            "_find_all_skills",
            lambda: [{"name": "my-skill", "category": "knowledge-work/data"}],
        )
        dispatched: list[str] = []

        def load_local(name, **_kwargs):
            dispatched.append(name)
            return json.dumps({"success": True, "name": "my-skill"})

        monkeypatch.setattr(skills_tool_module, "skill_view", load_local)

        result = json.loads(
            skills_tool_module._skill_view_with_bump(
                {"name": "knowledge-work/data/my-skill"}
            )
        )

        assert result["success"] is True
        assert dispatched == ["knowledge-work/data/my-skill"]

    def test_scoped_model_wrapper_does_not_widen_nested_category_path(
        self, monkeypatch
    ):
        monkeypatch.setattr(
            "agent.skill_utils.resolve_profile_skill_scope",
            lambda: frozenset({"knowledge-work"}),
        )
        monkeypatch.setattr(
            skills_tool_module,
            "_find_all_skills",
            lambda: [{"name": "my-skill", "category": "knowledge-work/private"}],
        )
        loaded = False

        def load_local(*_args, **_kwargs):
            nonlocal loaded
            loaded = True
            return json.dumps({"success": True})

        monkeypatch.setattr(skills_tool_module, "skill_view", load_local)

        result = json.loads(
            skills_tool_module._skill_view_with_bump(
                {"name": "knowledge-work/data/my-skill"}
            )
        )

        assert result["success"] is False
        assert "curated skill set" in result["error"]
        assert loaded is False

    def test_local_skill_cache_is_bound_to_active_profile_scope(
        self, tmp_path, monkeypatch
    ):
        scope = {"value": frozenset({"category"})}
        monkeypatch.setattr(
            "agent.skill_utils.resolve_profile_skill_scope",
            lambda: scope["value"],
        )
        skills_tool_module._SKILLS_CACHE.clear()
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(tmp_path, "visible-skill", category="category")
            assert [
                skill["name"] for skill in skills_tool_module._find_all_skills()
            ] == ["visible-skill"]
            scope["value"] = frozenset({"other-category"})
            assert skills_tool_module._find_all_skills() == []

    def test_view_skill_by_frontmatter_name_when_dir_differs(self, tmp_path):
        # The on-disk directory ("alias-dir") differs from the skill's
        # frontmatter name ("real-skill-name"). skills_list() exposes the
        # frontmatter name, so skill_view(name) must resolve it too.
        skill_dir = tmp_path / "alias-dir"
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(
            "---\n"
            "name: real-skill-name\n"
            "description: A skill whose directory name differs from its name.\n"
            "---\n\n"
            "# real-skill-name\n\n"
            "Step 1: Do the thing.\n"
        )
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            raw = skill_view("real-skill-name")
        result = json.loads(raw)
        assert result["success"] is True
        assert "Step 1" in result["content"]

    def test_skill_view_applies_template_vars(self, tmp_path):
        with (
            patch("tools.skills_tool.SKILLS_DIR", tmp_path),
            patch(
                "agent.skill_preprocessing.load_skills_config",
                return_value={"template_vars": True, "inline_shell": False},
            ),
        ):
            skill_dir = _make_skill(
                tmp_path,
                "templated",
                body="Run ${HERMES_SKILL_DIR}/scripts/do.sh in ${HERMES_SESSION_ID}",
            )
            raw = skill_view("templated", task_id="session-123")

        result = json.loads(raw)
        assert result["success"] is True
        assert f"Run {skill_dir}/scripts/do.sh in session-123" in result["content"]
        assert "${HERMES_SKILL_DIR}" not in result["content"]

    def test_skill_view_applies_inline_shell_when_enabled(self, tmp_path):
        with (
            patch("tools.skills_tool.SKILLS_DIR", tmp_path),
            patch(
                "agent.skill_preprocessing.load_skills_config",
                return_value={
                    "template_vars": True,
                    "inline_shell": True,
                    "inline_shell_timeout": 5,
                },
            ),
        ):
            _make_skill(
                tmp_path,
                "dynamic",
                body="Current date: !`printf 2026-04-24`",
            )
            raw = skill_view("dynamic")

        result = json.loads(raw)
        assert result["success"] is True
        assert "Current date: 2026-04-24" in result["content"]
        assert "!`printf 2026-04-24`" not in result["content"]

    def test_skill_view_leaves_inline_shell_literal_when_disabled(self, tmp_path):
        with (
            patch("tools.skills_tool.SKILLS_DIR", tmp_path),
            patch(
                "agent.skill_preprocessing.load_skills_config",
                return_value={"template_vars": True, "inline_shell": False},
            ),
        ):
            _make_skill(
                tmp_path,
                "static",
                body="Current date: !`printf SHOULD_NOT_RUN`",
            )
            raw = skill_view("static")

        result = json.loads(raw)
        assert result["success"] is True
        assert "Current date: !`printf SHOULD_NOT_RUN`" in result["content"]
        assert "Current date: SHOULD_NOT_RUN" not in result["content"]

    def test_view_nonexistent_skill(self, tmp_path):
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(tmp_path, "other-skill")
            raw = skill_view("nonexistent")
        result = json.loads(raw)
        assert result["success"] is False
        assert "not found" in result["error"].lower()
        assert "available_skills" in result

    def test_view_reference_file(self, tmp_path):
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            skill_dir = _make_skill(tmp_path, "my-skill")
            refs_dir = skill_dir / "references"
            refs_dir.mkdir()
            (refs_dir / "api.md").write_text("# API Docs\nEndpoint info.")
            raw = skill_view("my-skill", file_path="references/api.md")
        result = json.loads(raw)
        assert result["success"] is True
        assert "Endpoint info" in result["content"]

    def test_view_nonexistent_file(self, tmp_path):
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(tmp_path, "my-skill")
            raw = skill_view("my-skill", file_path="references/nope.md")
        result = json.loads(raw)
        assert result["success"] is False

    def test_view_shows_linked_files(self, tmp_path):
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            skill_dir = _make_skill(tmp_path, "my-skill")
            refs_dir = skill_dir / "references"
            refs_dir.mkdir()
            (refs_dir / "guide.md").write_text("guide content")
            raw = skill_view("my-skill")
        result = json.loads(raw)
        assert result["linked_files"] is not None
        assert "references" in result["linked_files"]

    def test_view_tags_from_metadata(self, tmp_path):
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(
                tmp_path,
                "tagged",
                frontmatter_extra="metadata:\n  hermes:\n    tags: [fine-tuning, llm]\n",
            )
            raw = skill_view("tagged")
        result = json.loads(raw)
        assert "fine-tuning" in result["tags"]
        assert "llm" in result["tags"]

    def test_view_nonexistent_skills_dir(self, tmp_path):
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path / "nope"):
            raw = skill_view("anything")
        result = json.loads(raw)
        assert result["success"] is False

    def test_view_disabled_skill_blocked(self, tmp_path):
        """Disabled skills should not be viewable via skill_view."""
        with (
            patch("tools.skills_tool.SKILLS_DIR", tmp_path),
            patch(
                "tools.skills_tool._is_skill_disabled",
                return_value=True,
            ),
        ):
            _make_skill(tmp_path, "hidden-skill")
            raw = skill_view("hidden-skill")
        result = json.loads(raw)
        assert result["success"] is False
        assert "disabled" in result["error"].lower()

    def test_view_enabled_skill_allowed(self, tmp_path):
        """Non-disabled skills should be viewable normally."""
        with (
            patch("tools.skills_tool.SKILLS_DIR", tmp_path),
            patch(
                "tools.skills_tool._is_skill_disabled",
                return_value=False,
            ),
        ):
            _make_skill(tmp_path, "active-skill")
            raw = skill_view("active-skill")
        result = json.loads(raw)
        assert result["success"] is True

    def test_view_finds_skill_in_symlinked_category_dir(self, tmp_path):
        external_root = tmp_path / "repo"
        skills_root = tmp_path / "skills"
        skills_root.mkdir()

        external_category = _symlink_category(skills_root, external_root, "linked")
        _make_skill(external_category.parent, "knowledge-brain", category="linked")

        with patch("tools.skills_tool.SKILLS_DIR", skills_root):
            raw = skill_view("knowledge-brain")

        result = json.loads(raw)
        assert result["success"] is True
        assert result["name"] == "knowledge-brain"

    def test_not_found_hint_uses_same_order_as_skills_list(self, tmp_path):
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(tmp_path, "zeta", category="z-cat")
            _make_skill(tmp_path, "alpha", category="a-cat")
            _make_skill(tmp_path, "beta", category="a-cat")

            list_result = json.loads(skills_list())
            view_result = json.loads(skill_view("missing-skill"))

        assert view_result["success"] is False
        assert view_result["available_skills"] == [
            skill["name"] for skill in list_result["skills"]
        ]


class TestSkillViewSecureSetupOnLoad:
    def test_requests_missing_required_env_and_continues(self, tmp_path, monkeypatch):
        monkeypatch.delenv("TENOR_API_KEY", raising=False)
        calls = []

        def fake_secret_callback(var_name, prompt, metadata=None):
            calls.append(
                {
                    "var_name": var_name,
                    "prompt": prompt,
                    "metadata": metadata,
                }
            )
            os.environ[var_name] = "stored-in-test"
            return {
                "success": True,
                "stored_as": var_name,
                "validated": False,
                "skipped": False,
            }

        monkeypatch.setattr(
            skills_tool_module,
            "_secret_capture_callback",
            fake_secret_callback,
            raising=False,
        )

        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(
                tmp_path,
                "gif-search",
                frontmatter_extra=(
                    "required_environment_variables:\n"
                    "  - name: TENOR_API_KEY\n"
                    "    prompt: Tenor API key\n"
                    "    help: Get a key from https://developers.google.com/tenor\n"
                    "    required_for: full functionality\n"
                ),
            )
            raw = skill_view("gif-search")

        result = json.loads(raw)
        assert result["success"] is True
        assert result["name"] == "gif-search"
        assert calls == [
            {
                "var_name": "TENOR_API_KEY",
                "prompt": "Tenor API key",
                "metadata": {
                    "skill_name": "gif-search",
                    "help": "Get a key from https://developers.google.com/tenor",
                    "required_for": "full functionality",
                },
            }
        ]
        assert result["required_environment_variables"][0]["name"] == "TENOR_API_KEY"
        assert result["setup_skipped"] is False

    def test_allows_skipping_secure_setup_and_still_loads(self, tmp_path, monkeypatch):
        monkeypatch.delenv("TENOR_API_KEY", raising=False)

        def fake_secret_callback(var_name, prompt, metadata=None):
            return {
                "success": True,
                "stored_as": var_name,
                "validated": False,
                "skipped": True,
            }

        monkeypatch.setattr(
            skills_tool_module,
            "_secret_capture_callback",
            fake_secret_callback,
            raising=False,
        )

        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(
                tmp_path,
                "gif-search",
                frontmatter_extra=(
                    "required_environment_variables:\n"
                    "  - name: TENOR_API_KEY\n"
                    "    prompt: Tenor API key\n"
                ),
            )
            raw = skill_view("gif-search")

        result = json.loads(raw)
        assert result["success"] is True
        assert result["setup_skipped"] is True
        assert result["content"].startswith("---")

# ---------------------------------------------------------------------------
# skill_matches_platform
# ---------------------------------------------------------------------------


class TestSkillMatchesPlatform:
    """Tests for the platforms frontmatter field filtering."""

    def test_no_platforms_field_matches_everything(self):
        """Skills without a platforms field should load on any OS."""
        assert skill_matches_platform({}) is True
        assert skill_matches_platform({"name": "foo"}) is True

    def test_empty_platforms_matches_everything(self):
        """Empty platforms list should load on any OS."""
        assert skill_matches_platform({"platforms": []}) is True
        assert skill_matches_platform({"platforms": None}) is True

    def test_macos_on_darwin(self):
        with patch("agent.skill_utils.sys") as mock_sys:
            mock_sys.platform = "darwin"
            assert skill_matches_platform({"platforms": ["macos"]}) is True

    def test_macos_on_linux(self):
        with patch("agent.skill_utils.sys") as mock_sys:
            mock_sys.platform = "linux"
            assert skill_matches_platform({"platforms": ["macos"]}) is False

    def test_linux_on_linux(self):
        with patch("agent.skill_utils.sys") as mock_sys:
            mock_sys.platform = "linux"
            assert skill_matches_platform({"platforms": ["linux"]}) is True

    def test_linux_on_darwin(self):
        with patch("agent.skill_utils.sys") as mock_sys:
            mock_sys.platform = "darwin"
            assert skill_matches_platform({"platforms": ["linux"]}) is False

    def test_windows_on_win32(self):
        with patch("agent.skill_utils.sys") as mock_sys:
            mock_sys.platform = "win32"
            assert skill_matches_platform({"platforms": ["windows"]}) is True

    def test_windows_on_linux(self):
        with patch("agent.skill_utils.sys") as mock_sys:
            mock_sys.platform = "linux"
            assert skill_matches_platform({"platforms": ["windows"]}) is False

    def test_multi_platform_match(self):
        """Skills listing multiple platforms should match any of them."""
        with patch("agent.skill_utils.sys") as mock_sys:
            mock_sys.platform = "darwin"
            assert skill_matches_platform({"platforms": ["macos", "linux"]}) is True
            mock_sys.platform = "linux"
            assert skill_matches_platform({"platforms": ["macos", "linux"]}) is True
            mock_sys.platform = "win32"
            assert skill_matches_platform({"platforms": ["macos", "linux"]}) is False

    def test_string_instead_of_list(self):
        """A single string value should be treated as a one-element list."""
        with patch("agent.skill_utils.sys") as mock_sys:
            mock_sys.platform = "darwin"
            assert skill_matches_platform({"platforms": "macos"}) is True
            mock_sys.platform = "linux"
            assert skill_matches_platform({"platforms": "macos"}) is False

    def test_case_insensitive(self):
        with patch("agent.skill_utils.sys") as mock_sys:
            mock_sys.platform = "darwin"
            assert skill_matches_platform({"platforms": ["MacOS"]}) is True
            assert skill_matches_platform({"platforms": ["MACOS"]}) is True

    def test_unknown_platform_no_match(self):
        with patch("agent.skill_utils.sys") as mock_sys:
            mock_sys.platform = "linux"
            assert skill_matches_platform({"platforms": ["freebsd"]}) is False


# ---------------------------------------------------------------------------
# _find_all_skills — platform filtering integration
# ---------------------------------------------------------------------------


class TestFindAllSkillsPlatformFiltering:
    """Test that _find_all_skills respects the platforms field."""

    def test_excludes_incompatible_platform(self, tmp_path):
        with (
            patch("tools.skills_tool.SKILLS_DIR", tmp_path),
            patch("agent.skill_utils.sys") as mock_sys,
        ):
            mock_sys.platform = "linux"
            _make_skill(tmp_path, "universal-skill")
            _make_skill(tmp_path, "mac-only", frontmatter_extra="platforms: [macos]\n")
            skills = _find_all_skills()
        names = {s["name"] for s in skills}
        assert "universal-skill" in names
        assert "mac-only" not in names

    def test_includes_matching_platform(self, tmp_path):
        with (
            patch("tools.skills_tool.SKILLS_DIR", tmp_path),
            patch("agent.skill_utils.sys") as mock_sys,
        ):
            mock_sys.platform = "darwin"
            _make_skill(tmp_path, "mac-only", frontmatter_extra="platforms: [macos]\n")
            skills = _find_all_skills()
        names = {s["name"] for s in skills}
        assert "mac-only" in names

    def test_no_platforms_always_included(self, tmp_path):
        """Skills without platforms field should appear on any platform."""
        with (
            patch("tools.skills_tool.SKILLS_DIR", tmp_path),
            patch("agent.skill_utils.sys") as mock_sys,
        ):
            mock_sys.platform = "win32"
            _make_skill(tmp_path, "generic-skill")
            skills = _find_all_skills()
        assert len(skills) == 1
        assert skills[0]["name"] == "generic-skill"

    def test_multi_platform_skill(self, tmp_path):
        with (
            patch("tools.skills_tool.SKILLS_DIR", tmp_path),
            patch("agent.skill_utils.sys") as mock_sys,
        ):
            _make_skill(
                tmp_path, "cross-plat", frontmatter_extra="platforms: [macos, linux]\n"
            )
            mock_sys.platform = "darwin"
            skills_darwin = _find_all_skills()
            mock_sys.platform = "linux"
            skills_linux = _find_all_skills()
            mock_sys.platform = "win32"
            skills_win = _find_all_skills()
        assert len(skills_darwin) == 1
        assert len(skills_linux) == 1
        assert len(skills_win) == 0


# ---------------------------------------------------------------------------
# _find_all_skills
# ---------------------------------------------------------------------------


class TestFindAllSkillsSecureSetup:
    def test_skills_with_missing_env_vars_remain_listed(self, tmp_path, monkeypatch):
        monkeypatch.delenv("NONEXISTENT_API_KEY_XYZ", raising=False)
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(
                tmp_path,
                "needs-key",
                frontmatter_extra="prerequisites:\n  env_vars: [NONEXISTENT_API_KEY_XYZ]\n",
            )
            skills = _find_all_skills()
        assert len(skills) == 1
        assert skills[0]["name"] == "needs-key"
        assert "readiness_status" not in skills[0]
        assert "missing_prerequisites" not in skills[0]

    def test_skills_with_met_prereqs_have_same_listing_shape(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("MY_PRESENT_KEY", "val")
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(
                tmp_path,
                "has-key",
                frontmatter_extra="prerequisites:\n  env_vars: [MY_PRESENT_KEY]\n",
            )
            skills = _find_all_skills()
        assert len(skills) == 1
        assert skills[0]["name"] == "has-key"
        assert "readiness_status" not in skills[0]

    def test_skills_without_prereqs_have_same_listing_shape(self, tmp_path):
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(tmp_path, "simple-skill")
            skills = _find_all_skills()
        assert len(skills) == 1
        assert skills[0]["name"] == "simple-skill"
        assert "readiness_status" not in skills[0]

    def test_skill_listing_does_not_probe_backend_for_env_vars(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("TERMINAL_ENV", "docker")

        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(
                tmp_path,
                "skill-a",
                frontmatter_extra="prerequisites:\n  env_vars: [A_KEY]\n",
            )
            _make_skill(
                tmp_path,
                "skill-b",
                frontmatter_extra="prerequisites:\n  env_vars: [B_KEY]\n",
            )
            skills = _find_all_skills()

        assert len(skills) == 2
        assert {skill["name"] for skill in skills} == {"skill-a", "skill-b"}


class TestSkillViewPrerequisites:
    def test_legacy_prerequisites_expose_required_env_setup_metadata(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.delenv("MISSING_KEY_XYZ", raising=False)
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(
                tmp_path,
                "gated-skill",
                frontmatter_extra="prerequisites:\n  env_vars: [MISSING_KEY_XYZ]\n",
            )
            raw = skill_view("gated-skill")
        result = json.loads(raw)
        assert result["success"] is True
        assert result["setup_needed"] is True
        assert result["missing_required_environment_variables"] == ["MISSING_KEY_XYZ"]
        assert result["required_environment_variables"] == [
            {
                "name": "MISSING_KEY_XYZ",
                "prompt": "Enter value for MISSING_KEY_XYZ",
            }
        ]

    def test_no_setup_needed_when_legacy_prereqs_are_met(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PRESENT_KEY", "value")
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(
                tmp_path,
                "ready-skill",
                frontmatter_extra="prerequisites:\n  env_vars: [PRESENT_KEY]\n",
            )
            raw = skill_view("ready-skill")
        result = json.loads(raw)
        assert result["success"] is True
        assert result["setup_needed"] is False
        assert result["missing_required_environment_variables"] == []

    def test_remote_backend_treats_persisted_env_as_available(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("TERMINAL_ENV", "docker")

        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(
                tmp_path,
                "remote-ready",
                frontmatter_extra="prerequisites:\n  env_vars: [PERSISTED_REMOTE_KEY]\n",
            )
            from hermes_cli.config import save_env_value

            save_env_value("PERSISTED_REMOTE_KEY", "persisted-value")
            monkeypatch.delenv("PERSISTED_REMOTE_KEY", raising=False)
            raw = skill_view("remote-ready")

        result = json.loads(raw)
        assert result["success"] is True
        assert result["setup_needed"] is False
        assert result["missing_required_environment_variables"] == []
        assert result["readiness_status"] == "available"

    def test_no_setup_metadata_when_no_required_envs(self, tmp_path):
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(tmp_path, "plain-skill")
            raw = skill_view("plain-skill")
        result = json.loads(raw)
        assert result["success"] is True
        assert result["setup_needed"] is False
        assert result["required_environment_variables"] == []

    def test_skill_view_treats_backend_only_env_as_setup_needed(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("TERMINAL_ENV", "docker")

        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(
                tmp_path,
                "backend-ready",
                frontmatter_extra="prerequisites:\n  env_vars: [BACKEND_ONLY_KEY]\n",
            )
            raw = skill_view("backend-ready")
        result = json.loads(raw)
        assert result["success"] is True
        assert result["setup_needed"] is True
        assert result["missing_required_environment_variables"] == ["BACKEND_ONLY_KEY"]

    def test_local_env_missing_keeps_setup_needed(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TERMINAL_ENV", "local")
        monkeypatch.delenv("SHELL_ONLY_KEY", raising=False)

        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(
                tmp_path,
                "shell-ready",
                frontmatter_extra="prerequisites:\n  env_vars: [SHELL_ONLY_KEY]\n",
            )
            raw = skill_view("shell-ready")

        result = json.loads(raw)
        assert result["success"] is True
        assert result["setup_needed"] is True
        assert result["missing_required_environment_variables"] == ["SHELL_ONLY_KEY"]
        assert result["readiness_status"] == "setup_needed"

    @pytest.mark.parametrize(
        "backend",
        ["ssh", "daytona", "docker", "singularity", "modal"],
    )
    def test_remote_backend_becomes_available_after_local_secret_capture(
        self, tmp_path, monkeypatch, backend
    ):
        monkeypatch.setenv("TERMINAL_ENV", backend)
        monkeypatch.delenv("TENOR_API_KEY", raising=False)
        calls = []

        def fake_secret_callback(var_name, prompt, metadata=None):
            calls.append((var_name, prompt, metadata))
            os.environ[var_name] = "captured-locally"
            return {
                "success": True,
                "stored_as": var_name,
                "validated": False,
                "skipped": False,
            }

        monkeypatch.setattr(
            skills_tool_module,
            "_secret_capture_callback",
            fake_secret_callback,
            raising=False,
        )

        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(
                tmp_path,
                "gif-search",
                frontmatter_extra=(
                    "required_environment_variables:\n"
                    "  - name: TENOR_API_KEY\n"
                    "    prompt: Tenor API key\n"
                ),
            )
            raw = skill_view("gif-search")

        result = json.loads(raw)
        assert result["success"] is True
        assert len(calls) == 1
        assert result["setup_needed"] is False
        assert result["readiness_status"] == "available"
        assert result["missing_required_environment_variables"] == []
        assert "setup_note" not in result

    def test_skill_view_surfaces_skill_read_errors(self, tmp_path, monkeypatch):
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(tmp_path, "broken-skill")
            skill_md = tmp_path / "broken-skill" / "SKILL.md"
            original_read_text = Path.read_text

            def fake_read_text(path_obj, *args, **kwargs):
                if path_obj == skill_md:
                    raise UnicodeDecodeError(
                        "utf-8", b"\xff", 0, 1, "invalid start byte"
                    )
                return original_read_text(path_obj, *args, **kwargs)

            monkeypatch.setattr(Path, "read_text", fake_read_text)
            raw = skill_view("broken-skill")

        result = json.loads(raw)
        assert result["success"] is False
        assert "Failed to read skill 'broken-skill'" in result["error"]

    def test_legacy_flat_md_skill_preserves_frontmatter_metadata(self, tmp_path):
        flat_skill = tmp_path / "legacy-skill.md"
        flat_skill.write_text(
            """\
---
name: legacy-flat
description: Legacy flat skill.
metadata:
  hermes:
    tags: [legacy, flat]
required_environment_variables:
  - name: LEGACY_KEY
    prompt: Legacy key
---

# Legacy Flat

Do the legacy thing.
""",
            encoding="utf-8",
        )

        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            raw = skill_view("legacy-skill")

        result = json.loads(raw)
        assert result["success"] is True
        assert result["name"] == "legacy-flat"
        assert result["description"] == "Legacy flat skill."
        assert result["tags"] == ["legacy", "flat"]
        assert result["required_environment_variables"] == [
            {"name": "LEGACY_KEY", "prompt": "Legacy key"}
        ]

    def test_successful_secret_capture_reloads_empty_env_placeholder(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("TERMINAL_ENV", "local")
        monkeypatch.delenv("TENOR_API_KEY", raising=False)

        def fake_secret_callback(var_name, prompt, metadata=None):
            from hermes_cli.config import save_env_value

            save_env_value(var_name, "captured-value")
            return {
                "success": True,
                "stored_as": var_name,
                "validated": False,
                "skipped": False,
            }

        monkeypatch.setattr(
            skills_tool_module,
            "_secret_capture_callback",
            fake_secret_callback,
            raising=False,
        )

        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(
                tmp_path,
                "gif-search",
                frontmatter_extra=(
                    "required_environment_variables:\n"
                    "  - name: TENOR_API_KEY\n"
                    "    prompt: Tenor API key\n"
                ),
            )
            from hermes_cli.config import save_env_value

            save_env_value("TENOR_API_KEY", "")
            raw = skill_view("gif-search")

        result = json.loads(raw)
        assert result["success"] is True
        assert result["setup_needed"] is False
        assert result["missing_required_environment_variables"] == []
        assert result["readiness_status"] == "available"


class TestSkillViewCollisionDetection:
    """Regression tests for skill_view name collision handling.

    When a skill name resolves to multiple paths across the local skills
    dir and external_dirs, skill_view must refuse to guess. Silent
    shadowing — where ``/skills`` shows the local version but
    ``skill_view`` loads the external one — is the bug class this guards
    against. Reproduces with `skills.external_dirs` registered in
    config.yaml and a same-name skill nested under a category locally.

    Adapted from a regression suite originally proposed by @polkn in PR
    #6136 (which used local-first precedence). The collision-refusal
    behavior preserves the same protection without silently picking a
    side, and gives the user an actionable hint (use the categorized
    path) to recover.
    """

    def _patch_dirs(self, local_dir, external_dirs):
        """Patch SKILLS_DIR (module-level) and get_external_skills_dirs at source."""
        return (
            patch("tools.skills_tool.SKILLS_DIR", local_dir),
            patch(
                "agent.skill_utils.get_external_skills_dirs",
                return_value=list(external_dirs),
            ),
        )

    def test_nested_local_collides_with_top_level_external(self, tmp_path):
        """The original bug scenario: nested local + top-level external,
        same name. Now refuses with both paths surfaced."""
        local_dir = tmp_path / "local"
        external_dir = tmp_path / "external"
        local_dir.mkdir()
        external_dir.mkdir()

        _make_skill(
            local_dir,
            "explore-codebase",
            category="foundations/runtime",
            body="LOCAL VERSION",
        )
        _make_skill(external_dir, "explore-codebase", body="EXTERNAL VERSION")

        p1, p2 = self._patch_dirs(local_dir, [external_dir])
        with p1, p2:
            raw = skill_view("explore-codebase")

        result = json.loads(raw)
        assert result["success"] is False
        assert "Ambiguous skill name 'explore-codebase'" in result["error"]
        assert "matches" in result
        assert len(result["matches"]) == 2
        # Both paths surfaced
        assert any("foundations/runtime" in p for p in result["matches"])
        assert any("external" in p for p in result["matches"])
        assert "hint" in result

    def test_top_level_local_collides_with_external(self, tmp_path):
        """Top-level local + top-level external with the same name also
        refuses — same-name shadowing is ambiguous regardless of nesting."""
        local_dir = tmp_path / "local"
        external_dir = tmp_path / "external"
        local_dir.mkdir()
        external_dir.mkdir()

        _make_skill(local_dir, "shared-name", body="LOCAL VERSION")
        _make_skill(external_dir, "shared-name", body="EXTERNAL VERSION")

        p1, p2 = self._patch_dirs(local_dir, [external_dir])
        with p1, p2:
            raw = skill_view("shared-name")

        result = json.loads(raw)
        assert result["success"] is False
        assert "Ambiguous" in result["error"]
        assert len(result["matches"]) == 2

    def test_collision_resolvable_via_categorized_path(self, tmp_path):
        """User can recover from a collision by passing the full
        categorized path — the bare name is ambiguous, the path is not."""
        local_dir = tmp_path / "local"
        external_dir = tmp_path / "external"
        local_dir.mkdir()
        external_dir.mkdir()

        _make_skill(
            local_dir,
            "explore-codebase",
            category="foundations/runtime",
            body="LOCAL VERSION",
        )
        _make_skill(external_dir, "explore-codebase", body="EXTERNAL VERSION")

        p1, p2 = self._patch_dirs(local_dir, [external_dir])
        with p1, p2:
            raw = skill_view("foundations/runtime/explore-codebase")

        result = json.loads(raw)
        assert result["success"] is True
        assert "LOCAL VERSION" in result["content"]

    def test_support_markdown_does_not_collide_with_real_skill(self, tmp_path):
        """Supporting reference docs named <skill>.md are not skills.

        A real-world regression had creative/sketch/SKILL.md become
        unloadable because another skill carried
        references/styles/sketch.md. Support files are loaded via
        skill_view(skill, file_path=...), not as bare skill names.
        """
        local_dir = tmp_path / "local"
        external_dir = tmp_path / "external"
        local_dir.mkdir()
        external_dir.mkdir()

        _make_skill(local_dir, "article-illustrator", category="creative")
        support_file = (
            local_dir
            / "creative"
            / "article-illustrator"
            / "references"
            / "styles"
            / "sketch.md"
        )
        support_file.parent.mkdir(parents=True, exist_ok=True)
        support_file.write_text("# Sketch style support doc\n")
        _make_skill(local_dir, "sketch", category="creative", body="REAL SKETCH SKILL")

        p1, p2 = self._patch_dirs(local_dir, [external_dir])
        with p1, p2:
            raw = skill_view("sketch")

        result = json.loads(raw)
        assert result["success"] is True
        assert result["path"] == "creative/sketch/SKILL.md"
        assert "REAL SKETCH SKILL" in result["content"]

    def test_reference_package_skill_md_is_not_active_skill(self, tmp_path):
        """Curator-preserved package SKILL.md files under references stay data.

        Umbrella consolidations may preserve an old skill as
        references/old-skill-package/SKILL.md. That package must not appear in
        skills_list/system prompts and must not resolve as skill_view("old-skill").
        The package can still be opened explicitly through the umbrella's
        file_path progressive-disclosure channel.
        """
        local_dir = tmp_path / "local"
        external_dir = tmp_path / "external"
        local_dir.mkdir()
        external_dir.mkdir()

        _make_skill(local_dir, "umbrella", category="creative", body="UMBRELLA")
        package = (
            local_dir
            / "creative"
            / "umbrella"
            / "references"
            / "old-skill-package"
        )
        package.mkdir(parents=True, exist_ok=True)
        (package / "SKILL.md").write_text(
            "---\nname: old-skill\ndescription: Preserved old skill.\n---\n\nOLD BODY\n"
        )

        p1, p2 = self._patch_dirs(local_dir, [external_dir])
        with p1, p2:
            names = {skill["name"] for skill in _find_all_skills()}
            old_raw = skill_view("old-skill")
            direct_package_raw = skill_view("creative/umbrella/references/old-skill-package")
            package_raw = skill_view(
                "umbrella", file_path="references/old-skill-package/SKILL.md"
            )

        assert "umbrella" in names
        assert "old-skill" not in names
        old_result = json.loads(old_raw)
        assert old_result["success"] is False
        assert "not found" in old_result["error"]
        direct_package_result = json.loads(direct_package_raw)
        assert direct_package_result["success"] is False
        assert "not found" in direct_package_result["error"]
        package_result = json.loads(package_raw)
        assert package_result["success"] is True
        assert "OLD BODY" in package_result["content"]

    def test_external_skill_resolves_when_no_collision(self, tmp_path):
        """External-only skills still resolve normally when there's no
        local skill of the same name."""
        local_dir = tmp_path / "local"
        external_dir = tmp_path / "external"
        local_dir.mkdir()
        external_dir.mkdir()

        _make_skill(external_dir, "external-only", body="EXTERNAL BODY")

        p1, p2 = self._patch_dirs(local_dir, [external_dir])
        with p1, p2:
            raw = skill_view("external-only")

        result = json.loads(raw)
        assert result["success"] is True
        assert "EXTERNAL BODY" in result["content"]

    def test_two_externals_same_name_also_refuse(self, tmp_path):
        """Collision detection is symmetric — two external dirs with
        same-name skills also trigger the refusal."""
        local_dir = tmp_path / "local"
        ext_a = tmp_path / "ext_a"
        ext_b = tmp_path / "ext_b"
        local_dir.mkdir()
        ext_a.mkdir()
        ext_b.mkdir()

        _make_skill(ext_a, "pr", body="EXT_A VERSION")
        _make_skill(ext_b, "pr", body="EXT_B VERSION")

        p1, p2 = self._patch_dirs(local_dir, [ext_a, ext_b])
        with p1, p2:
            raw = skill_view("pr")

        result = json.loads(raw)
        assert result["success"] is False
        assert "Ambiguous" in result["error"]
        assert len(result["matches"]) == 2

    def test_local_only_skill_loads_normally(self, tmp_path):
        """Sanity: a single local skill (no external collision) loads
        without any error."""
        local_dir = tmp_path / "local"
        external_dir = tmp_path / "external"
        local_dir.mkdir()
        external_dir.mkdir()

        _make_skill(
            local_dir,
            "my-skill",
            category="foundations/runtime",
            body="LOCAL BODY",
        )

        p1, p2 = self._patch_dirs(local_dir, [external_dir])
        with p1, p2:
            raw = skill_view("my-skill")

        result = json.loads(raw)
        assert result["success"] is True
        assert "LOCAL BODY" in result["content"]
