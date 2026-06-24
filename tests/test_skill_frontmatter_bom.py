"""Regression: parse_frontmatter must tolerate a leading UTF-8 BOM.

read_text("utf-8") preserves a BOM (only utf-8-sig strips it). Before this fix,
parse_frontmatter's ``content.startswith("---")`` guard failed on a BOM-prefixed
SKILL.md and silently returned empty frontmatter, dropping the skill's curated
name/description/tags. Several vendored reverse-skill SKILL.md files ship a BOM.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from agent.skill_utils import parse_frontmatter  # noqa: E402

BOM = "﻿"


def test_bom_prefixed_frontmatter_parses():
    content = BOM + "---\nname: demo-skill\ndescription: a demo\n---\n# Body\ntext\n"
    fm, body = parse_frontmatter(content)
    assert fm.get("name") == "demo-skill"
    assert fm.get("description") == "a demo"
    assert body.lstrip().startswith("# Body")


def test_clean_frontmatter_still_parses():
    content = "---\nname: clean\ndescription: ok\n---\nbody\n"
    fm, _ = parse_frontmatter(content)
    assert fm == {"name": "clean", "description": "ok"}


def test_no_frontmatter_returns_empty():
    fm, body = parse_frontmatter("# just a heading\nno frontmatter here\n")
    assert fm == {}
    assert body.startswith("# just a heading")


def test_real_vendored_bom_files_parse():
    """The 3 known BOM-prefixed reverse-skill files recover their frontmatter."""
    base = REPO / "vendor" / "reverse-skill" / "reverse-engineering"
    for mod in ("browser-automation", "js-reverse", "docs-generator"):
        f = base / mod / "SKILL.md"
        if not f.exists():
            continue  # tolerate a future re-vendor that renames modules
        fm, _ = parse_frontmatter(f.read_text(encoding="utf-8"))
        assert fm.get("name"), f"{mod}: BOM file lost its frontmatter name"
        assert fm.get("description"), f"{mod}: BOM file lost its description"


def test_bom_inside_frontmatter_is_cleaned():
    """A BOM after the opening fence or inside a value must not corrupt the value."""
    after_fence = "---" + BOM + "\nname: a\ndescription: d\n---\nbody\n"
    in_value = "---\nname: " + BOM + "a\ndescription: d\n---\nbody\n"
    multi = BOM + BOM + "---\nname: a\ndescription: d\n---\nbody" + BOM + "\n"
    for label, content in (("after_fence", after_fence), ("in_value", in_value), ("multi", multi)):
        fm, _ = parse_frontmatter(content)
        assert fm.get("name") == "a", f"{label}: name corrupted -> {fm.get('name')!r}"
        assert BOM not in str(fm.get("name", "")), f"{label}: stray BOM survived in name"


def test_bom_in_body_is_preserved():
    """A BOM in the BODY is legitimate content (e.g. an invisible-char code example)
    and must be preserved — only frontmatter BOMs are cleaned."""
    content = "---\nname: a\ndescription: d\n---\ncode = '﻿'  # detect this\n"
    _, body = parse_frontmatter(content)
    assert BOM in body, "body BOM was wrongly stripped"
    # the real Anthropic skill that ships this pattern
    f = (REPO / "vendor" / "anthropic-cybersecurity-skills" / "cybersecurity"
         / "detecting-indirect-prompt-injection" / "SKILL.md")
    if f.exists():
        fm, body = parse_frontmatter(f.read_text(encoding="utf-8"))
        assert fm.get("name") == "detecting-indirect-prompt-injection"
        assert BOM in body, "real skill's body BOM code-example was stripped"


def test_bom_only_does_not_crash():
    fm, _ = parse_frontmatter(BOM)
    assert fm == {}


def test_bom_after_leading_whitespace_before_fence():
    """A BOM that follows a leading newline/space still opens the fence.

    ``content.startswith("---")`` alone would miss ``\\n﻿---`` / ``﻿\\n---``
    (an editor saving a BOM after a blank first line) and silently drop the
    frontmatter — the same loss class the leading-BOM strip guards against.
    """
    for prefix in ("\n" + BOM, BOM + "\n", "  " + BOM):
        content = prefix + "---\nname: ws-bom\ndescription: d\n---\nbody\n"
        fm, _ = parse_frontmatter(content)
        assert fm.get("name") == "ws-bom", f"lost frontmatter for prefix {prefix!r}"
        assert fm.get("description") == "d"


def test_bom_hugging_closing_fence():
    """A BOM immediately before the closing fence must not blank the block."""
    content = "---\nname: close-bom\ndescription: d\n" + BOM + "---\nbody\n"
    fm, _ = parse_frontmatter(content)
    assert fm.get("name") == "close-bom"
    assert fm.get("description") == "d"
