"""Fresh-install reproducibility for the security profile.

The security profile template ships skills.external_dirs pointing at the vendored
packs via a ``<REPO>`` placeholder. scripts/install_profiles.sh must substitute the
real repo root so a fresh install actually resolves the packs (a literal
``<REPO>/vendor/...`` would silently load 0 skills). These tests run the real
installer into a temp dir and assert the result is functional and gated.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

INSTALLER = REPO / "scripts" / "install_profiles.sh"
TEMPLATE = REPO / "profile_templates" / "security" / "config.yaml"


def _install(tmp_path: Path) -> Path:
    subprocess.run(
        ["sh", str(INSTALLER), str(tmp_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    return tmp_path / "security" / "config.yaml"


def test_template_has_unresolved_placeholder():
    """The committed template MUST carry the placeholder (the installer resolves it)."""
    assert "<REPO>" in TEMPLATE.read_text(encoding="utf-8")


def test_install_resolves_repo_placeholder(tmp_path):
    cfg_path = _install(tmp_path)
    assert cfg_path.exists(), "installer did not create security/config.yaml"
    text = cfg_path.read_text(encoding="utf-8")
    assert "<REPO>" not in text, "installer left an unresolved <REPO> placeholder"


def test_installed_external_dirs_resolve_to_packs(tmp_path):
    cfg_path = _install(tmp_path)
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    ext = cfg.get("skills", {}).get("external_dirs", [])
    assert len(ext) == 2, f"expected 2 external_dirs, got {ext}"
    for d in ext:
        p = Path(d)
        assert p.is_dir(), f"external_dir does not exist: {d}"
        skills = list(p.rglob("SKILL.md"))
        assert skills, f"external_dir resolves to a dir with no SKILL.md: {d}"


def test_installed_profile_is_gated(tmp_path):
    """The fresh install must carry the offensive-tool approvals gate (SOUL promise)."""
    cfg_path = _install(tmp_path)
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert cfg.get("approvals", {}).get("mode") == "smart"
    assert cfg.get("delegation", {}).get("subagent_unrestricted_tools") is False
    ask = cfg.get("permissions", {}).get("ask", [])
    # representative offensive binaries must be gated
    joined = " ".join(ask)
    for tool in ("nmap", "sqlmap", "frida", "metasploit"):
        assert tool in joined, f"offensive tool {tool} not in permissions.ask gate"


def test_installed_profile_loads_packs_via_loader(tmp_path):
    """End-to-end: with the installed profile as HERMES_HOME, the real loader
    surfaces the 871 vendored skills (817 cyber + 54 reverse)."""
    _install(tmp_path)
    prof_home = tmp_path / "security"
    code = (
        "import sys; sys.path.insert(0, %r);"
        "from tools.skills_tool import _find_all_skills;"
        "s=_find_all_skills(skip_disabled=True);"
        "import collections;"
        "c=collections.Counter((x.get('category') or '_') for x in s);"
        "print(c.get('cybersecurity',0), c.get('reverse-engineering',0))"
    ) % str(REPO)
    env = {"HERMES_HOME": str(prof_home)}
    import os

    full_env = dict(os.environ)
    full_env.update(env)
    out = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        env=full_env,
    )
    assert out.returncode == 0, f"loader run failed: {out.stderr}"
    cyber, reverse = out.stdout.split()
    assert int(cyber) == 817, f"expected 817 cyber, got {cyber}"
    assert int(reverse) == 54, f"expected 54 reverse, got {reverse}"
