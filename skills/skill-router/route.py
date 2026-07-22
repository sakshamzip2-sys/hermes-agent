#!/usr/bin/env python3
"""Deterministic, lazy skill router.

Picks the single best skill for a natural-language intent using ONLY the
lightweight skill index (name + description from the SKILL.md frontmatter). It
never reads a skill body, so routing stays cheap and context-lean: the chosen
skill is loaded (skill_view/skill_run) only AFTER selection.

The description is the routing signal. Scoring is plain token overlap between the
intent and each description (plus a name-match bonus), tie-broken by the usage
track record (state, success_rate, use_count, recency). This is a thin selector
over existing metadata, not an NLP stack.

Usage:
    python route.py "schedule this report every morning"
Prints a JSON decision: {"decision": route|clarify|none, "chosen": ..., "ranked": [...]}.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from agent.skill_utils import is_excluded_skill_path

_STOPWORDS = {
    "a", "an", "the", "to", "of", "for", "and", "or", "in", "on", "at", "is",
    "are", "do", "does", "did", "i", "me", "my", "you", "your", "it", "that",
    "this", "these", "those", "with", "please", "can", "could", "would", "will",
    "want", "need", "get", "have", "has", "be", "let", "us", "we", "what", "how",
    "from", "into", "by", "as", "so", "if", "then", "now", "just", "some", "any",
    "about",
}

_WORD_RE = re.compile(r"[a-z0-9]+")


def _tokens(text: str) -> List[str]:
    return [t for t in _WORD_RE.findall((text or "").lower()) if t not in _STOPWORDS and len(t) > 1]


# Verbs that signal a destructive, irreversible, or service-interrupting action in
# the intent itself. Only gate when the CHOSEN skill is also destructive-capable, so
# these never false-trigger on benign phrasings ("restart my approach").
_DESTRUCTIVE_VERBS = {
    "delete", "remove", "rm", "drop", "destroy", "prune", "purge", "wipe",
    "reset", "archive", "uninstall", "revoke", "kill", "clear", "erase", "cancel",
    "stop", "restart", "rollback", "overwrite", "disable",
}


def _intent_is_destructive(query_tokens: List[str]) -> bool:
    """True if the intent asks for a destructive/irreversible action."""
    return any(t in _DESTRUCTIVE_VERBS for t in query_tokens)


# Verbs that signal an OFFENSIVE security action (exploitation, intrusion, lateral
# movement, credential theft, C2). When the chosen skill is offensive-capable
# (e.g. a vendored cybersecurity/reverse-engineering skill) AND the intent uses one
# of these, the router asks for confirmation so an attack is never routed silently
# — the in-skill-router complement to the security profile's approvals gate.
_OFFENSIVE_VERBS = {
    "exploit", "attack", "compromise", "breach", "intrude", "pwn", "hack",
    "enumerate", "scan", "recon", "fingerprint", "bruteforce", "brute-force",
    "crack", "inject", "exfiltrate", "escalate", "privesc", "pivot", "persist",
    "backdoor", "implant", "beacon", "payload", "shellcode", "phish", "spoof",
    "poison", "hijack", "evade", "bypass", "weaponize", "deauth", "relay",
}

# Name tokens / category signals that mark a skill as offensive-capable.
_OFFENSIVE_SKILL_HINTS = (
    "exploit", "attack", "attacking", "pwn", "bruteforce", "brute-forcing",
    "compromis", "intrud", "c2", "command-and-control", "lateral-movement",
    "privilege-escalation", "credential", "phish", "red-team", "offensive",
    "payload", "implant", "backdoor", "weaponiz", "competition-",
)


def _intent_is_offensive(query_tokens: List[str]) -> bool:
    """True if the intent asks for an offensive security action."""
    return any(t in _OFFENSIVE_VERBS for t in query_tokens)


def _skill_is_offensive(rec: dict) -> bool:
    """True if the chosen skill is offensive-capable, by explicit flag or by name/category.

    A skill can opt in with frontmatter ``offensive: true`` (read into the index by
    ``_parse_frontmatter`` when present); otherwise the name and category are matched
    against known offensive signals so the vendored cyber/reverse packs are covered
    without rewriting 871 files.
    """
    if str(rec.get("offensive", "")).strip().lower() in {"true", "yes", "1"}:
        return True
    haystack = (str(rec.get("name", "")) + " " + str(rec.get("category", ""))).lower()
    return any(hint in haystack for hint in _OFFENSIVE_SKILL_HINTS)


def _external_skill_dirs(home: str) -> List[str]:
    """Read ``skills.external_dirs`` from the active HERMES_HOME's config.yaml.

    The router indexes these alongside the local skills dir so vendored packs
    (mounted via external_dirs, not copied under skills/) are routable — without
    this, a scoped profile's external skills are invisible to the router and its
    offensive-intent confirmation gate could never fire on them. Best-effort and
    dependency-light (route.py is a standalone edge artifact): a YAML parse if
    available, else a tiny hand-rolled reader for the simple list form.
    """
    cfg = os.path.join(home, "config.yaml")
    if not os.path.isfile(cfg):
        return []
    raw_dirs: List[str] = []
    try:
        import yaml  # type: ignore

        data = yaml.safe_load(open(cfg, encoding="utf-8")) or {}
        raw_dirs = ((data.get("skills") or {}).get("external_dirs") or [])
        if not isinstance(raw_dirs, list):
            raw_dirs = []
    except Exception:
        # Minimal fallback: scan the `external_dirs:` block for `- <path>` items.
        try:
            in_block = False
            for line in open(cfg, encoding="utf-8"):
                stripped = line.strip()
                if stripped.startswith("external_dirs:"):
                    in_block = True
                    continue
                if in_block:
                    if stripped.startswith("- "):
                        raw_dirs.append(stripped[2:].strip().strip("'\""))
                    elif stripped and not stripped.startswith("#"):
                        break
        except Exception:
            return []
    out = []
    for d in raw_dirs:
        expanded = os.path.expanduser(os.path.expandvars(str(d)))
        if os.path.isdir(expanded):
            out.append(expanded)
    return out


def _index_dirs() -> List[Path]:
    dirs: List[str] = []
    home = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
    dirs.append(os.path.join(home, "skills"))
    # External skill dirs (skills.external_dirs) — vendored packs etc. — so the
    # router sees the SAME catalog the agent does, not just the local tree.
    dirs.extend(_external_skill_dirs(home))
    # Repo seed dir (when run from the repo) so routing works pre-install too.
    here = Path(__file__).resolve()
    for parent in here.parents:
        cand = parent / "skills"
        if cand.is_dir():
            dirs.append(str(cand))
            break
    seen, out = set(), []
    for d in dirs:
        if d not in seen and Path(d).is_dir():
            seen.add(d)
            out.append(Path(d))
    return out


def _parse_frontmatter(skill_md: Path) -> Optional[Dict[str, str]]:
    """Read ONLY the YAML frontmatter (name + description). Never the body."""
    try:
        with skill_md.open("r", encoding="utf-8") as fh:
            first = fh.readline()
            if first.strip() != "---":
                return None
            frontmatter = []
            for line in fh:  # stops at the closing --- (we break there)
                if line.strip() == "---":
                    break
                frontmatter.append(line)

            data = yaml.safe_load("".join(frontmatter)) or {}
            if not isinstance(data, dict):
                return None

            name = str(data.get("name") or "").strip()
            desc = str(data.get("description") or "").strip()
            destructive = str(data.get("destructive") or "").strip().lower() in {
                "true", "yes", "1",
            }
            offensive = str(data.get("offensive") or "").strip().lower() in {
                "true", "yes", "1",
            }
            if not name:
                name = skill_md.parent.name
            # Category = the top-level dir under the skills root (mirrors the
            # loader's path-depth derivation); used by the offensive-intent gate.
            category = ""
            try:
                parts = skill_md.parent.parts
                if len(parts) >= 2:
                    category = parts[-2]
            except Exception:
                pass
            return {"name": name, "description": desc, "category": category,
                    "destructive": "true" if destructive else "",
                    "offensive": "true" if offensive else ""}
    except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError):
        return None


def load_index(extra_index: Optional[List[Dict[str, str]]] = None) -> List[Dict[str, str]]:
    """The lazy index: [{name, description}] for every skill, bodies untouched."""
    if extra_index is not None:
        return extra_index
    out: Dict[str, Dict[str, str]] = {}
    for base in _index_dirs():
        for skill_md in base.rglob("SKILL.md"):
            if is_excluded_skill_path(skill_md):
                continue
            fm = _parse_frontmatter(skill_md)
            if fm and fm["name"] not in out:
                out[fm["name"]] = fm
    return list(out.values())


def _load_usage() -> Dict[str, Dict[str, Any]]:
    home = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
    path = Path(home) / "skills" / ".usage.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def score_skill(query_tokens: List[str], name: str, description: str) -> float:
    """Token-overlap score of the intent against this skill's description."""
    if not query_tokens:
        return 0.0
    desc_tokens = set(_tokens(description))
    name_tokens = set(_tokens(name.replace("-", " ").replace("_", " ")))
    q = set(query_tokens)
    desc_hits = len(q & desc_tokens)
    name_hits = len(q & name_tokens)
    # Normalize by the intent length so longer phrasings are not over-rewarded;
    # name matches weigh extra because a skill name token in the intent is a
    # strong signal ("cron", "memory", "profile").
    return (desc_hits + 2.0 * name_hits) / max(len(q), 1)


