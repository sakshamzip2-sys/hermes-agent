"""Provenance guard: VENDOR.md pinned refs/counts must match the live tree.

Provenance is otherwise trust-only and can drift silently on a re-vendor. These
checks tie the documented skill counts and pinned-ref format to reality so a bump
that forgets to update VENDOR.md (or vice versa) fails CI.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

PACKS = [
    {
        "vendor_md": REPO / "vendor" / "anthropic-cybersecurity-skills" / "VENDOR.md",
        "category_dir": REPO / "vendor" / "anthropic-cybersecurity-skills" / "cybersecurity",
        "expected_count": 817,
        "tag": "v1.3.0",
    },
    {
        "vendor_md": REPO / "vendor" / "reverse-skill" / "VENDOR.md",
        "category_dir": REPO / "vendor" / "reverse-skill" / "reverse-engineering",
        "expected_count": 54,
        "tag": "v2.0.0",
    },
]


def test_live_skill_counts_match_expected():
    for pack in PACKS:
        n = len(list(pack["category_dir"].rglob("SKILL.md")))
        assert n == pack["expected_count"], (
            f"{pack['category_dir'].name}: {n} SKILL.md on disk, "
            f"expected {pack['expected_count']}"
        )


def test_vendor_md_documents_correct_count_and_tag():
    for pack in PACKS:
        text = pack["vendor_md"].read_text(encoding="utf-8")
        assert str(pack["expected_count"]) in text, (
            f"{pack['vendor_md']} does not mention count {pack['expected_count']}"
        )
        assert pack["tag"] in text, f"{pack['vendor_md']} does not mention tag {pack['tag']}"


def test_vendor_md_pinned_commit_is_well_formed():
    """Every VENDOR.md must record a 40-hex pinned commit."""
    for pack in PACKS:
        text = pack["vendor_md"].read_text(encoding="utf-8")
        assert re.search(r"\b[0-9a-f]{40}\b", text), (
            f"{pack['vendor_md']} has no 40-hex pinned commit"
        )
