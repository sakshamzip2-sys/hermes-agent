"""Regression: the security skill membrane (817 cybersecurity skills) must load
on the ``/v1/chat/completions`` ``oc_agent_id=security`` path.

Root cause (root-caused on the live VM): that path scopes the turn to an
agent-profile dir and relies on ``_seed_agent_profile_skill_config`` to copy the
profile's skill scope into ``agent-profiles/<slug>/config.yaml``, which
``agent.skill_utils._active_profile_config`` then reads via the per-turn
``HERMES_SESSION_PROFILE_DIR``.

Two defects broke that chain:

1. The agent-profile dir was derived from ``get_hermes_home()``. For a
   membrane-bound profile (``security``) the outer ``_profile_runtime_scope``
   has already repointed ``get_hermes_home()`` to ``<root>/profiles/security``,
   so the dir nested to ``<root>/profiles/security/agent-profiles/security`` --
   which has no ``config.yaml`` -> scope ``None`` -> default-off -> the cyber
   pack never surfaced. The fix anchors that derivation (both the memory db in
   ``_get_agent_profile_db`` and the skill scope in ``_run_agent_impl``) to
   ``get_default_hermes_root()``, which ignores the home override, so both land
   on the top-level ``<root>/agent-profiles/security``.

2. ``_seed_agent_profile_skill_config`` read ONLY the bundled template via
   ``Path(__file__).parents[2]`` (absent on a packaged install -> silent no-op)
   and left the ``<REPO>`` placeholder unsubstituted (``external_dirs`` pointed
   at a nonexistent path). The fix prefers the LIVE runtime membrane at
   ``<root>/profiles/<slug>/config.yaml`` (absolute ``external_dirs``) and
   substitutes ``<REPO>`` when it falls back to the template.

PR #29 shipped the profile-scope wrapper but its test only checked the
allow-list gate (``_maybe_profile_home``); it never verified the membrane
config actually seeds and resolves. ``test_security_membrane_resolves_via_seed``
closes that gap.
"""

import types
from pathlib import Path

import yaml

import agent.skill_utils as skill_utils
from gateway.platforms.api_server import APIServerAdapter


def _call_seed(slug: str, profile_dir: Path) -> None:
    """Invoke the seed method unbound (it does not use ``self``)."""
    dummy = types.SimpleNamespace()
    APIServerAdapter._seed_agent_profile_skill_config(dummy, slug, profile_dir)


def _write_live_profile(home: Path, slug: str, allow, vendor: Path) -> None:
    """Write a live runtime profile membrane the way ``hermes profile create``
    does: an absolute ``external_dirs`` plus an allow scope. No agent-profiles
    config yet."""
    live = home / "profiles" / slug
    live.mkdir(parents=True)
    vendor.mkdir(parents=True, exist_ok=True)
    (live / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "skills": {
                    "external_dirs": [str(vendor)],
                    "allow": list(allow),
                    "bundles": ["core"],
                }
            }
        ),
        encoding="utf-8",
    )


def test_seed_prefers_live_profile_membrane(tmp_path, monkeypatch):
    """FIX 2: the seed prefers the live profile membrane and never emits the
    unsubstituted ``<REPO>`` placeholder.

    Fails on the old template-only seed: that seed reads the bundled
    ``profile_templates/security/config.yaml`` (whose ``external_dirs`` carry the
    literal ``<REPO>``), so the placeholder leaks into the written config.
    """
    home = tmp_path / "hermes-home"
    home.mkdir()
    vendor = home / "vendor" / "anthropic-cybersecurity-skills"
    _write_live_profile(home, "security", ["cybersecurity"], vendor)

    monkeypatch.setattr(
        "hermes_constants.get_default_hermes_root", lambda: home
    )

    profile_dir = home / "agent-profiles" / "security"
    profile_dir.mkdir(parents=True)

    _call_seed("security", profile_dir)

    dest = profile_dir / "config.yaml"
    assert dest.exists(), "seed must create agent-profiles/security/config.yaml"

    written = yaml.safe_load(dest.read_text(encoding="utf-8")) or {}
    skills = written.get("skills") or {}

    # Scope must carry the cybersecurity allow-token (without it the membrane
    # surfaces no cyber skills).
    assert "cybersecurity" in (skills.get("allow") or []), skills

    # external_dirs must be a real absolute path, never the unsubstituted
    # placeholder that the old template-only seed produced.
    ext = skills.get("external_dirs") or []
    assert ext, "external_dirs must be seeded (the 817-skill dir)"
    joined = " ".join(str(e) for e in ext)
    assert "<REPO>" not in joined, f"placeholder left unsubstituted: {ext}"
    assert str(vendor) in joined, f"live-profile absolute path must win: {ext}"


