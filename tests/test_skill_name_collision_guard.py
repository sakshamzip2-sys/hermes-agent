"""Regression guard for the `opencomputer-agent` 3-way skill collision (2026-07-23).

Root cause that broke `skill_view`/`delegate_task` on the engineering profile on the
production VM: three bundled/seeded skill dirs — `autonomous-ai-agents/hermes-agent`,
`autonomous-ai-agents/opencomputer-agent`, and top-level `hermes-agent` — all
canonicalize to the same name because of the rebrand alias
`{"hermes-agent": "opencomputer-agent"}` in ``agent.skill_utils``. The resolver then
refuses ("Ambiguous skill name … Refusing to guess"). The repo itself must never
bundle a set of skills that collide under ``canonical_skill_name``; the live-VM copies
were stale pre-rebrand artifacts the installer never pruned.

This test locks the repo side closed: no two bundled skills may share a canonical
name, and in particular no bundled dir may carry the aliased legacy `hermes-agent`
name (which would collide onto `opencomputer-agent`).
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.skill_utils import canonical_skill_name

_REPO = Path(__file__).resolve().parents[1]
_SKILLS = _REPO / "skills"


def _frontmatter_name(skill_md: Path) -> str | None:
    try:
        text = skill_md.read_text(encoding="utf-8")
    except Exception:
        return None
    if not text.startswith("---"):
        return None
    # cheap frontmatter scan: first `name:` before the closing fence
    for line in text.splitlines()[1:]:
        if line.strip() == "---":
            break
        if line.startswith("name:"):
            return line.split(":", 1)[1].strip().strip('"').strip("'")
    return None


def _bundled_skill_mds():
    if not _SKILLS.is_dir():
        return []
    return sorted(_SKILLS.rglob("SKILL.md"))


def test_no_two_bundled_skills_canonicalize_to_the_same_name():
    """Every bundled skill must have a unique canonical name (frontmatter name, or
    the dir name when no frontmatter name), so the resolver never has to guess."""
    by_canonical: dict[str, list[str]] = {}
    for smd in _bundled_skill_mds():
        raw = _frontmatter_name(smd) or smd.parent.name
        canon = canonical_skill_name(raw)
        by_canonical.setdefault(canon, []).append(
            str(smd.relative_to(_REPO))
        )
    collisions = {k: v for k, v in by_canonical.items() if len(v) > 1}
    assert not collisions, (
        "bundled skills collide under canonical_skill_name "
        f"(would break skill_view/delegate_task): {collisions}"
    )


def test_no_bundled_dir_uses_the_aliased_legacy_hermes_agent_name():
    """The rebrand alias maps `hermes-agent` onto `opencomputer-agent`; a bundled
    skill literally named `hermes-agent` (dir or frontmatter) would therefore always
    collide with the canonical `opencomputer-agent`. Forbid it at the repo level."""
    offenders = []
    for smd in _bundled_skill_mds():
        if smd.parent.name == "hermes-agent" or _frontmatter_name(smd) == "hermes-agent":
            offenders.append(str(smd.relative_to(_REPO)))
    assert not offenders, (
        "bundled skill uses the aliased legacy name 'hermes-agent' "
        f"(collides onto 'opencomputer-agent'): {offenders}"
    )
