"""Guard rails for the vendored cybersecurity skill packs.

OpenComputerV2 has no catalog-wide parse test: enumeration is fail-open, so a
malformed third-party SKILL.md silently rots into an empty description / a
non-enumerated skill rather than failing the build. These tests are that missing
guard, scoped to the two vendored packs surfaced via skills.external_dirs:

  * vendor/anthropic-cybersecurity-skills/cybersecurity   (817 skills, pinned v1.3.0)
  * vendor/reverse-skill/reverse-engineering              (54 skills,  pinned v2.0.0)

They are config-independent (they walk the vendored dirs directly with the real
loader primitives), so they pass regardless of whether external_dirs is wired.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from agent.skill_utils import iter_skill_index_files, parse_frontmatter  # noqa: E402

CYBER_DIR = REPO / "vendor" / "anthropic-cybersecurity-skills" / "cybersecurity"
REVERSE_DIR = REPO / "vendor" / "reverse-skill" / "reverse-engineering"

EXPECTED_CYBER = 817
EXPECTED_REVERSE = 54


def _skill_files(root: Path):
    return list(iter_skill_index_files(root, "SKILL.md"))


def _name_and_desc(skill_md: Path):
    """Resolve (name, description) exactly as _find_all_skills would."""
    content = skill_md.read_text(encoding="utf-8")[:4000]
    fm, body = parse_frontmatter(content)
    name = fm.get("name") or skill_md.parent.name
    desc = fm.get("description") or ""
    if not desc:  # body fallback, mirrors tools.skills_tool._find_all_skills
        for line in body.strip().split("\n"):
            line = line.strip()
            if line and not line.startswith("#"):
                desc = line
                break
    return str(name).strip(), str(desc).strip()


@pytest.mark.parametrize(
    "root,expected",
    [(CYBER_DIR, EXPECTED_CYBER), (REVERSE_DIR, EXPECTED_REVERSE)],
    ids=["cybersecurity", "reverse-engineering"],
)
def test_vendored_tree_present_and_counted(root, expected):
    assert root.is_dir(), f"vendored dir missing: {root}"
    files = _skill_files(root)
    assert len(files) == expected, f"{root.name}: expected {expected} SKILL.md, got {len(files)}"


@pytest.mark.parametrize(
    "root", [CYBER_DIR, REVERSE_DIR], ids=["cybersecurity", "reverse-engineering"]
)
def test_every_vendored_skill_has_name_and_description(root):
    """No silent rot: every skill resolves a non-empty name AND description."""
    bad = []
    for f in _skill_files(root):
        name, desc = _name_and_desc(f)
        if not name or not desc:
            bad.append((str(f.relative_to(REPO)), name, desc[:40]))
    assert not bad, f"{len(bad)} vendored skills with empty name/description: {bad[:10]}"


def test_no_duplicate_names_across_both_packs_and_bundled():
    """First-wins dedup silently shadows duplicate frontmatter names. Forbid it."""
    from collections import Counter

    names = []
    for root in (CYBER_DIR, REVERSE_DIR):
        for f in _skill_files(root):
            names.append(_name_and_desc(f)[0])
    # also vs the in-repo bundled skills (the always-on default source)
    for f in _skill_files(REPO / "skills"):
        names.append(_name_and_desc(f)[0])

    dups = [n for n, c in Counter(names).items() if c > 1]
    assert not dups, f"duplicate skill names (would be silently shadowed): {dups}"


@pytest.mark.parametrize(
    "root", [CYBER_DIR, REVERSE_DIR], ids=["cybersecurity", "reverse-engineering"]
)
def test_no_overlength_name_or_description(root):
    """The loader truncates name>64 / description>1024 (silent data loss). Forbid it."""
    import re as _re

    NAME_RE = _re.compile(r"^[a-z0-9][a-z0-9._-]*$")
    bad = []
    for f in _skill_files(root):
        name, desc = _name_and_desc(f)
        if len(name) > 64:
            bad.append((str(f.relative_to(REPO)), f"name {len(name)}>64"))
        if len(desc) > 1024:
            bad.append((str(f.relative_to(REPO)), f"desc {len(desc)}>1024"))
        if not NAME_RE.match(name):
            bad.append((str(f.relative_to(REPO)), f"name {name!r} fails ^[a-z0-9][a-z0-9._-]*$"))
    assert not bad, f"{len(bad)} skills exceed loader limits / bad name: {bad[:10]}"


def test_routing_target_from_spec_is_discoverable():
    """The integration spec's example skill must be present + described."""
    target = "performing-memory-forensics-with-volatility3"
    found = {
        _name_and_desc(f)[0]: _name_and_desc(f)[1] for f in _skill_files(CYBER_DIR)
    }
    assert target in found, f"{target} not discoverable in vendored cybersecurity pack"
    assert found[target], f"{target} has an empty description"
