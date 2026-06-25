"""Verify the Marketing profile: real ported social kit, gated connectors, boundary.

The marketing profile ports a multi-platform social kit (X/Twitter, Instagram,
LinkedIn read/post/engage/analytics). It must: carry the real adapted skills,
scope them via config, keep the AI-drafts-humans-sign-off boundary in SOUL.md,
gate the social-platform connectors in CONNECTORS.md, and attribute the upstream
source. Real file IO, no mocks. These tests encode the contract the profile must
satisfy; some will fail until the membrane files are written.
"""

from __future__ import annotations

from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
MARKETING = REPO / "profile_templates" / "marketing"

# A social-platform connector the CONNECTORS.md must reference (any one of these).
SOCIAL_PLATFORMS = ["X", "Twitter", "Instagram", "LinkedIn", "Unipile", "Buffer", "Meta"]


def test_marketing_profile_files_exist():
    assert (MARKETING / "SOUL.md").exists()
    assert (MARKETING / "config.yaml").exists()
    assert (MARKETING / "CONNECTORS.md").exists()
    assert (MARKETING / "skills" / "ATTRIBUTION.md").exists()


def test_marketing_has_real_ported_skill_kit():
    skill_files = list((MARKETING / "skills").glob("*/SKILL.md"))
    # The ported social kit (X read/post/engage/analytics/threads, IG read/post/
    # engage/analytics/growth, LinkedIn read/post, cross-platform, ...).
    assert len(skill_files) >= 14, f"only {len(skill_files)} skills ported"


def test_marketing_config_scopes_the_marketing_kit():
    cfg = yaml.safe_load((MARKETING / "config.yaml").read_text(encoding="utf-8"))
    skills = cfg.get("skills") or {}
    allow = skills.get("allow") or []
    bundles = skills.get("bundles") or []
    assert "marketing" in allow, f"skills.allow missing 'marketing': {allow}"
    assert "core" in bundles, f"skills.bundles missing 'core': {bundles}"


def test_marketing_soul_keeps_signoff_boundary():
    soul = (MARKETING / "SOUL.md").read_text(encoding="utf-8").lower()
    # AI drafts, humans sign off / approve before anything is published.
    assert "drafts" in soul, "SOUL.md must state the agent only DRAFTS"
    assert "sign off" in soul, "SOUL.md must state humans SIGN OFF"
    assert "approval" in soul, "SOUL.md must require human APPROVAL"


def test_connectors_doc_gates_social_platform_connector():
    text = (MARKETING / "CONNECTORS.md").read_text(encoding="utf-8")
    assert "gated" in text.lower(), "CONNECTORS.md must mark connectors as gated"
    assert any(p in text for p in SOCIAL_PLATFORMS), (
        f"CONNECTORS.md must mention a social platform connector (one of {SOCIAL_PLATFORMS})"
    )


def test_attribution_names_source():
    attr = (MARKETING / "skills" / "ATTRIBUTION.md").read_text(encoding="utf-8")
    assert "Maya" in attr or "OpenComputer" in attr, (
        "ATTRIBUTION.md must name the source (Maya / OpenComputer)"
    )
