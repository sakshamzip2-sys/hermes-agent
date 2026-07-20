"""Per-profile skill curation (Workstream C).

A profile curates its own skill set in its config.yaml, exactly like it owns its
SOUL.md and memory. These tests prove the real mechanism end to end against the
actual enumeration path:

  * the pure resolver/match functions in agent/skill_utils
  * the bundle loader against the shipped skill_bundles/coding.yml
  * build_skills_system_prompt() in an ISOLATED HERMES_HOME: a scoped profile
    surfaces ONLY its scope, and an unscoped profile (default-off) surfaces all.

No mocks for the integration test: real loader, real file IO, isolated home.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

from agent.skill_utils import (  # noqa: E402
    load_skill_bundle,
    resolve_profile_skill_scope,
    skill_in_profile_scope,
)


# --------------------------------------------------------------------------- #
# skill_in_profile_scope — the matcher
# --------------------------------------------------------------------------- #

def test_no_scope_allows_all():
    # None scope = default-off = surface everything (backward compatible).
    assert skill_in_profile_scope(None, "finance", "anything") is True
    assert skill_in_profile_scope(frozenset(), "finance", "anything") is True


def test_scope_matches_category():
    scope = frozenset({"software-development"})
    assert skill_in_profile_scope(scope, "software-development", "tdd") is True
    assert skill_in_profile_scope(scope, "finance", "dcf-model") is False


def test_scope_matches_skill_name_or_dir():
    scope = frozenset({"verification-before-completion"})
    # category is out of scope, but the skill name is explicitly allowed.
    assert skill_in_profile_scope(
        scope, "research", "verification-before-completion"
    ) is True
    # also matches when passed as the directory-name arg.
    assert skill_in_profile_scope(scope, "research", None, "verification-before-completion") is True


# --------------------------------------------------------------------------- #
# resolve_profile_skill_scope — default-off + config parsing
# --------------------------------------------------------------------------- #

def test_resolve_default_off_no_skills_block():
    assert resolve_profile_skill_scope({}) is None


def test_resolve_default_off_skills_block_without_scope():
    # An existing skills block (external_dirs etc.) but no allow/bundles ⇒ None.
    assert resolve_profile_skill_scope({"skills": {"external_dirs": [], "template_vars": True}}) is None


def test_resolve_from_allow_list():
    scope = resolve_profile_skill_scope({"skills": {"allow": ["software-development", "github"]}})
    # The declared tokens, plus the always-available universal composer that every
    # scoped profile inherits (compose-skills) — see _ALWAYS_IN_SCOPE.
    assert scope == frozenset({"software-development", "github", "compose-skills"})


def test_resolve_allow_accepts_scalar():
    scope = resolve_profile_skill_scope({"skills": {"allow": "github"}})
    assert scope == frozenset({"github", "compose-skills"})


def test_resolve_canonicalizes_legacy_skill_alias():
    scope = resolve_profile_skill_scope(
        {"skills": {"allow": ["hermes-agent"]}}
    )
    assert scope == frozenset({"opencomputer-agent", "compose-skills"})
    assert skill_in_profile_scope(scope, "opencomputer-agent") is True
    assert skill_in_profile_scope(
        frozenset({"hermes-agent"}), "opencomputer-agent"
    ) is True


def test_resolve_always_includes_universal_composer():
    # Future-proofing invariant: any scoped profile inherits compose-skills even
    # when it never lists it, so the meta-skill stays present in every agent.
    scope = resolve_profile_skill_scope({"skills": {"allow": ["finance"]}})
    assert scope is not None and "compose-skills" in scope
    # Unscoped profiles return None (see-all), so the composer is reachable anyway.
    assert resolve_profile_skill_scope({}) is None


def test_resolve_from_bundle_uses_shipped_coding_bundle():
    scope = resolve_profile_skill_scope({"skills": {"bundles": ["coding"]}})
    assert scope is not None
    # Tokens drawn from the shipped skill_bundles/coding.yml.
    assert "software-development" in scope
    assert "github" in scope
    assert "verification-before-completion" in scope
    assert "swe-full-cycle" in scope
    # A non-coding category must NOT be in the coding scope.
    assert "finance" not in scope
    assert "legal" not in scope


def test_resolve_union_of_allow_and_bundles():
    scope = resolve_profile_skill_scope({"skills": {"bundles": ["coding"], "allow": ["research"]}})
    assert "research" in scope
    assert "software-development" in scope


# --------------------------------------------------------------------------- #
# load_skill_bundle — IO + sanitization
# --------------------------------------------------------------------------- #

def test_load_shipped_coding_bundle():
    bundle = load_skill_bundle("coding")
    assert bundle.get("name") == "coding"
    assert "software-development" in (bundle.get("categories") or [])


def test_load_missing_bundle_is_empty():
    assert load_skill_bundle("definitely-not-a-real-bundle-xyz") == {}


def test_load_bundle_rejects_path_traversal():
    assert load_skill_bundle("../etc/passwd") == {}
    assert load_skill_bundle("a/b") == {}
    assert load_skill_bundle("") == {}


# --------------------------------------------------------------------------- #
# Integration: build_skills_system_prompt in an isolated HERMES_HOME
# --------------------------------------------------------------------------- #

def _make_skill(home: Path, category: str, name: str) -> None:
    d = home / "skills" / category / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(
        textwrap.dedent(
            f"""\
            ---
            name: {name}
            description: A {category} skill named {name} for scope testing.
            ---
            # {name}

            Body for {name}.
            """
        ),
        encoding="utf-8",
    )


def _prompt_in_home(home: Path) -> str:
    code = (
        "from agent.prompt_builder import build_skills_system_prompt;"
        "print(build_skills_system_prompt() or '')"
    )
    env = {**os.environ, "HERMES_HOME": str(home)}
    r = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO), env=env, capture_output=True, text=True,
    )
    assert r.returncode == 0, f"stderr={r.stderr[-1200:]!r}"
    return r.stdout


def test_scoped_profile_surfaces_only_its_skills(tmp_path):
    home = tmp_path / "scoped"
    home.mkdir()
    _make_skill(home, "software-development", "swe-alpha")
    _make_skill(home, "finance", "fin-beta")
    (home / "config.yaml").write_text(
        "skills:\n  allow:\n    - software-development\n", encoding="utf-8"
    )
    out = _prompt_in_home(home)
    assert "swe-alpha" in out, f"scoped coding skill missing from index:\n{out}"
    assert "fin-beta" not in out, f"out-of-scope finance skill leaked into index:\n{out}"


def test_unscoped_profile_surfaces_all_skills(tmp_path):
    home = tmp_path / "unscoped"
    home.mkdir()
    _make_skill(home, "software-development", "swe-gamma")
    _make_skill(home, "finance", "fin-delta")
    # No config.yaml / no skills scope ⇒ default-off ⇒ everything surfaces.
    out = _prompt_in_home(home)
    assert "swe-gamma" in out, f"coding skill missing under default-off:\n{out}"
    assert "fin-delta" in out, f"finance skill missing under default-off:\n{out}"


# --------------------------------------------------------------------------- #
# Gateway path: scope resolved from the per-turn session profile dir
# --------------------------------------------------------------------------- #

def test_resolve_scope_from_session_profile_dir(tmp_path):
    """Gateway path: when HERMES_SESSION_PROFILE_DIR is set for the turn, scope
    comes from THAT profile's config.yaml (read directly), not load_config()."""
    from gateway.session_context import set_session_profile_dir, clear_session_vars

    pdir = tmp_path / "agent-profiles" / "coder"
    pdir.mkdir(parents=True)
    (pdir / "config.yaml").write_text(
        "skills:\n  bundles:\n    - coding\n", encoding="utf-8"
    )
    set_session_profile_dir(str(pdir))
    try:
        scope = resolve_profile_skill_scope()
        assert scope is not None
        assert "software-development" in scope  # from the coding bundle
        assert "finance" not in scope
    finally:
        clear_session_vars([])


