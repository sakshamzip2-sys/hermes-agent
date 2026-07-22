"""L2 FTS5 skill-search retrieval tool.

Proves the edge skill skills/skill-search/search.py retrieves the top-K most
relevant skills for a query via FTS5 bm25, with a LIKE fallback, category
filtering, and an empty-query guard. Uses an explicit in-memory catalog
(extra_index) so the test is deterministic and independent of the live install.
"""

from __future__ import annotations

import builtins
import importlib.util
from pathlib import Path

_SEARCH_PY = (
    Path(__file__).resolve().parents[1] / "skills" / "skill-search" / "search.py"
)
_spec = importlib.util.spec_from_file_location("oc_skill_search", _SEARCH_PY)
search_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(search_mod)  # type: ignore[union-attr]

CATALOG = [
    {"name": "performing-memory-forensics-with-volatility3",
     "description": "Analyze volatile memory dumps using Volatility 3 to extract running "
                    "processes, network connections, and evidence of malicious activity.",
     "category": "cybersecurity"},
    {"name": "extracting-credentials-from-memory-dump",
     "description": "Recover passwords, hashes, and tokens from a process memory dump.",
     "category": "cybersecurity"},
    {"name": "apk-reverse",
     "description": "Decompile an Android APK with jadx and hook functions with Frida.",
     "category": "reverse-engineering"},
    {"name": "writing-a-blog-post",
     "description": "Draft and edit a blog post about any topic.",
     "category": "creative"},
]


def test_fts5_retrieves_relevant_top_k():
    res = search_mod.search(
        "analyze a memory dump for credential theft", k=3, extra_index=CATALOG
    )
    assert res["backend"] in {"fts5", "like"}
    names = [r["name"] for r in res["results"]]
    assert "performing-memory-forensics-with-volatility3" in names or \
        "extracting-credentials-from-memory-dump" in names, names
    assert "writing-a-blog-post" not in names, names
    assert res["count"] <= 3


def test_category_filter_restricts_search_space():
    res = search_mod.search("decompile and hook", k=5, category="reverse-engineering",
                            extra_index=CATALOG)
    for r in res["results"]:
        assert r["category"] == "reverse-engineering", r
    names = [r["name"] for r in res["results"]]
    assert "apk-reverse" in names, names


def test_empty_query_returns_no_results():
    res = search_mod.search("   ", k=5, extra_index=CATALOG)
    assert res["count"] == 0
    assert res["results"] == []


def test_top_k_is_respected():
    res = search_mod.search("memory dump forensics credentials android blog", k=2,
                            extra_index=CATALOG)
    assert res["count"] <= 2


def test_no_match_returns_empty_not_error():
    res = search_mod.search("zzzqqq xyzzy plugh frobnicate", k=5, extra_index=CATALOG)
    assert res["count"] == 0
    assert res["results"] == []


def test_fts_query_sanitizes_punctuation():
    # FTS5 syntax chars must not raise; a query of only punctuation yields "".
    assert search_mod._fts_query("!!!") == ""
    expr = search_mod._fts_query("memory-dump (credential)")
    assert "memory" in expr and "credential" in expr


def test_standalone_fallback_scan_excludes_hidden_publish_rollbacks(
    tmp_path, monkeypatch
):
    skills = tmp_path / "skills"
    live = skills / "release-helper" / "SKILL.md"
    rollback = skills / ".release-helper.rollback.publish-20260722" / "SKILL.md"
    live.parent.mkdir(parents=True)
    rollback.parent.mkdir(parents=True)
    live.write_text(
        "---\nname: release-helper\ndescription: Live release helper\n---\n",
        encoding="utf-8",
    )
    rollback.write_text(
        "---\nname: rollback-shadow\ndescription: Stale rollback copy\n---\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    # Exercise the fail-closed predicate embedded in the standalone edge skill,
    # rather than the shared helper available only in a full repo install.
    real_import = builtins.__import__

    def import_without_agent_skill_utils(name, *args, **kwargs):
        if name == "agent.skill_utils":
            raise ImportError("standalone skill-search install")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_agent_skill_utils)

    catalog = search_mod._fallback_scan()
    names = {entry["name"] for entry in catalog}

    assert "release-helper" in names
    assert "rollback-shadow" not in names