def _analytics_key(rec: Dict[str, Any]) -> Tuple:
    """Tie-break key (higher is better): active state, success rate, uses, recency."""
    state = (rec.get("state") or "active").lower()
    state_rank = {"active": 2, "stale": 1, "archived": 0}.get(state, 2)
    runs = rec.get("run_count") or 0
    ok = rec.get("success_count") or 0
    success_rate = (ok / runs) if runs else 0.5  # unknown -> neutral
    use_count = rec.get("use_count") or 0
    last = rec.get("last_used_at") or rec.get("last_activity_at") or ""
    return (state_rank, round(success_rate, 3), use_count, last)


def route(query: str, k: int = 3, margin: float = 0.15,
          extra_index: Optional[List[Dict[str, str]]] = None,
          usage: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Select the best skill for *query* from descriptions alone.

    decision: "route" (clear winner), "clarify" (top candidates too close),
    or "none" (nothing matches the intent).
    """
    qt = _tokens(query)
    index = load_index(extra_index)
    usage = _load_usage() if usage is None else usage

    scored = []
    for s in index:
        name = s.get("name", "")
        if name in {"skill-router", "intent-dispatcher"}:
            continue  # never route to the router itself
        sc = score_skill(qt, name, s.get("description", ""))
        scored.append({"name": name, "score": round(sc, 4)})

    # Rank by score, then by usage track record for ties.
    def sort_key(item):
        return (item["score"], _analytics_key(usage.get(item["name"], {})))

    scored.sort(key=sort_key, reverse=True)
    ranked = scored[:k]

    if not ranked or ranked[0]["score"] <= 0.0:
        return {"decision": "none", "chosen": None, "ranked": ranked,
                "requires_confirmation": False,
                "reason": "No skill description matched the intent."}

    top = ranked[0]
    # The router never SILENTLY fires a destructive skill: if the chosen skill is
    # destructive-capable and the intent asks for a destructive action, flag it so
    # the dispatcher gates execution behind an explicit confirmation.
    chosen_rec = next((s for s in index if s.get("name") == top["name"]), {})
    requires_confirmation = (
        bool(chosen_rec.get("destructive")) and _intent_is_destructive(qt)
    ) or (_skill_is_offensive(chosen_rec) and _intent_is_offensive(qt))

    second = ranked[1] if len(ranked) > 1 else None
    if second and (top["score"] - second["score"]) < margin and second["score"] > 0:
        # Too close on description alone: analytics already broke the sort tie,
        # but surface a clarify so a destructive mis-route never happens silently.
        return {"decision": "clarify", "chosen": top["name"], "ranked": ranked,
                "requires_confirmation": requires_confirmation,
                "reason": "Multiple skills match closely; confirm which one."}

    return {"decision": "route", "chosen": top["name"], "ranked": ranked,
            "requires_confirmation": requires_confirmation,
            "reason": f"Best description match (score {top['score']})."}


def main(argv: List[str]) -> int:
    query = " ".join(argv[1:]).strip()
    if not query:
        print(json.dumps({"decision": "none", "chosen": None, "ranked": [],
                          "reason": "empty intent"}))
        return 0
    print(json.dumps(route(query), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