def test_seed_is_idempotent(tmp_path, monkeypatch):
    """The seed never overwrites an existing agent-profile config."""
    home = tmp_path / "hermes-home"
    home.mkdir()
    vendor = home / "vendor" / "anthropic-cybersecurity-skills"
    _write_live_profile(home, "security", ["cybersecurity"], vendor)
    monkeypatch.setattr(
        "hermes_constants.get_default_hermes_root", lambda: home
    )

    profile_dir = home / "agent-profiles" / "security"
    profile_dir.mkdir(parents=True)
    dest = profile_dir / "config.yaml"
    dest.write_text("skills:\n  allow: [preexisting]\n", encoding="utf-8")

    _call_seed("security", profile_dir)

    written = yaml.safe_load(dest.read_text(encoding="utf-8")) or {}
    assert written["skills"]["allow"] == ["preexisting"], written


def test_security_membrane_resolves_via_seed(tmp_path, monkeypatch):
    """Gap PR #29's test missed: the membrane must actually LOAD.

    Simulate the chat-path derivation after the fix -- agent-profile dir anchored
    to ``get_default_hermes_root()`` (top-level ``<root>/agent-profiles/security``,
    NOT nested under the home override) -- run the seed, point
    ``HERMES_SESSION_PROFILE_DIR`` at that same dir, and assert
    ``resolve_profile_skill_scope()`` resolves a scope containing
    ``cybersecurity`` whose membrane (``external_dirs``) is a real absolute path.

    Fails on the old code: the old seed copies the bundled template, so the
    seeded ``external_dirs`` still carry the unsubstituted ``<REPO>`` placeholder
    and the 817 skill files are never discoverable (the membrane does not load).
    """
    home = tmp_path / "hermes-home"
    home.mkdir()
    vendor = home / "vendor" / "anthropic-cybersecurity-skills"
    # Live runtime membrane: absolute external_dirs + allow:[cybersecurity].
    # NO agent-profiles config -> the seed must create it.
    _write_live_profile(home, "security", ["cybersecurity"], vendor)

    monkeypatch.setattr(
        "hermes_constants.get_default_hermes_root", lambda: home
    )

    # Chat-path derivation (post-fix): top-level agent-profiles dir, anchored to
    # get_default_hermes_root() so it ignores the per-turn home override.
    from hermes_constants import get_default_hermes_root

    profile_dir = get_default_hermes_root() / "agent-profiles" / "security"
    profile_dir.mkdir(parents=True)
    assert not (profile_dir / "config.yaml").exists()

    # Seed (as _get_agent_profile_db does on first DB open).
    _call_seed("security", profile_dir)

    # Scope reads HERMES_SESSION_PROFILE_DIR/config.yaml directly.
    monkeypatch.setenv("HERMES_SESSION_PROFILE_DIR", str(profile_dir))

    scope = skill_utils.resolve_profile_skill_scope()
    assert scope is not None, "membrane did not load (scope is None -> default-off)"
    assert "cybersecurity" in scope, scope

    # The membrane (external_dirs) must resolve to a real absolute path, not the
    # unsubstituted placeholder -- otherwise the 817 skill files never surface.
    written = yaml.safe_load(
        (profile_dir / "config.yaml").read_text(encoding="utf-8")
    ) or {}
    ext = (written.get("skills") or {}).get("external_dirs") or []
    joined = " ".join(str(e) for e in ext)
    assert "<REPO>" not in joined, f"placeholder left unsubstituted: {ext}"
    assert str(vendor) in joined, f"membrane external_dirs must be absolute: {ext}"


def test_get_disabled_skill_names_includes_godmode(tmp_path, monkeypatch):
    """SEC-1 regression guard: the offensive ``godmode`` jailbreak skill stays
    out of a profile via ``skills.disabled``.

    Invariant guard -- this passes before AND after the membrane fix; its job is
    to catch a future regression that lets the disabled-skill gate silently drop
    ``godmode`` back into scope.
    """
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_PLATFORM", raising=False)
    (tmp_path / "config.yaml").write_text(
        "skills:\n  disabled:\n    - godmode\n", encoding="utf-8"
    )
    # Drop the mtime/size-keyed raw-config cache so the fresh file is read.
    skill_utils._raw_config_cache_clear()

    disabled = skill_utils.get_disabled_skill_names()
    assert "godmode" in disabled, disabled