def test_resolve_scope_session_profile_dir_no_config_is_default_off(tmp_path):
    """A per-turn profile dir with no config.yaml ⇒ no scope (default-off)."""
    from gateway.session_context import set_session_profile_dir, clear_session_vars

    pdir = tmp_path / "agent-profiles" / "unscoped"
    pdir.mkdir(parents=True)
    set_session_profile_dir(str(pdir))
    try:
        assert resolve_profile_skill_scope() is None
    finally:
        clear_session_vars([])


def test_gateway_override_empty_profile_skills_uses_canonical_scoped(tmp_path):
    """The real gateway condition: a gallery agent runs under a home override to
    agent-profiles/<slug>/ whose skills/ is empty. A scoped profile must still
    surface its scoped subset of the CANONICAL bundled skills (the canonical
    fallback in build_skills_system_prompt), and hide out-of-scope skills.
    """
    main = tmp_path / "main"
    _make_skill(main, "software-development", "swe-canon")
    _make_skill(main, "finance", "fin-canon")
    prof = tmp_path / "agent-profiles" / "coder"
    prof.mkdir(parents=True)  # NOTE: no skills/ dir — empty, like a real gallery profile
    (prof / "config.yaml").write_text(
        "skills:\n  allow:\n    - software-development\n", encoding="utf-8"
    )
    code = (
        "from hermes_constants import set_hermes_home_override;"
        "from gateway.session_context import set_session_profile_dir;"
        "from agent.prompt_builder import build_skills_system_prompt;"
        f"set_hermes_home_override({str(prof)!r});"
        f"set_session_profile_dir({str(prof)!r});"
        "print(build_skills_system_prompt() or '')"
    )
    env = {**os.environ, "HERMES_HOME": str(main)}
    r = subprocess.run(
        [sys.executable, "-c", code], cwd=str(REPO), env=env, capture_output=True, text=True
    )
    assert r.returncode == 0, f"stderr={r.stderr[-1200:]!r}"
    assert "swe-canon" in r.stdout, f"scoped canonical coding skill missing:\n{r.stdout}"
    assert "fin-canon" not in r.stdout, f"out-of-scope finance skill leaked:\n{r.stdout}"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
