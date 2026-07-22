#!/usr/bin/env python3
"""L2 skill search: FTS5 bm25 retrieval over the LOCAL installed-skill catalog.

Where the skill-router (skills/skill-router/route.py) PICKS one skill via token
overlap, this RETRIEVES the top-K candidate skills for a query so an agent with a
very large catalog (e.g. the security profile's ~870 cybersecurity skills, ~26K
tokens of descriptions) can pull a handful of relevant candidates instead of
carrying every description in context.

Design (matches the v2 edge idiom — an edge skill, no new core tool):
  * Single source of truth: the catalog is the SAME name+description+category
    index the router reads (skills/skill-router/route.py::load_index), so there is
    no second filesystem walk and no separately-synced store.
  * Index: an in-memory SQLite FTS5 table (porter + unicode61 tokenizer), ranked
    by bm25. Built fresh per invocation from the lightweight index — cheap because
    it is metadata only (never a skill body).
  * Fallback: if FTS5 is unavailable or the query yields nothing, fall back to a
    case-insensitive substring (LIKE) scan so the tool never returns empty when a
    relevant skill exists. The full catalog stays reachable via skills_list /
    skill_view — this only narrows what is surfaced, never hides anything.

Usage:
    python search.py "analyze a memory dump for credential theft" [-k 8] [--category cybersecurity]
Prints JSON: {"query": ..., "backend": "fts5"|"like", "count": N,
              "results": [{"name", "description", "category", "score"}, ...]}.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

# Reuse the router's catalog loader so there is ONE index definition.
_ROUTE_PY = Path(__file__).resolve().parent.parent / "skill-router" / "route.py"


def _load_catalog(extra_index: Optional[List[Dict[str, str]]] = None) -> List[Dict[str, str]]:
    """Load the lightweight {name, description, category} catalog.

    Primary source is the REAL loader (tools.skills_tool._find_all_skills) so the
    catalog matches exactly what the agent sees in skills_list — crucially it
    includes ``skills.external_dirs`` (the vendored packs), which the router's
    own index walk does not. Falls back to the router's load_index, then a direct
    frontmatter scan, if importing the loader fails (e.g. run outside the repo).
    """
    if extra_index is not None:
        return extra_index
    # 1) The real loader — reads ~/.hermes/skills + external_dirs.
    try:
        repo_root = Path(__file__).resolve().parents[2]
        if str(repo_root) not in sys.path:
            sys.path.insert(0, str(repo_root))
        from tools.skills_tool import _find_all_skills  # type: ignore

        skills = _find_all_skills(skip_disabled=True)
        if skills:
            return [
                {"name": s.get("name", ""), "description": s.get("description", ""),
                 "category": s.get("category") or ""}
                for s in skills
            ]
    except Exception:
        pass
    # 2) Router index (no external_dirs, but works standalone).
    try:
        import importlib.util

        spec = importlib.util.spec_from_file_location("oc_route_for_search", _ROUTE_PY)
        route = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(route)  # type: ignore[union-attr]
        return route.load_index()
    except Exception:
        return _fallback_scan()


def _fallback_scan() -> List[Dict[str, str]]:
    """Minimal frontmatter scan if the router module cannot be imported."""
    try:
        from agent.skill_utils import is_excluded_skill_path
    except ImportError:
        # Keep the standalone edge skill usable when copied outside the repo,
        # while still failing closed for publisher rollback slots.
        def is_excluded_skill_path(path: Path) -> bool:
            return any(
                part.startswith(".") and ".rollback." in part
                for part in path.parts
            )

    out: Dict[str, Dict[str, str]] = {}
    home = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
    roots = [Path(home) / "skills"]
    here = Path(__file__).resolve()
    for parent in here.parents:
        cand = parent / "skills"
        if cand.is_dir():
            roots.append(cand)
            break
    for base in roots:
        if not base.is_dir():
            continue
        for skill_md in base.rglob("SKILL.md"):
            if is_excluded_skill_path(skill_md):
                continue
            try:
                with skill_md.open("r", encoding="utf-8") as fh:
                    if fh.readline().strip().lstrip("﻿") != "---":
                        continue
                    name = desc = ""
                    for line in fh:
                        if line.strip() == "---":
                            break
                        if line.startswith("name:"):
                            name = line.split(":", 1)[1].strip()
                        elif line.startswith("description:"):
                            desc = line.split(":", 1)[1].strip()
                name = name or skill_md.parent.name
                if name not in out:
                    parts = skill_md.parent.parts
                    category = parts[-2] if len(parts) >= 2 else ""
                    out[name] = {"name": name, "description": desc, "category": category}
            except (OSError, UnicodeDecodeError):
                continue
    return list(out.values())


def _fts_query(query: str) -> str:
    """Turn a free-text query into a safe FTS5 MATCH expression.

    Each alnum token becomes a prefix term OR-joined, so partial words and any
    overlap match; punctuation that would be FTS5 syntax is dropped. Returns "" if
    no usable token remains (caller then uses the LIKE fallback).
    """
    import re

    tokens = re.findall(r"[a-z0-9]+", query.lower())
    tokens = [t for t in tokens if len(t) > 1]
    if not tokens:
        return ""
    return " OR ".join(f'"{t}"*' for t in tokens)


def search(
    query: str,
    k: int = 8,
    category: Optional[str] = None,
    extra_index: Optional[List[Dict[str, str]]] = None,
) -> Dict[str, Any]:
    catalog = _load_catalog(extra_index)
    if category:
        catalog = [s for s in catalog if (s.get("category") or "") == category]

    if not query.strip():
        return {"query": query, "backend": "none", "count": 0, "results": [],
                "reason": "empty query"}

    # ── Primary: FTS5 bm25 ────────────────────────────────────────────────
    try:
        conn = sqlite3.connect(":memory:")
        conn.execute(
            "CREATE VIRTUAL TABLE skills USING fts5("
            "name, description, category, tokenize='porter unicode61')"
        )
        conn.executemany(
            "INSERT INTO skills(name, description, category) VALUES(?,?,?)",
            [(s.get("name", ""), s.get("description", ""), s.get("category", ""))
             for s in catalog],
        )
        match = _fts_query(query)
        if match:
            rows = conn.execute(
                "SELECT name, description, category, bm25(skills, 3.0, 1.0, 0.5) AS rank "
                "FROM skills WHERE skills MATCH ? ORDER BY rank LIMIT ?",
                (match, k),
            ).fetchall()
            if rows:
                results = [
                    {"name": r[0], "description": r[1], "category": r[2],
                     "score": round(-float(r[3]), 4)}
                    for r in rows
                ]
                return {"query": query, "backend": "fts5", "count": len(results),
                        "results": results}
    except Exception:
        pass  # fall through to LIKE

    # ── Fallback: case-insensitive substring scan ─────────────────────────
    ql = query.lower()
    import re

    terms = [t for t in re.findall(r"[a-z0-9]+", ql) if len(t) > 1]
    scored = []
    for s in catalog:
        hay = (str(s.get("name", "")) + " " + str(s.get("description", ""))).lower()
        hits = sum(1 for t in terms if t in hay)
        if hits:
            scored.append((hits, s))
    scored.sort(key=lambda x: -x[0])
    results = [
        {"name": s.get("name", ""), "description": s.get("description", ""),
         "category": s.get("category", ""), "score": float(h)}
        for h, s in scored[:k]
    ]
    return {"query": query, "backend": "like", "count": len(results),
            "results": results}


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(description="FTS5 bm25 search over the local skill catalog.")
    parser.add_argument("query", nargs="*", help="free-text query")
    parser.add_argument("-k", "--top", type=int, default=8, help="number of candidates")
    parser.add_argument("--category", default=None, help="restrict to one category")
    args = parser.parse_args(argv[1:])
    query = " ".join(args.query).strip()
    result = search(query, k=args.top, category=args.category)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
