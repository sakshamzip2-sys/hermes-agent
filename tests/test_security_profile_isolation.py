"""Isolation + delegation guarantees for the security profile.

These tests prove the production property the whole design hinges on: the offensive
cybersecurity / reverse-engineering packs are reachable ONLY from the security
profile, never from a default (unscoped) agent home. They drive the REAL loader
under different HERMES_HOME values via subprocess, mirroring how the gateway runs
a delegated agent profile.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
VENDOR = REPO / "vendor"


def _count_by_category(hermes_home: Path):
    code = (
        "import sys; sys.path.insert(0, %r);"
        "from tools.skills_tool import _find_all_skills;"
        "import collections, json;"
        "s=_find_all_skills(skip_disabled=True);"
        "c=collections.Counter((x.get('category') or '_') for x in s);"
        "print(json.dumps({'total': len(s), 'cyber': c.get('cybersecurity',0),"
        " 'reverse': c.get('reverse-engineering',0)}))"
    ) % str(REPO)
    env = dict(os.environ)
    env["HERMES_HOME"] = str(hermes_home)
    out = subprocess.run(
        [sys.executable, "-c", code], cwd=str(REPO), capture_output=True, text=True, env=env
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def _make_default_home(tmp_path: Path) -> Path:
    """A default agent home with NO external_dirs (the lean baseline)."""
    home = tmp_path / "default"
    (home / "skills").mkdir(parents=True)
    (home / "config.yaml").write_text(
        yaml.safe_dump({"skills": {"external_dirs": []}}), encoding="utf-8"
    )
    return home


def _make_security_home(tmp_path: Path) -> Path:
    """A security agent home that mounts the vendored packs (the shipping form)."""
    home = tmp_path / "security"
    (home / "skills").mkdir(parents=True)
    (home / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "skills": {
                    "external_dirs": [
                        str(VENDOR / "anthropic-cybersecurity-skills"),
                        str(VENDOR / "reverse-skill"),
                    ],
                    "bundles": ["cybersecurity", "core"],
                    "allow": ["cybersecurity", "reverse-engineering"],
                }
            }
        ),
        encoding="utf-8",
    )
    return home


def test_default_home_has_zero_cyber(tmp_path):
    res = _count_by_category(_make_default_home(tmp_path))
    assert res["cyber"] == 0, res
    assert res["reverse"] == 0, res


def test_security_home_loads_full_packs(tmp_path):
    res = _count_by_category(_make_security_home(tmp_path))
    assert res["cyber"] == 817, res
    assert res["reverse"] == 54, res


def test_global_config_stays_lean():
    """The live global config must NOT mount the vendored packs (the whole point)."""
    global_cfg = Path.home() / ".hermes" / "config.yaml"
    if not global_cfg.exists():
        return  # no live install in this environment
    cfg = yaml.safe_load(global_cfg.read_text(encoding="utf-8")) or {}
    ext = (cfg.get("skills") or {}).get("external_dirs") or []
    for d in ext:
        assert "anthropic-cybersecurity-skills" not in str(d), (
            "cyber pack leaked into GLOBAL external_dirs: " + str(d)
        )
        assert "reverse-skill" not in str(d), (
            "reverse pack leaked into GLOBAL external_dirs: " + str(d)
        )


def test_curated_security_domain_registered():
    """The router must know the security domain so it can be delegated/auto-routed."""
    sys.path.insert(0, str(REPO))
    from gateway.agent_router import _CURATED_DOMAINS

    assert "security" in _CURATED_DOMAINS
    desc = _CURATED_DOMAINS["security"].lower()
    assert "forensics" in desc or "reverse" in desc or "pentest" in desc
