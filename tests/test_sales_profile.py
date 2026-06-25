"""Verify the Sales profile: real ported sales kit, gated paid connectors, boundary.

The sales profile ports a LinkedIn/outreach + voice sales kit (Unipile-driven
messaging, Bolna voice). It must: carry the real adapted skills, scope them via
config, keep the AI-drafts-humans-sign-off boundary in SOUL.md, gate the paid
connectors (Unipile, Bolna) in CONNECTORS.md, attribute the upstream source, and
leak NO live secrets. Real file IO, no mocks. These tests encode the contract the
profile must satisfy; some will fail until the membrane files are written.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
SALES = REPO / "profile_templates" / "sales"

# A leaked Bolna API key looks like bn- followed by a long hex run.
BOLNA_KEY_RE = re.compile(r"bn-[0-9a-f]{20,}")
# A populated BOLNA_API_KEY: <value> assignment with a real literal value.
# Empty values ("", '', none/null) and env-var / template placeholders
# (${...}, <...>, $VAR, "your-key-here") are NOT leaked literals.
BOLNA_ASSIGN_RE = re.compile(r"BOLNA_API_KEY:\s*(\S+)")
_PLACEHOLDER_VALUES = {'""', "''", "none", "null", "~", "<your_key>", "<key>"}


def _is_leaked_assignment(value: str) -> bool:
    v = value.strip().strip("\"'")
    if not v:
        return False
    low = v.lower()
    if low in _PLACEHOLDER_VALUES or v in _PLACEHOLDER_VALUES:
        return False
    # Env-var indirection or an obvious placeholder, not a real committed key.
    if v.startswith("$") or v.startswith("{{") or ("<" in v and ">" in v):
        return False
    if "your" in low or "placeholder" in low or "example" in low or "xxx" in low:
        return False
    return True


def test_sales_profile_files_exist():
    assert (SALES / "SOUL.md").exists()
    assert (SALES / "config.yaml").exists()
    assert (SALES / "CONNECTORS.md").exists()
    assert (SALES / "skills" / "ATTRIBUTION.md").exists()


def test_sales_has_real_ported_skill_kit():
    skill_files = list((SALES / "skills").glob("*/SKILL.md"))
    # The ported sales kit (LinkedIn read/post/engage, outreach automation,
    # Unipile reference, voice mode, Bolna agent, himalaya, ...).
    assert len(skill_files) >= 10, f"only {len(skill_files)} skills ported"


def test_sales_config_scopes_the_sales_kit():
    cfg = yaml.safe_load((SALES / "config.yaml").read_text(encoding="utf-8"))
    skills = cfg.get("skills") or {}
    allow = skills.get("allow") or []
    bundles = skills.get("bundles") or []
    assert "sales" in allow, f"skills.allow missing 'sales': {allow}"
    assert "core" in bundles, f"skills.bundles missing 'core': {bundles}"


def test_sales_soul_keeps_signoff_boundary():
    soul = (SALES / "SOUL.md").read_text(encoding="utf-8").lower()
    # AI drafts, humans sign off / approve before anything goes out.
    assert "drafts" in soul, "SOUL.md must state the agent only DRAFTS"
    assert "sign off" in soul, "SOUL.md must state humans SIGN OFF"
    assert "approval" in soul, "SOUL.md must require human APPROVAL"


def test_connectors_doc_gates_paid_outreach_connectors():
    text = (SALES / "CONNECTORS.md").read_text(encoding="utf-8")
    # Unipile (LinkedIn/email messaging) and Bolna (voice) are the paid connectors.
    assert "Unipile" in text, "CONNECTORS.md must document Unipile"
    assert "Bolna" in text, "CONNECTORS.md must document Bolna"
    assert "gated" in text.lower(), "CONNECTORS.md must mark connectors as gated"


def test_attribution_names_source():
    attr = (SALES / "skills" / "ATTRIBUTION.md").read_text(encoding="utf-8")
    assert "Maya" in attr or "OpenComputer" in attr, (
        "ATTRIBUTION.md must name the source (Maya / OpenComputer)"
    )


def test_no_leaked_bolna_secret_anywhere_under_sales():
    """SECURITY: no live Bolna key may be committed anywhere under the profile."""
    offenders: list[str] = []
    for path in SALES.rglob("*"):
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue  # binary / unreadable file cannot contain a literal key
        if BOLNA_KEY_RE.search(text):
            offenders.append(f"{path}: leaked bn- key")
        for m in BOLNA_ASSIGN_RE.finditer(text):
            if _is_leaked_assignment(m.group(1)):
                offenders.append(f"{path}: populated BOLNA_API_KEY={m.group(1)!r}")
    assert not offenders, "leaked Bolna secret(s):\n" + "\n".join(offenders)
